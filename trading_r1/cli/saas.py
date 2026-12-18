# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""CLI commands for the hosted Qua SaaS service and worker (``trading-r1 saas``)."""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
import threading
from collections.abc import Mapping
from pathlib import Path

import uvicorn

from trading_r1.providers import ProfileSelectionError
from trading_r1.saas.app import create_hosted_app
from trading_r1.saas.config import HostedConfig, load_env_map
from trading_r1.saas.migrate import apply_role_grants, provision_workspace, run_migrations
from trading_r1.saas.wiki.jobs import create_wiki_client, run_deep_dive_sweep
from trading_r1.saas.worker import start_worker, stop_worker


def _cmd_migrate(args: argparse.Namespace, cfg: HostedConfig) -> int:
    url = args.database_url or cfg.effective_migrator_url()
    if not url:
        print("Error: QUA_SAAS_DATABASE_URL or --database-url is required.", file=sys.stderr)
        return 2
    run_migrations(url)
    if args.apply_roles:
        apply_role_grants(
            url,
            api_role=args.api_role,
            api_password=args.api_password,
            worker_role=args.worker_role,
            worker_password=args.worker_password,
        )
    print("Qua SaaS migrations complete.")
    return 0


def _cmd_provision(args: argparse.Namespace, cfg: HostedConfig) -> int:
    url = args.database_url or cfg.effective_migrator_url()
    if not url:
        print("Error: QUA_SAAS_DATABASE_URL or --database-url is required.", file=sys.stderr)
        return 2
    budget = args.budget if args.budget is not None else cfg.default_workspace_budget
    wid, uid = provision_workspace(
        url,
        slug=args.slug,
        name=args.name,
        owner_issuer=args.issuer,
        owner_subject=args.subject,
        owner_name=args.owner_name,
        owner_email=args.email,
        budget_limit=budget,
    )
    print(f"Provisioned workspace_id={wid} owner_user_id={uid}")
    return 0


def _with_origin(
    cfg: HostedConfig, env_map: Mapping[str, str], host: str, port: int
) -> HostedConfig:
    default_origin = HostedConfig.model_fields["app_origin"].default
    if env_map.get("QUA_SAAS_APP_ORIGIN", "").strip() or cfg.app_origin != default_origin:
        return cfg
    return cfg.model_copy(update={"app_origin": f"http://{host}:{port}"})


def _cmd_api(args: argparse.Namespace, cfg: HostedConfig) -> int:
    if not cfg.database_url:
        print("Error: QUA_SAAS_DATABASE_URL is required.", file=sys.stderr)
        return 2
    app = create_hosted_app(cfg)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def _cmd_worker(_args: argparse.Namespace, cfg: HostedConfig) -> int:
    if not cfg.effective_worker_url():
        print("Error: QUA_SAAS_DATABASE_URL is required.", file=sys.stderr)
        return 2
    start_worker(cfg)
    stop_event = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    try:
        stop_event.wait()
    finally:
        stop_worker()
    return 0


def _cmd_dev(args: argparse.Namespace, cfg: HostedConfig) -> int:
    if not cfg.database_url:
        print("Error: QUA_SAAS_DATABASE_URL is required.", file=sys.stderr)
        return 2
    dev_cfg = cfg.model_copy(
        update={
            "dev_auth_enabled": True,
            "cookie_secure": False,
        }
    )
    run_migrations(dev_cfg.effective_migrator_url())
    start_worker(dev_cfg)
    try:
        app = create_hosted_app(dev_cfg)
        uvicorn.run(app, host=args.host, port=args.port)
    finally:
        stop_worker()
    return 0


