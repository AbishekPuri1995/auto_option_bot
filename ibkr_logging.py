"""
Structured logging for the IBKR API wrapper.

IBKR sends errors, warnings, and info through EWrapper.error() — see:
https://interactivebrokers.github.io/tws-api/message_codes.html
"""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from typing import Optional

import config

# --- IBKR message code classification (TWS API message codes doc) ---

# Routine status / connectivity OK — safe to ignore
INFO_CODES = frozenset({
    2104,  # Market data farm connection is OK
    2106,  # Historical data farm is connected
    2107,  # Historical data farm inactive (on demand)
    2108,  # Market data farm inactive (on demand)
    2158,  # Sec-def data farm connection is OK
    2119,  # Market data farm is connecting
    2100,  # Account data subscription replaced (informational)
})

# Warnings — log but usually non-fatal
WARNING_CODES = frozenset({
    2101, 2102, 2103, 2105, 2109, 2110, 2137, 2168, 2169,
    1101, 1102,  # Connectivity restored
})

# Connection / session failures
CONNECTIVITY_CODES = frozenset({
    502, 503, 504, 326, 501, 1100, 1300,
})

# Order / request validation errors (reqId usually meaningful)
REQUEST_ERROR_CODES = frozenset(range(100, 600))

_LOGGERS_CONFIGURED = False


# Expected during option-chain scans (invalid contracts, cancel races)
HARMLESS_REQUEST_CODES = frozenset({200, 300})


def classify_ib_message(error_code: int) -> tuple[int, str]:
    """Return (logging level, category label) for an IBKR error code."""
    if error_code in INFO_CODES:
        return logging.DEBUG, "info"
    if error_code in HARMLESS_REQUEST_CODES:
        return logging.DEBUG, "request"
    if error_code in CONNECTIVITY_CODES:
        return logging.ERROR, "connectivity"
    if error_code in WARNING_CODES:
        return logging.WARNING, "warning"
    if error_code in REQUEST_ERROR_CODES:
        return logging.WARNING, "request"
    return logging.ERROR, "error"


def format_ib_message(
    req_id: int,
    error_code: int,
    error_string: str,
    advanced_reject: str = "",
) -> str:
    category = classify_ib_message(error_code)[1]
    parts = [f"[{category.upper()}]", f"reqId={req_id}", f"code={error_code}", error_string]
    if advanced_reject:
        parts.append(f"reject={advanced_reject}")
    return " | ".join(parts)


def setup_logging(
    log_dir: Optional[str] = None,
    log_level: Optional[str] = None,
    ibapi_log_level: Optional[str] = None,
) -> None:
    """Configure application and ibapi library loggers (idempotent)."""
    global _LOGGERS_CONFIGURED
    if _LOGGERS_CONFIGURED:
        return

    log_dir = log_dir or os.path.join(config.DATA_DIR, "logs")
    log_level = (log_level or config.LOG_LEVEL).upper()
    ibapi_log_level = (ibapi_log_level or config.IBAPI_LOG_LEVEL).upper()
    os.makedirs(log_dir, exist_ok=True)

    level = getattr(logging, log_level, logging.INFO)
    ibapi_level = getattr(logging, ibapi_log_level, logging.WARNING)

    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    console_fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    # Root / app file handler
    file_handler = RotatingFileHandler(
        os.path.join(log_dir, "auto_option_bot.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    file_handler.setLevel(level)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(console_fmt)
    console_handler.setLevel(level)

    for name in ("ibkr", "ibkr.api", "bot"):
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.propagate = False
        logger.addHandler(file_handler)
        logger.addHandler(console_handler)

    # IB-specific API message log (errors, orders, connectivity)
    ib_file = RotatingFileHandler(
        os.path.join(log_dir, "ibkr_api.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    ib_file.setFormatter(fmt)
    ib_file.setLevel(logging.DEBUG)
    ib_logger = logging.getLogger("ibkr.api")
    ib_logger.addHandler(ib_file)

    # Quiet noisy ibapi library internals unless debugging
    logging.getLogger("ibapi").setLevel(ibapi_level)

    _LOGGERS_CONFIGURED = True


def get_logger(name: str = "ibkr") -> logging.Logger:
    setup_logging()
    return logging.getLogger(name)
