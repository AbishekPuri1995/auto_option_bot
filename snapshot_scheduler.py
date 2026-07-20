#!/usr/bin/env python3
"""
Background position snapshot scheduler.

Runs independently of the Streamlit dashboard and stores prices, PnL,
and option greeks every POSITION_SNAPSHOT_INTERVAL_MINUTES (default 10).

Usage:
    python snapshot_scheduler.py
"""

import time

import config
from helper_functions import (
    ensure_connection,
    get_or_create_app,
    save_position_snapshots,
    update_portfolio,
)
from ibkr_api import disconnect_ib
from ibkr_logging import get_logger

logger = get_logger("bot")


def main() -> None:
    interval_sec = config.POSITION_SNAPSHOT_INTERVAL_MINUTES * 60
    logger.info(
        "Position snapshot scheduler started — every %s minutes",
        config.POSITION_SNAPSHOT_INTERVAL_MINUTES,
    )
    print(
        f"Snapshot scheduler running every {config.POSITION_SNAPSHOT_INTERVAL_MINUTES} min. "
        "Press Ctrl+C to stop."
    )

    app = get_or_create_app()
    if app is None:
        raise SystemExit(
            f"Could not connect to IBKR at {config.IB_HOST}:{config.IB_PORT}. "
            "Ensure TWS/IB Gateway is running with API enabled."
        )

    try:
        while True:
            try:
                app = ensure_connection(app)
                update_portfolio(app, config.IB_ACCOUNT)
                count = save_position_snapshots(app)
                print(
                    f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                    f"Saved snapshot for {count} position(s)"
                )
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                logger.exception("Snapshot failed: %s", exc)
                print(f"Snapshot error: {exc} — retrying next interval")

            time.sleep(interval_sec)
    except KeyboardInterrupt:
        print("\nStopping snapshot scheduler...")
    finally:
        disconnect_ib(app, config.IB_ACCOUNT)


if __name__ == "__main__":
    main()
