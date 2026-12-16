# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""`trading-r1`: CLI entrypoint for the hosted Qua SaaS service and worker."""

from __future__ import annotations

import argparse
from pathlib import Path

from trading_r1 import __version__
from trading_r1.cli import saas as saas_cli


def main(argv: list[str] | None = None) -> None:
    """Entry point. Accepts `trading-r1 saas ...` or direct SaaS subcommands."""
    pre = argparse.ArgumentParser(prog="trading-r1", add_help=False, allow_abbrev=False)
    pre.add_argument(
        "-e", "--env-file", type=Path, metavar="FILE", help="load environment variables from FILE"
    )
    pre.add_argument(
        "-c", "--config", type=Path, metavar="YAML", help="load YAML configuration from FILE"
    )
    pre_args, rest = pre.parse_known_args(argv)
    if rest and rest[0] == "saas":
        forwarded: list[str] = []
        if pre_args.env_file is not None:
            forwarded.extend(["--env-file", str(pre_args.env_file)])
        if pre_args.config is not None:
            forwarded.extend(["--config", str(pre_args.config)])
        raise SystemExit(saas_cli.main([*forwarded, *rest[1:]]))

    ap = argparse.ArgumentParser(
        prog="trading-r1",
        description="Qua SaaS CLI (use `trading-r1 saas --help` for commands)",
        parents=[pre],
    )
    ap.add_argument("--version", action="version", version=f"trading-r1 {__version__}")
    ap.parse_args(argv)
    ap.print_help()


if __name__ == "__main__":
    main()
