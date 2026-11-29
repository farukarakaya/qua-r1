# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""OIDC login, signed session cookies, CSRF checks, and active workspace authorization."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

import httpx
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.hashes import SHA256
from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import identity_tx, utc_now, workspace_tx
from trading_r1.saas.models import memberships, users, workspaces


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def sign_token(payload: dict[str, Any], secret: str) -> str:
    body = _b64u_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64u_encode(sig)}"


def verify_token(token: str, secret: str, *, now: int | None = None) -> dict[str, Any] | None:
    body, dot, sig_b64 = token.partition(".")
    if not dot or not body or not sig_b64:
        return None
    expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    try:
        actual = _b64u_decode(sig_b64)
        if not hmac.compare_digest(actual, expected):
            return None
        data = json.loads(_b64u_decode(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    exp = data.get("exp")
    if (
        isinstance(exp, bool)
        or not isinstance(exp, int)
        or exp <= (int(time.time()) if now is None else now)
    ):
        return None
    return data


@dataclass(frozen=True)
class Actor:
    """Authenticated user extracted from the signed session cookie."""

    user_id: UUID
    csrf_token: str


@dataclass(frozen=True)
class WorkspaceMembership:
    """Verified active membership in one workspace."""

    workspace_id: UUID
    user_id: UUID
    role: str
    csrf_token: str


def _int_from_b64(value: str) -> int:
    return int.from_bytes(_b64u_decode(value), "big")


def _verify_jwk_signature(jwk: dict[str, Any], alg: str, signing_input: bytes, sig: bytes) -> bool:
    if not isinstance(jwk, dict):
        return False
    kty = jwk.get("kty")
    if alg == "RS256" and kty == "RSA":
        try:
            pub = rsa.RSAPublicNumbers(
                _int_from_b64(jwk["e"]), _int_from_b64(jwk["n"])
            ).public_key()
            pub.verify(sig, signing_input, padding.PKCS1v15(), SHA256())
            return True
        except (KeyError, ValueError, TypeError, Exception):
            return False
    if alg == "ES256" and kty == "EC" and jwk.get("crv") == "P-256":
        if len(sig) != 64:
            return False
        half = len(sig) // 2
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

        try:
            pub = ec.EllipticCurvePublicNumbers(
                _int_from_b64(jwk["x"]), _int_from_b64(jwk["y"]), ec.SECP256R1()
            ).public_key()
            der_sig = encode_dss_signature(
                int.from_bytes(sig[:half], "big"), int.from_bytes(sig[half:], "big")
            )
            pub.verify(der_sig, signing_input, ec.ECDSA(SHA256()))
            return True
        except (KeyError, ValueError, TypeError, Exception):
            return False
    return False


class OidcClient:
    """Minimal OIDC Authorization Code + PKCE client with injectable HTTP transport."""

    def __init__(
        self,
        config: HostedConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._cfg = config
        self._transport = transport

    def configured(self) -> bool:
        return bool(self._cfg.oidc_issuer and self._cfg.oidc_client_id)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=10.0, transport=self._transport)

    async def discovery(self) -> dict[str, Any]:
        url = self._cfg.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration"
        async with self._client() as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.json()

    async def build_login_url(self) -> tuple[str, dict[str, Any]]:
        doc = await self.discovery()
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = _b64u_encode(hashlib.sha256(verifier.encode("ascii")).digest())
        params = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": self._cfg.oidc_client_id,
                "redirect_uri": self._cfg.oidc_redirect_uri,
                "scope": self._cfg.oidc_scopes,
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        sep = "&" if "?" in doc["authorization_endpoint"] else "?"
        return f"{doc['authorization_endpoint']}{sep}{params}", {
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "exp": int(time.time()) + 600,
        }

    async def exchange_and_verify(
        self, *, code: str, verifier: str, expected_nonce: str
    ) -> dict[str, Any]:
        doc = await self.discovery()
        async with self._client() as client:
            token_resp = await client.post(
                doc["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self._cfg.oidc_redirect_uri,
                    "client_id": self._cfg.oidc_client_id,
                    "client_secret": self._cfg.oidc_client_secret,
                    "code_verifier": verifier,
                },
            )
            token_resp.raise_for_status()
            id_token = token_resp.json().get("id_token")
            if not isinstance(id_token, str):
                raise ValueError("OIDC token response missing id_token")
            jwks_resp = await client.get(doc["jwks_uri"])
            jwks_resp.raise_for_status()
            keys = jwks_resp.json().get("keys") or []
        return self.verify_id_token(id_token, keys=keys, expected_nonce=expected_nonce)

    def verify_id_token(
        self,
        id_token: str,
        *,
        keys: list[dict[str, Any]],
        expected_nonce: str,
        now: int | None = None,
    ) -> dict[str, Any]:
        parts = id_token.split(".")
        if len(parts) != 3:
            raise ValueError("malformed JWT")
        hdr_b64, pay_b64, sig_b64 = parts
        header = json.loads(_b64u_decode(hdr_b64))
        claims = json.loads(_b64u_decode(pay_b64))
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise ValueError("malformed JWT")
        alg = header.get("alg")
        if alg not in ("RS256", "ES256"):
            raise ValueError(f"unsupported JWT algorithm {alg!r}")
        kid = header.get("kid")
        candidates = [
            k
            for k in keys
            if isinstance(k, dict)
            and (not kid or k.get("kid") == kid)
            and k.get("use") in (None, "sig")
            and k.get("alg") in (None, alg)
        ]
        signing_input = f"{hdr_b64}.{pay_b64}".encode("ascii")
        sig = _b64u_decode(sig_b64)
        if not any(_verify_jwk_signature(jwk, alg, signing_input, sig) for jwk in candidates):
            raise ValueError("invalid ID token signature")
        ts = int(time.time()) if now is None else now
        if claims.get("iss") != self._cfg.oidc_issuer:
            raise ValueError("ID token issuer mismatch")
        aud = claims.get("aud")
        aud_ok = (
            aud == self._cfg.oidc_client_id
            if isinstance(aud, str)
            else isinstance(aud, list) and self._cfg.oidc_client_id in aud
        )
        if not aud_ok:
            raise ValueError("ID token audience mismatch")
        if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != self._cfg.oidc_client_id:
            raise ValueError("ID token azp mismatch")
        exp = claims.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, int | float) or exp <= ts:
            raise ValueError("ID token expired")
        if claims.get("nonce") != expected_nonce:
            raise ValueError("ID token nonce mismatch")
        if not claims.get("sub"):
            raise ValueError("ID token missing sub")
        return claims


async def upsert_user(
    engine: AsyncEngine,
    *,
    issuer: str,
    subject: str,
    display_name: str,
    email: str | None = None,
) -> UUID:
    """Insert or update a user by ``(identity_issuer, identity_subject)``."""
    now = utc_now()
    uid = uuid.uuid4()
    async with identity_tx(engine) as conn:
        stmt = (
            pg.insert(users)
            .values(
                id=uid,
                identity_issuer=issuer,
                identity_subject=subject,
                email=email,
                display_name=display_name,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                constraint="uq_users_identity",
                set_={
                    "email": email,
                    "display_name": display_name,
                    "updated_at": now,
                },
            )
            .returning(users.c.id)
        )
        resolved = await conn.scalar(stmt)
        assert resolved is not None
        return resolved


def set_session_cookie(
    response: Response,
    *,
    user_id: UUID,
    config: HostedConfig,
    secret: str,
    csrf_token: str | None = None,
) -> str:
    csrf = csrf_token or secrets.token_urlsafe(24)
    token = sign_token(
        {
            "uid": str(user_id),
            "csrf": csrf,
            "exp": int(time.time()) + config.session_ttl_s,
        },
        secret,
    )
    response.set_cookie(
        key=config.cookie_name,
        value=token,
        max_age=config.session_ttl_s,
        httponly=True,
        secure=config.cookie_secure,
        samesite="lax",
        path="/",
    )
    return csrf


def _parse_actor(request: Request) -> Actor:
    config: HostedConfig = request.app.state.config
    secret: str = request.app.state.session_secret
    raw = request.cookies.get(config.cookie_name)
    if not raw:
        raise HTTPException(status_code=401, detail="Authentication required.")
    payload = verify_token(raw, secret)
    if not payload or not payload.get("uid") or not payload.get("csrf"):
        raise HTTPException(status_code=401, detail="Session expired or invalid.")
    try:
        uid = UUID(str(payload["uid"]))
    except ValueError as err:
        raise HTTPException(status_code=401, detail="Session invalid.") from err
    return Actor(user_id=uid, csrf_token=str(payload["csrf"]))


async def require_actor(request: Request) -> Actor:
    return _parse_actor(request)


async def verify_csrf(request: Request, actor: Annotated[Actor, Depends(require_actor)]) -> Actor:
    """Enforce CSRF token and same-origin check on authenticated state-changing requests."""
    config: HostedConfig = request.app.state.config
    origin = request.headers.get("origin")
    if origin and config.app_origin and origin.rstrip("/") != config.app_origin.rstrip("/"):
        raise HTTPException(status_code=403, detail="Origin mismatch.")
    given = request.headers.get("x-csrf-token", "")
    if not given or not hmac.compare_digest(given, actor.csrf_token):
        raise HTTPException(status_code=403, detail="CSRF token invalid.")
    return actor


async def check_workspace_membership(
    engine: AsyncEngine, workspace_id: UUID, user_id: UUID
) -> str | None:
    """Return active role (owner/member) if workspace is active and user is not revoked."""
    async with workspace_tx(engine, workspace_id, user_id) as conn:
        row = (
            await conn.execute(
                sa.select(memberships.c.role, workspaces.c.state)
                .select_from(
                    memberships.join(workspaces, workspaces.c.id == memberships.c.workspace_id)
                )
                .where(
                    memberships.c.workspace_id == workspace_id,
                    memberships.c.user_id == user_id,
                    memberships.c.revoked_at.is_(None),
                )
            )
        ).first()
    if row is None or row.state != "active":
        return None
    return str(row.role)


async def require_workspace_member(
    workspace_id: UUID,
    request: Request,
    actor: Annotated[Actor, Depends(require_actor)],
) -> WorkspaceMembership:
    engine: AsyncEngine = request.app.state.engine
    role = await check_workspace_membership(engine, workspace_id, actor.user_id)
    if role is None:
        raise HTTPException(status_code=404, detail="Resource not found.")
    return WorkspaceMembership(
        workspace_id=workspace_id,
        user_id=actor.user_id,
        role=role,
        csrf_token=actor.csrf_token,
    )


async def require_workspace_owner(
    member: Annotated[WorkspaceMembership, Depends(require_workspace_member)],
) -> WorkspaceMembership:
    if member.role != "owner":
        raise HTTPException(status_code=403, detail="Workspace owner access required.")
    return member