def _cmd_deep_dive(args: argparse.Namespace, cfg: HostedConfig) -> int:
    url = cfg.effective_worker_url()
    if not url:
        print("Error: QUA_SAAS_DATABASE_URL is required.", file=sys.stderr)
        return 2
    force_mode = "full" if args.full else ("delta" if args.delta else None)
    if args.sweep or args.enqueue:
        if args.sweep and (not cfg.wiki_deep_dive_enabled or not cfg.wiki_deep_dive_symbols):
            print(
                "Error: enable wiki_deep_dive_enabled and set wiki_deep_dive_symbols.",
                file=sys.stderr,
            )
            return 2
        symbols = None
        if args.enqueue:
            try:
                symbols = HostedConfig.normalize_deep_dive_symbols(tuple(args.symbols))
            except ValueError as exc:
                print(f"Invalid deep-dive symbol: {exc}", file=sys.stderr)
                return 2
        action = force_mode
        if args.verify_only:
            action = "verify_only"
        elif args.unverified:
            action = "unverified"
        client = create_wiki_client(cfg)
        try:
            queued = asyncio.run(run_deep_dive_sweep(cfg, client, action=action, symbols=symbols))
        finally:
            client.destroy()
        checked = len(symbols if symbols is not None else cfg.wiki_deep_dive_symbols)
        print(f"Deep-dive sweep: checked={checked} queued={queued}")
        return 0

    from sqlalchemy.pool import NullPool

    from trading_r1.saas.db import create_hosted_async_engine
    from trading_r1.saas.wiki.deep_dives import CompanyDeepDiveBuilder

    async def _run() -> int:
        db = create_hosted_async_engine(url, poolclass=NullPool)
        try:
            builder = CompanyDeepDiveBuilder(
                db,
                model_profile=args.profile or cfg.wiki_deep_dive_model_profile or cfg.model_profile,
                reader_profile=cfg.reader_profile,
                allowed_tools=cfg.allowed_tools,
                provider_credentials=cfg.provider_credentials,
                full_rebuild_days=cfg.wiki_deep_dive_full_rebuild_days,
            )
            failed = 0
            for sym in args.symbols:
                if args.verify_only:
                    outcome = await builder.verify_only(sym)
                    print(f"{sym} verification={outcome}")
                    if outcome not in ("verified", "already_verified"):
                        failed += 1
                    continue
                res = await builder.build(sym, force_mode=force_mode)
                print(
                    f"{res.symbol}: status={res.status} mode={res.mode} "
                    f"version={res.version} period={res.as_of_period} "
                    f"seq={res.as_of_commit_seq}" + (f" error={res.error}" if res.error else "")
                )
                if res.status == "failed":
                    failed += 1
            return 1 if failed else 0
        finally:
            await db.dispose()

    return asyncio.run(_run())


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="trading-r1 saas", description="Qua multi-tenant SaaS tools")
    ap.add_argument(
        "-e",
        "--env-file",
        type=Path,
        default=None,
        metavar="FILE",
        help="load environment variables from FILE (defaults to .env if present)",
    )
    ap.add_argument("-c", "--config", type=Path, metavar="YAML", help="load YAML configuration")
    sub = ap.add_subparsers(dest="command", required=True)

    p_mig = sub.add_parser("migrate", help="Run qua Alembic and dbos migrations")
    p_mig.add_argument("--database-url", default="")
    p_mig.add_argument("--apply-roles", action="store_true")
    p_mig.add_argument("--api-role", default="qua_api")
    p_mig.add_argument("--api-password", default=None)
    p_mig.add_argument("--worker-role", default="qua_worker")
    p_mig.add_argument("--worker-password", default=None)

    p_prov = sub.add_parser("provision", help="Provision a workspace and owner")
    p_prov.add_argument("--database-url", default="")
    p_prov.add_argument("--slug", required=True)
    p_prov.add_argument("--name", required=True)
    p_prov.add_argument("--issuer", default="dev")
    p_prov.add_argument("--subject", required=True)
    p_prov.add_argument("--owner-name", required=True)
    p_prov.add_argument("--email", default=None)
    p_prov.add_argument("--budget", type=int, default=None)

    p_api = sub.add_parser("api", help="Run the hosted FastAPI server")
    p_api.add_argument("--host", default=None)
    p_api.add_argument("--port", type=int, default=None)

    sub.add_parser("worker", help="Run the DBOS research worker")

    p_dev = sub.add_parser("dev", help="Run API + worker together for local development")
    p_dev.add_argument("--host", default=None)
    p_dev.add_argument("--port", type=int, default=None)

    p_dd = sub.add_parser(
        "deep-dive", help="Build or delta-update cached structural BIST deep dives"
    )
    p_dd.add_argument("symbols", nargs="*", help="One or more BIST symbols, e.g. ENKAI NTGAZ")
    target = p_dd.add_mutually_exclusive_group()
    target.add_argument(
        "--sweep", action="store_true", help="Queue configured symbols, due builds by default"
    )
    target.add_argument("--enqueue", action="store_true", help="Queue the named symbols and exit")
    mode_grp = p_dd.add_mutually_exclusive_group()
    mode_grp.add_argument(
        "--unverified",
        action="store_true",
        help="With --sweep, fully rebuild only existing unverified dossiers",
    )
    mode_grp.add_argument(
        "--verify-only",
        action="store_true",
        help="Check saved dossiers against retained evidence without rebuilding",
    )
    mode_grp.add_argument("--full", action="store_true", help="Force a clean-slate full rebuild")
    mode_grp.add_argument("--delta", action="store_true", help="Force an incremental delta update")
    p_dd.add_argument("--profile", default=None, help="Optional model profile override")

    args = ap.parse_args(argv)
    if args.command == "deep-dive":
        if args.sweep and (args.symbols or args.delta):
            p_dd.error("--sweep cannot be combined with symbols or --delta")
        if args.unverified and not args.sweep:
            p_dd.error("--unverified requires --sweep")
        if (args.sweep or args.enqueue) and args.profile is not None:
            p_dd.error("background jobs use the worker profile and cannot take --profile")
        if not args.sweep and not args.symbols:
            p_dd.error("provide at least one symbol or use --sweep")
    try:
        env_map = load_env_map(args.env_file, config_file=args.config)
    except OSError as err:
        env_label = str(args.env_file or ".env")
        print(f"Error: cannot read environment file {env_label!r}: {err}", file=sys.stderr)
        return 2
    except ValueError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 2
    try:
        cfg = HostedConfig.from_env(env_map)
    except (ValueError, ProfileSelectionError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 2
    if args.command in ("api", "dev"):
        args.host = args.host if args.host is not None else cfg.api_host
        args.port = args.port if args.port is not None else cfg.api_port
        cfg = _with_origin(cfg, env_map, args.host, args.port)
    handlers = {
        "migrate": _cmd_migrate,
        "provision": _cmd_provision,
        "api": _cmd_api,
        "worker": _cmd_worker,
        "dev": _cmd_dev,
        "deep-dive": _cmd_deep_dive,
    }
    return handlers[args.command](args, cfg)
