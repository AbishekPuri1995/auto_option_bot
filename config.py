import os
from dotenv import load_dotenv

load_dotenv()

IB_HOST = os.getenv("IB_HOST", "127.0.0.1")
IB_PORT = int(os.getenv("IB_PORT", "7497"))  # 7497 paper, 7496 live
IB_CLIENT_ID = int(os.getenv("IB_CLIENT_ID", "1"))
IB_ACCOUNT = os.getenv("IB_ACCOUNT", "")  # leave empty for default account

PROFIT_TAKE_PCT = float(os.getenv("PROFIT_TAKE_PCT", "5.0"))
MIN_COVERAGE_PCT = float(os.getenv("MIN_COVERAGE_PCT", "30.0"))
TARGET_PREMIUM_PCT = float(os.getenv("TARGET_PREMIUM_PCT", "2.0"))
MIN_DTE = int(os.getenv("MIN_DTE", "30"))
MAX_DTE = int(os.getenv("MAX_DTE", "90"))

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
PORTFOLIO_CSV = os.path.join(DATA_DIR, "portfolio_data.csv")
GREEKS_CSV = os.path.join(DATA_DIR, "greeks_summary.csv")
POSITION_SNAPSHOTS_CSV = os.path.join(DATA_DIR, "position_snapshots.csv")
LAST_SNAPSHOT_FILE = os.path.join(DATA_DIR, ".last_position_snapshot")
ACTIONS_LOG = os.path.join(DATA_DIR, "actions_log.csv")
PNL_LOG = os.path.join(DATA_DIR, "pnl_log.csv")

# How often to persist prices, PnL, and option greeks (minutes)
POSITION_SNAPSHOT_INTERVAL_MINUTES = int(os.getenv("POSITION_SNAPSHOT_INTERVAL_MINUTES", "10"))

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
IBAPI_LOG_LEVEL = os.getenv("IBAPI_LOG_LEVEL", "WARNING")
# 1=live, 2=frozen, 3=delayed, 4=delayed frozen (best when market closed)
MARKET_DATA_TYPE = int(os.getenv("MARKET_DATA_TYPE", "4"))

VOL_SMILE_MAX_STRIKES = int(os.getenv("VOL_SMILE_MAX_STRIKES", "12"))
VOL_SMILE_IV_TIMEOUT = float(os.getenv("VOL_SMILE_IV_TIMEOUT", "2.0"))

# HK option commission (per contract, per trade leg): rate × option value + exchange fee
HK_OPTION_COMMISSION_RATE = float(os.getenv("HK_OPTION_COMMISSION_RATE", "0.002"))
HK_OPTION_EXCHANGE_FEE = float(os.getenv("HK_OPTION_EXCHANGE_FEE", "1.0"))

PNL_COLUMNS = [
    "timestamp",
    "symbol",
    "event_type",
    "trade_details",
    "pnl",
    "pnl_pct",
    "dry_run",
    "order_id",
]

POSITION_SNAPSHOT_COLUMNS = [
    "timestamp",
    "symbol",
    "secType",
    "conId",
    "position",
    "marketPrice",
    "marketValue",
    "avgCost",
    "unrealizedPNL",
    "realizedPNL",
    "pnl_pct",
    "currency",
    "exchange",
    "expiry",
    "strike",
    "right",
    "multiplier",
    "delta",
    "theta",
    "gamma",
    "vega",
    "impliedVol",
    "underlyingPrice",
]
