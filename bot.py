#!/usr/bin/env python3
"""Run the auto option bot once (profit-taking + covered call selling)."""

import argparse

import config
from helper_functions import get_or_create_app, run_bot


def main():
    parser = argparse.ArgumentParser(description="IBKR Auto Option Bot")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log actions without placing orders",
    )
    parser.add_argument(
        "--account",
        default=config.IB_ACCOUNT,
        help="IBKR account ID (default from config/env)",
    )
    args = parser.parse_args()

    app = get_or_create_app()
    if app is None:
        raise SystemExit(
            f"Could not connect to IBKR at {config.IB_HOST}:{config.IB_PORT}. "
            "Ensure TWS/IB Gateway is running with API enabled."
        )
    run_bot(app, account=args.account, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
