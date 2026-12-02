# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives.asymmetric import rsa

from trading_r1.cli import saas as saas_cli
from trading_r1.contract.spec import Output, Provenance, Result, ToolSpec
from trading_r1.providers import ModelProfile
from trading_r1.providers.anthropic import _to_messages as anthropic_messages
from trading_r1.providers.base import AssistantTurn, ToolCall
from trading_r1.providers.client import build_create_kwargs
from trading_r1.providers.gemini import _to_contents as gemini_contents
from trading_r1.providers.openai import _to_input as openai_input
from trading_r1.providers.usage import (
    TokenBudgetExceeded,
    _estimate_input_tokens,
    bounded,
    record,
    reserve_request,
)
from trading_r1.runtime.agent import Agent
from trading_r1.runtime.context_budget import estimate_tokens
from trading_r1.runtime.tool_registry import ToolRegistry
from trading_r1.saas.app import create_hosted_app
from trading_r1.saas.attachments import (
    MAX_ATTACHMENT_BYTES,
    AttachmentValidationError,
    attachment_to_content_block,
    dehydrate_continuation_messages,
    hydrate_history_messages,
    sanitize_filename,
    validate_attachment,
)
from trading_r1.saas.auth import FirebaseVerifier, sign_token, verify_token
from trading_r1.saas.config import DEFAULT_PILOT_TOOLS, HostedConfig
from trading_r1.saas.events import HOSTED_EVENT_ALLOWLIST, format_sse, sanitize_event
from trading_r1.state.runtime_config import LimitsConfig, RuntimeConfig
from trading_r1.tools.web.visit_fetch import BlockedAddressError, _PublicTransport


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _int_b64(val: int) -> str:
    length = (val.bit_length() + 7) // 8
    return _b64u(val.to_bytes(length, "big"))


class SaasEventsAndAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_firebase_login_blocks_disposable_email_and_sets_session(self) -> None:
        origin = "http://testserver"
        cfg = HostedConfig(
            app_origin=origin,
            cookie_secure=False,
            session_secret="test-session-secret",
            firebase_project_id="qua-test",
            firebase_api_key="web-key",
        )
        verifier = FirebaseVerifier(cfg)
        verifier.verify = AsyncMock(
            return_value={"sub": "fb-1", "email": "analyst@marmara.example", "email_verified": True}
        )
        app = create_hosted_app(cfg, firebase_verifier=verifier)
        app.state.engine = object()
        headers = {"Origin": origin}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin
        ) as client:
            config = (await client.get("/api/v1/auth/config")).json()
            self.assertEqual(config["firebase"]["auth_domain"], "qua-test.firebaseapp.com")
            self.assertNotIn("session_secret", json.dumps(config))

            elsewhere = await client.post(
                "/api/v1/auth/email-check", json={"email": "a@b.example"}, headers={"Origin": "x"}
            )
            self.assertEqual(elsewhere.status_code, 403)
            for email in ("x@mailinator.com", "x@Sub.Mailinator.com."):
                blocked = await client.post(
                    "/api/v1/auth/email-check", json={"email": email}, headers=headers
                )
                self.assertEqual(blocked.status_code, 400, email)
                self.assertEqual(blocked.json()["detail"]["code"], "email_not_allowed")
            allowed = await client.post(
                "/api/v1/auth/email-check", json={"email": "a@marmara.example"}, headers=headers
            )
            self.assertEqual(allowed.status_code, 200)

            token = {"id_token": "x" * 40}
            verifier.verify.return_value = {
                "sub": "fb-2",
                "email": "bot@mailinator.com",
                "email_verified": True,
            }
            with patch("trading_r1.saas.routes.upsert_user", new=AsyncMock()) as upsert:
                blocked = await client.post("/api/v1/auth/firebase", json=token, headers=headers)
                self.assertEqual(blocked.status_code, 400)
                upsert.assert_not_awaited()
                self.assertNotIn(cfg.cookie_name, client.cookies)

            verifier.verify.return_value = {
                "sub": "fb-1",
                "email": "analyst@marmara.example",
                "email_verified": True,
            }
            with patch(
                "trading_r1.saas.routes.upsert_user", new=AsyncMock(return_value=uuid4())
            ) as upsert:
                ok = await client.post("/api/v1/auth/firebase", json=token, headers=headers)
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.json()["user"]["display_name"], "analyst")
            self.assertIn(cfg.cookie_name, client.cookies)
            self.assertEqual(
                upsert.await_args.kwargs["issuer"], "https://securetoken.google.com/qua-test"
            )

            verifier.verify.side_effect = ValueError("bad token")
            client.cookies.clear()
            rejected = await client.post("/api/v1/auth/firebase", json=token, headers=headers)
            self.assertEqual(rejected.status_code, 401)
            self.assertNotIn(cfg.cookie_name, client.cookies)

    async def test_reserve_request_ignores_native_blobs_and_loop_propagates_budget_exceeded(
        self,
    ) -> None:
        native_msg = {
            "role": "assistant",
            "content": "checked",
            "_native": {
                "protocol": "openai-responses",
                "model": "gpt-test",
                "items": [{"type": "reasoning", "encrypted_content": "x" * 4_000}],
            },
        }
        with bounded(600), reserve_request([native_msg], None, 200) as allowed:
            self.assertEqual(allowed, 200)

        class _ArgSchema(Output):
            val: str

        class _NoopProvider:
            name = "fake"

            def __init__(self, turns: list[AssistantTurn], per_call_tokens: int) -> None:
                self._turns = list(turns)
                self._per_call_tokens = per_call_tokens
                self.calls = 0

            async def generate(self, messages, *, tools=None, max_tokens=1024, on_delta=None):
                self.calls += 1
                record("fake", self._per_call_tokens, 0)
                return self._turns.pop(0)

        profile = ModelProfile(name="fake", model="gpt-test", context_window=128_000)

        # model_step re-raises TokenBudgetExceeded instead of mapping to Termination.ERROR
        reg = ToolRegistry()
        with (
            patch(
                "trading_r1.runtime.agent.provider_for",
                return_value=_NoopProvider([AssistantTurn(content="unused")], 10),
            ),
            bounded(10),
            self.assertRaises(TokenBudgetExceeded),
        ):
            agent = Agent(
                profile=profile,
                registry=reg,
                config=RuntimeConfig(limits=LimitsConfig(max_rounds=2)),
                client=object(),
            )
            await agent.run("Test immediate budget stop")

        # wrap_up also re-raises TokenBudgetExceeded when exhausted before final write
        async def _echo_handler(req: _ArgSchema) -> Result:
            return Result(_ArgSchema(val=req.val), Provenance(source="unit"))

        reg.register(
            ToolSpec(
                name="echo",
                display_name="core.echo",
                result_kind="data",
                tier="core",
                description="Echo the provided value for budget wrap-up propagation tests.",
                request_schema=_ArgSchema,
                handler=_echo_handler,
                output=_ArgSchema,
            )
        )
        first_turn = AssistantTurn(
            content="",
            tool_calls=[ToolCall(id="c1", name="echo", arguments='{"val": "a"}')],
            finish_reason="tool_calls",
        )
        wrap_provider = _NoopProvider([first_turn, AssistantTurn(content="done")], 10_000)
        with (
            patch("trading_r1.runtime.agent.provider_for", return_value=wrap_provider),
            bounded(10_000),
            self.assertRaises(TokenBudgetExceeded),
        ):
            wrap_agent = Agent(
                profile=profile,
                registry=reg,
                config=RuntimeConfig(limits=LimitsConfig(max_rounds=1)),
                client=object(),
            )
            await wrap_agent.run("Test wrap_up budget stop")
        self.assertEqual(wrap_provider.calls, 1)

    def test_provider_error_replay_does_not_expose_legacy_diagnostics(self) -> None:
        frame = format_sse(
            4, "error", {"code": "provider_unavailable", "message": "opaque_fixture_credential"}
        )
        self.assertNotIn("opaque_fixture_credential", frame)
        self.assertIn("provider_unavailable", frame)

    async def test_public_fetch_pins_the_connection_and_checks_redirects(self) -> None:
        transport = _PublicTransport()
        await transport.aclose()
        contacted = []

        def respond(request: httpx.Request) -> httpx.Response:
            contacted.append((request.url.host, request.headers["host"], request.extensions))
            return httpx.Response(302, headers={"Location": "https://next.example/"})

        transport._transport = httpx.MockTransport(respond)
        resolve = AsyncMock(side_effect=[["93.184.215.14"], ["127.0.0.1"]])
        with patch("trading_r1.tools.web.visit_fetch._resolve", resolve):
            async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
                with self.assertRaises(BlockedAddressError):
                    await client.get("https://public.example/")
        self.assertEqual(
            [entry.args[0] for entry in resolve.await_args_list], ["public.example", "next.example"]
        )
        self.assertEqual(len(contacted), 1)
        self.assertEqual(contacted[0][:2], ("93.184.215.14", "public.example"))
        self.assertEqual(contacted[0][2]["sni_hostname"], "public.example")

    def test_sanitize_event_allowlist_strips_sensitive_fields_and_redacts_secrets(self) -> None:
        self.assertIsNone(sanitize_event("reasoning", {"text": "internal thought"}))
        self.assertIsNone(sanitize_event("token", {"text": "partial"}))
        self.assertIsNone(sanitize_event("ask_user", {"request_id": "1"}))
        self.assertIsNone(sanitize_event("usage", {"tokens_used": 10}))
        self.assertIsNone(sanitize_event("round_start", {"round": 1}))
        self.assertIsNone(sanitize_event("last_message", {"content": "raw report"}))

        kind, payload = sanitize_event(
            "tool_result",
            {
                "name": "data_market_bist",
                "call_id": "c1",
                "ok": True,
                "elapsed_s": 0.4,
                "round": 1,
                "result": "RAW SENSITIVE PAYLOAD",
            },
        )
        self.assertEqual(kind, "tool_result")
        self.assertNotIn("result", payload)

        _, call_payload = sanitize_event(
            "tool_call",
            {
                "name": "web_visit",
                "call_id": "c2",
                "round": 1,
                "args": {"url": "https://secret.example/key?api_key=sk-1234567890123456"},
            },
        )
        self.assertEqual(
            frame_text := format_sse(7, "done", {"status": "completed", "report_available": True}),
            frame_text,
        )
        self.assertNotIn("sk-1234567890123456", json.dumps(call_payload))
        self.assertEqual(
            call_payload["args"]["url"],
            "[address]",
        )

        _, public_src = sanitize_event(
            "source",
            {
                "index": 1,
                "url": "https://www.kap.org.tr/tr/Bildirim/12345",
                "title": "Public KAP",
                "headline": "Note",
            },
        )
        self.assertEqual(public_src["url"], "https://www.kap.org.tr/tr/Bildirim/12345")

        _, src_payload = sanitize_event(
            "source",
            {
                "index": 1,
                "url": "https://user:pass@secret.example/doc?token=tok-1234567890123456",
                "title": "Filing",
                "headline": "Note",
                "as_of": "2026-11-27",
            },
        )
        self.assertEqual(src_payload["url"], "https://secret.example/doc?token=[redacted]")

        _, unsafe_src = sanitize_event(
            "source",
            {"index": 2, "url": "javascript:alert(1)", "title": "Bad", "headline": ""},
        )
        self.assertEqual(unsafe_src["url"], "")

        for extra_kind, extra_data in (
            ("phase", {"label": "Retrieving"}),
            ("plan", {"items": [{"step": "Check KAP", "status": "done"}]}),
            (
                "record",
                {"id": "e1", "tool": "data_market_bist", "subject": "THYAO", "as_of": "2026-11-27"},
            ),
            ("tool_progress", {"name": "web_visit", "call_id": "c3", "detail": "Fetching"}),
            (
                "compaction",
                {"stage": "pre_call", "how": "trim", "tokens_before": 5000, "tokens_after": 1200},
            ),
            ("error", {"code": "provider_unavailable", "message": "raw upstream secret"}),
        ):
            sanitized = sanitize_event(extra_kind, extra_data)
            self.assertIsNotNone(sanitized)
            assert sanitized is not None
            self.assertEqual(sanitized[0], extra_kind)

        from trading_r1.saas.events import PROVIDER_FAILURE_MESSAGE

        err_sse = format_sse(8, "error", {"code": "provider_unavailable", "message": "raw secret"})
        self.assertIn(PROVIDER_FAILURE_MESSAGE, err_sse)
        self.assertNotIn("raw secret", err_sse)
        self.assertIn("done", HOSTED_EVENT_ALLOWLIST)
        sse = frame_text
        self.assertEqual(
            sse,
            'id: 7\nevent: done\ndata: {"status": "completed", "report_available": true}\n\n',
        )

    def test_cookie_token_signing_verification_and_expiry(self) -> None:
        now = 1_700_000_000
        tok = sign_token({"uid": "u1", "csrf": "c1", "exp": now + 60}, "super-secret")
        self.assertEqual(verify_token(tok, "super-secret", now=now)["uid"], "u1")
        self.assertIsNone(verify_token(tok, "wrong-secret", now=now))
        self.assertIsNone(verify_token(tok, "super-secret", now=now + 61))
        self.assertIsNone(verify_token(tok + "x", "super-secret", now=now))

    def test_hosted_config_from_env_and_secret_validation(self) -> None:
        cfg = HostedConfig.from_env(
            {
                "QUA_SAAS_DATABASE_URL": "postgresql://localhost/qua",
                "QUA_SAAS_ENGINE_MODE": "stub",
                "QUA_SAAS_DEV_AUTH": "true",
                "QUA_SAAS_ALLOWED_TOOLS": "web.search,core.calc",
                "QUA_SAAS_PER_RUN_TOKEN_LIMIT": "1234",
                "OPENAI_API_KEY": "sk-test-123",
            }
        )
        self.assertIsNone(cfg.per_run_token_limit)
        self.assertEqual(cfg.engine_mode, "stub")
        self.assertTrue(cfg.dev_auth_enabled)
        self.assertEqual(cfg.allowed_tools, ("web.search", "core.calc"))
        self.assertEqual(cfg.provider_credentials, {"OPENAI_API_KEY": "sk-test-123"})
        self.assertTrue(cfg.effective_session_secret())

        prod_cfg = HostedConfig(database_url="postgresql://localhost/qua", dev_auth_enabled=False)
        with self.assertRaises(ValueError):
            prod_cfg.effective_session_secret()
        self.assertIn("data.market.istfin_news", DEFAULT_PILOT_TOOLS)

    def test_hosted_config_reads_dotenv_with_env_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dotenv_path = Path(tmp) / ".env"
            dotenv_path.write_text(
                "QUA_SAAS_DATABASE_URL=postgresql://from-dotenv/qua\n"
                "QUA_SAAS_ENGINE_MODE=stub\n"
                "OPENAI_API_KEY=dotenv-key\n",
                encoding="utf-8",
            )
            with (
                contextlib.chdir(tmp),
                patch.dict(os.environ, {}, clear=True),
            ):
                cfg = HostedConfig.from_env()
                self.assertEqual(cfg.database_url, "postgresql://from-dotenv/qua")
                self.assertEqual(cfg.engine_mode, "stub")
                self.assertEqual(cfg.provider_credentials, {"OPENAI_API_KEY": "dotenv-key"})
                self.assertNotIn("QUA_SAAS_DATABASE_URL", os.environ)

            with (
                contextlib.chdir(tmp),
                patch.dict(
                    os.environ,
                    {"QUA_SAAS_ENGINE_MODE": "research", "OPENAI_API_KEY": "shell-override"},
                    clear=True,
                ),
            ):
                cfg = HostedConfig.from_env()
                self.assertEqual(cfg.database_url, "postgresql://from-dotenv/qua")
                self.assertEqual(cfg.engine_mode, "research")
                self.assertEqual(cfg.provider_credentials, {"OPENAI_API_KEY": "shell-override"})

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = saas_cli.main(["--env-file", str(Path(tmp) / "missing.env"), "dev"])
            self.assertEqual(code, 2)
            self.assertIn("cannot read environment file", stderr.getvalue())

    async def test_firebase_verifier_checks_token_and_caches_jwks(self) -> None:
        from cryptography.hazmat.primitives.asymmetric import padding as rsa_pad
        from cryptography.hazmat.primitives.hashes import SHA256

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pub_numbers = private_key.public_key().public_numbers()
        jwk = {
            "kty": "RSA",
            "kid": "k1",
            "alg": "RS256",
            "use": "sig",
            "n": _int_b64(pub_numbers.n),
            "e": _int_b64(pub_numbers.e),
        }
        fetches: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            fetches.append(str(request.url))
            return httpx.Response(200, json={"keys": [jwk]})

        def make_token(*, kid: str = "k1", **overrides: object) -> str:
            claims = {
                "iss": "https://securetoken.google.com/qua-test",
                "aud": "qua-test",
                "sub": "fb-1",
                "exp": int(time.time()) + 300,
                "email": "analyst@marmara.example",
                "email_verified": True,
                **overrides,
            }
            hdr = _b64u(json.dumps({"alg": "RS256", "kid": kid}).encode("utf-8"))
            pay = _b64u(json.dumps(claims).encode("utf-8"))
            sig = private_key.sign(f"{hdr}.{pay}".encode("ascii"), rsa_pad.PKCS1v15(), SHA256())
            return f"{hdr}.{pay}.{_b64u(sig)}"

        cfg = HostedConfig(firebase_project_id="qua-test", firebase_api_key="web-key")
        verifier = FirebaseVerifier(cfg, transport=httpx.MockTransport(handler))
        claims = await verifier.verify(make_token())
        self.assertEqual(claims["email"], "analyst@marmara.example")
        await verifier.verify(make_token())
        self.assertEqual(len(fetches), 1)
        self.assertIn("securetoken@system.gserviceaccount.com", fetches[0])

        for label, token in {
            "unverified_email": make_token(email_verified=False),
            "missing_email": make_token(email=None),
            "blank_email": make_token(email="   "),
            "unknown_kid": make_token(kid="unknown"),
            "other_project": make_token(aud="other", iss="https://securetoken.google.com/other"),
        }.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                await verifier.verify(token)
        self.assertEqual(len(fetches), 1)

    def test_attachment_validation_and_filename_sanitization(self) -> None:
        self.assertEqual(sanitize_filename('../../dir/"evil"\x01file.png'), "evilfile.png")
        self.assertEqual(sanitize_filename(".."), "attachment")

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 16
        gif = b"GIF89a" + b"\x00" * 8
        webp = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 8
        pdf = b"%PDF-1.4\n%%EOF\n"
        md = b"# Q3 Summary\nMargin rose.\n"
        csv_raw = b"ticker,close\nTHYAO,310.5\n"

        self.assertEqual(
            validate_attachment(png, filename="chart.png", content_type="image/png").kind, "image"
        )
        self.assertEqual(
            validate_attachment(jpg, filename="snap.jpg", content_type="image/jpeg").kind, "image"
        )
        self.assertEqual(
            validate_attachment(gif, filename="anim.gif", content_type="image/gif").kind, "image"
        )
        self.assertEqual(
            validate_attachment(webp, filename="img.webp", content_type="image/webp").kind, "image"
        )
        self.assertEqual(
            validate_attachment(pdf, filename="filing.pdf", content_type="application/pdf").kind,
            "pdf",
        )
        validated_md = validate_attachment(
            md, filename="notes.md", content_type="application/octet-stream"
        )
        self.assertEqual(validated_md.kind, "text")
        self.assertEqual(validated_md.media_type, "text/markdown")
        self.assertEqual(
            validate_attachment(csv_raw, filename="data.csv", content_type="text/csv").kind, "text"
        )

        with self.assertRaises(AttachmentValidationError) as empty_err:
            validate_attachment(b"", filename="empty.txt", content_type="text/plain")
        self.assertEqual(empty_err.exception.status_code, 400)

        with self.assertRaises(AttachmentValidationError) as spoof_err:
            validate_attachment(pdf, filename="fake.png", content_type="image/png")
        self.assertEqual(spoof_err.exception.code, "invalid_attachment")

        with self.assertRaises(AttachmentValidationError) as ext_err:
            validate_attachment(b"<svg/>", filename="bad.svg", content_type="image/svg+xml")
        self.assertEqual(ext_err.exception.status_code, 415)

        with self.assertRaises(AttachmentValidationError) as nul_err:
            validate_attachment(b"abc\x00def", filename="bad.txt", content_type="text/plain")
        self.assertEqual(nul_err.exception.status_code, 400)

        with self.assertRaises(AttachmentValidationError) as text_size_err:
            validate_attachment(
                b"a" * (512 * 1024 + 1), filename="big.txt", content_type="text/plain"
            )
        self.assertEqual(text_size_err.exception.status_code, 413)

    async def test_verify_jwt_validation(self) -> None:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, rsa
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        from trading_r1.saas.auth import _b64u_encode, verify_jwt

        def _u_int(value: int, width: int | None = None) -> str:
            size = width or max(1, (value.bit_length() + 7) // 8)
            return _b64u_encode(value.to_bytes(size, "big"))

        ec_priv = ec.generate_private_key(ec.SECP256R1())
        ec_pub = ec_priv.public_key().public_numbers()
        ec_jwk = {
            "kty": "EC",
            "kid": "ec-1",
            "use": "sig",
            "alg": "ES256",
            "crv": "P-256",
            "x": _u_int(ec_pub.x, 32),
            "y": _u_int(ec_pub.y, 32),
        }
        rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        rsa_pub = rsa_priv.public_key().public_numbers()
        rsa_jwk = {
            "kty": "RSA",
            "kid": "rsa-1",
            "use": "sig",
            "alg": "RS256",
            "n": _u_int(rsa_pub.n),
            "e": _u_int(rsa_pub.e),
        }
        malformed_jwk = {"kty": "RSA", "kid": "rsa-bad", "use": "sig", "alg": "RS256", "n": "???"}

        now = 1_700_000_000

        def _make_es256(claims: dict[str, object], *, kid: str = "ec-1", alg: str = "ES256") -> str:
            header = _b64u_encode(json.dumps({"alg": alg, "kid": kid}).encode("utf-8"))
            body = _b64u_encode(json.dumps(claims).encode("utf-8"))
            signing_input = f"{header}.{body}".encode("ascii")
            der = ec_priv.sign(signing_input, ec.ECDSA(hashes.SHA256()))
            r, s = decode_dss_signature(der)
            sig = _b64u_encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
            return f"{header}.{body}.{sig}"

        base_claims: dict[str, object] = {
            "iss": "https://issuer.example",
            "aud": "client-1",
            "sub": "user-42",
            "exp": now + 300,
        }
        valid = _make_es256(base_claims)
        verified = verify_jwt(
            valid,
            keys=[malformed_jwk, rsa_jwk, ec_jwk],
            issuer="https://issuer.example",
            audience="client-1",
            now=now,
        )
        self.assertEqual(verified["sub"], "user-42")

        head, body, sig = valid.split(".")
        bad_len_token = f"{head}.{body}.{_b64u_encode(b'x' * 63)}"
        bad_sig_token = f"{head}.{body}.{sig[:-2]}AA"
        bad_tokens = [
            ("bad_es256_len", bad_len_token),
            ("unsupported_alg", _make_es256(base_claims, alg="HS256")),
            ("bad_signature", bad_sig_token),
            ("wrong_iss", _make_es256({**base_claims, "iss": "https://evil.example"})),
            ("wrong_aud", _make_es256({**base_claims, "aud": "other"})),
            ("list_aud", _make_es256({**base_claims, "aud": ["client-1"]})),
            ("expired", _make_es256({**base_claims, "exp": now - 1})),
            ("bool_exp", _make_es256({**base_claims, "exp": True})),
            ("missing_sub", _make_es256({k: v for k, v in base_claims.items() if k != "sub"})),
        ]
        for label, tok in bad_tokens:
            with self.subTest(label=label), self.assertRaises(ValueError):
                verify_jwt(
                    tok,
                    keys=[ec_jwk],
                    issuer="https://issuer.example",
                    audience="client-1",
                    now=now,
                )

    def test_hosted_config_yaml_isolation_repr_and_runtime_wiki_gate(self) -> None:
        import tempfile
        from pathlib import Path

        from trading_r1.assembly import build_tool_registry
        from trading_r1.providers import ModelProfile
        from trading_r1.runtime import summarize
        from trading_r1.tools.web.cache import FetchCache

        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "qua.yaml"
            cfg_file.write_text(
                "env:\n"
                "  QUA_SAAS_SESSION_SECRET: ${QUA_SAAS_SESSION_SECRET}\n"
                "  OPENAI_API_KEY: ${OPENAI_API_KEY:-}\n"
                "saas:\n"
                "  database_url: postgresql://user:dbsecret@db.example/qua\n"
            )
            cfg = HostedConfig.from_env(
                {
                    "QUA_SAAS_SESSION_SECRET": "secret-32-bytes-long-testing-key!",
                    "OPENAI_API_KEY": "sk-test-123",
                },
                config_file=cfg_file,
            )
            self.assertNotIn("QUA_SAAS_SESSION_SECRET", cfg.provider_credentials)
            self.assertEqual(cfg.provider_credentials["OPENAI_API_KEY"], "sk-test-123")
            rendered_repr = repr(cfg)
            self.assertNotIn("secret-32-bytes-long-testing-key!", rendered_repr)
            self.assertNotIn("sk-test-123", rendered_repr)
            self.assertNotIn("dbsecret", rendered_repr)

            empty_cfg = HostedConfig.from_env(
                {"QUA_SAAS_SESSION_SECRET": "secret-32-bytes-long-testing-key!"},
                config_file=cfg_file,
            )
            self.assertNotIn("OPENAI_API_KEY", empty_cfg.provider_credentials)

        rendered = summarize._render(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Analyze THYAO"},
                        {"type": "image", "mime_type": "image/png", "data_b64": "AAAA"},
                    ],
                },
                {"role": "assistant", "content": "Done."},
            ],
            budget=1000,
        )
        self.assertIn("Analyze THYAO", rendered)
        self.assertIn("Done.", rendered)

        profile = ModelProfile(name="fake", model="gpt-test", context_window=128_000)
        without_wiki = build_tool_registry(FetchCache(), profile, use_wiki=False)
        with_wiki = build_tool_registry(FetchCache(), profile, use_wiki=True)
        self.assertIsNone(without_wiki.get("data.market.bist_dossier"))
        self.assertIsNotNone(with_wiki.get("data.market.bist_dossier"))

        with self.assertRaises(AttachmentValidationError) as utf_err:
            validate_attachment(b"\xff\xfe", filename="bad.csv", content_type="text/csv")
        self.assertEqual(utf_err.exception.status_code, 400)

        with self.assertRaises(AttachmentValidationError) as size_err:
            validate_attachment(
                b"a" * (MAX_ATTACHMENT_BYTES + 1),
                filename="huge.txt",
                content_type="text/plain",
            )
        self.assertEqual(size_err.exception.status_code, 413)

    def test_multimodal_blocks_across_providers_budget_and_hydration(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + b"A" * 40
        pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"
        txt = b"ticker,ebitda\nKCHOL,42.5\n"
        att_rows = {
            "att-img": {
                "id": "att-img",
                "filename": "chart.png",
                "media_type": "image/png",
                "kind": "image",
                "content_bytes": png,
            },
            "att-pdf": {
                "id": "att-pdf",
                "filename": "kap.pdf",
                "media_type": "application/pdf",
                "kind": "pdf",
                "content_bytes": pdf,
            },
            "att-txt": {
                "id": "att-txt",
                "filename": "metrics.csv",
                "media_type": "text/csv",
                "kind": "text",
                "content_bytes": txt,
            },
        }
        blocks = [
            attachment_to_content_block(att_rows[k]) for k in ("att-img", "att-pdf", "att-txt")
        ]
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [{"type": "text", "text": "Analyze"}, *blocks]},
            {"role": "assistant", "content": "Done."},
        ]

        oai_profile = ModelProfile(name="gpt", model="gpt-5", provider="openai-responses")
        oai_items = openai_input(oai_profile, messages)
        oai_content = oai_items[1]["content"]
        self.assertEqual(oai_content[0], {"type": "input_text", "text": "Analyze"})
        self.assertEqual(oai_content[1]["type"], "input_image")
        self.assertTrue(oai_content[1]["image_url"].startswith("data:image/png;base64,"))
        self.assertEqual(oai_content[2]["type"], "input_file")
        self.assertEqual(oai_content[2]["filename"], "kap.pdf")
        self.assertEqual(oai_content[3]["type"], "input_text")
        self.assertIn("KCHOL,42.5", oai_content[3]["text"])

        chat_profile = ModelProfile(name="chat", model="gpt-4o", provider="chat")
        chat_kwargs = build_create_kwargs(chat_profile, messages, max_tokens=200)
        chat_content = chat_kwargs["messages"][1]["content"]
        self.assertEqual(chat_content[1]["type"], "image_url")
        self.assertEqual(chat_content[2]["type"], "file")
        self.assertEqual(chat_content[2]["file"]["filename"], "kap.pdf")

        ant_profile = ModelProfile(name="claude", model="claude-sonnet", provider="anthropic")
        _, ant_msgs = anthropic_messages(ant_profile, messages)
        self.assertEqual(ant_msgs[0]["content"][1]["source"]["media_type"], "image/png")
        self.assertEqual(ant_msgs[0]["content"][2]["source"]["media_type"], "application/pdf")

        _, gem_contents = gemini_contents(messages)
        gem_parts = gem_contents[0].parts
        self.assertEqual(gem_parts[1].inline_data.mime_type, "image/png")
        self.assertEqual(gem_parts[1].inline_data.data, png)
        self.assertEqual(gem_parts[2].inline_data.mime_type, "application/pdf")
        self.assertEqual(gem_parts[2].inline_data.data, pdf)

        huge_img = [
            {
                "role": "user",
                "content": [
                    {"type": "image", "media_type": "image/png", "data_b64": "A" * 500_000}
                ],
            }
        ]
        self.assertLess(estimate_tokens(huge_img), 5_000)
        self.assertLess(_estimate_input_tokens(huge_img, None), 5_000)

        dehydrated = dehydrate_continuation_messages(messages[1:])
        self.assertNotIn("A" * 16, json.dumps(dehydrated))
        self.assertEqual(dehydrated[0]["content"][1]["type"], "attachment_ref")

        rehydrated = hydrate_history_messages(dehydrated, att_rows)
        self.assertEqual(
            rehydrated[0]["content"][1]["data_b64"], base64.b64encode(png).decode("ascii")
        )
        self.assertEqual(
            rehydrated[0]["content"][2]["data_b64"], base64.b64encode(pdf).decode("ascii")
        )
        fallback = hydrate_history_messages(dehydrated, {})
        self.assertIn("[Attachment unavailable: chart.png]", fallback[0]["content"][1]["text"])

    async def test_report_summary_normalization_and_stub_verdict_header(self) -> None:
        from trading_r1.saas.engine import (
            EngineRunRequest,
            StubResearchEngine,
            normalize_report_summary,
        )

        self.assertIsNone(normalize_report_summary(None))
        self.assertIsNone(normalize_report_summary({}))
        self.assertIsNone(normalize_report_summary({"ticker": "  ", "rating": True, "extra": "x"}))
        self.assertEqual(
            normalize_report_summary(
                {
                    "ticker": " XIST:THYAO ",
                    "rating": "Constructive",
                    "confidence": "High",
                    "price": "312.50 TRY",
                    "as_of": "2026-11-25",
                    "ignored": "secret",
                }
            ),
            {
                "ticker": "XIST:THYAO",
                "rating": "Constructive",
                "confidence": "High",
                "price": "312.50 TRY",
                "as_of": "2026-11-25",
            },
        )

        outcome = await StubResearchEngine(step_delay_s=0).execute(
            EngineRunRequest(
                workspace_id=str(uuid4()),
                session_id=str(uuid4()),
                run_id=str(uuid4()),
                question="Review THYAO margins",
                mode="auto",
                history=[],
                prior_evidence=[],
                next_evidence_num=1,
                prior_sources=[],
                decision_checkpoint=None,
                model_profile="stub",
                reader_profile=None,
                enable_istfin=False,
                allowed_tools=(),
                per_run_timeout_s=30,
                per_run_tool_limit=5,
                provider_credentials={},
            ),
            on_event=lambda _kind, _payload: None,
        )
        self.assertEqual(outcome.status, "completed")
        self.assertIsNotNone(outcome.report_summary)
        self.assertEqual(outcome.report_summary["ticker"], "XIST:THYAO")
