# Auto Option Bot

Automated IBKR options bot with profit-taking, covered call selling, and a Streamlit portfolio dashboard.

## Features

- **Connect to IBKR** via TWS or IB Gateway (paper or live)
- **Profit taking**: Closes any option position at **5%+ profit** (long options that rose, or short options that decayed) using **limit orders at the current market price**
- **Covered calls**: For stocks with **less than 30% call coverage**, finds and sells a call with premium ~**2% of stock price**, **30–90 DTE**
- **Streamlit dashboard**: Live portfolio view, Greeks summary, P&L history charts, and bot action log

## Prerequisites

1. [Interactive Brokers](https://www.interactivebrokers.com/) account
2. **TWS** or **IB Gateway** running with API enabled:
   - Configure → API → Settings → Enable ActiveX and Socket Clients
   - Paper trading port: **7497**, Live: **7496**
3. Python 3.10+

## Setup

```bash
cd auto_option_bot
python -m venv .venv

# Windows (PowerShell)
.venv\Scripts\Activate.ps1

pip install -r requirements.txt
copy .env.example .env
```

> **Note:** If `python` on your PATH points to MSYS2/MinGW, use a standard CPython instead (e.g. from [python.org](https://www.python.org/downloads/) or `uv python install 3.11`). MSYS2 Python may fail to install pandas due to missing prebuilt wheels.

Edit `.env` with your connection settings if needed.

## Usage

### Streamlit dashboard

```bash
streamlit run dashboard.py
```

The dashboard shows positions, coverage alerts, profit alerts, P&L charts, and lets you trigger the bot manually.

### Run bot once (CLI)

```bash
# Live orders
python bot.py

# Preview without placing orders
python bot.py --dry-run
```

### Schedule with Task Scheduler / cron

Run `python bot.py` on a schedule (e.g. every 15 minutes during market hours).

## How it works

### Profit taking (5%)

| Position | Profit when |
|----------|-------------|
| Long option (bought) | Current value ≥ 5% above cost |
| Short option (sold) | Current value ≤ 5% below credit received |

Orders are sent as **DAY limit orders** at the current market price.

### Covered call selling (< 30% coverage)

Coverage = `(short call contracts × 100) / stock shares × 100%`

If coverage < 30%, the bot searches the option chain for a call where:
- Expiration is **30–90 days** out
- Bid is closest to **2% of the stock price**
- Strike is at or above the current stock price (OTM preferred)

It sells enough contracts to move toward 30% coverage (minimum 1 contract).

### PnL log (`data/pnl_log.csv`)

All PnL events are written to a single CSV for analysis:

| Column | Description |
|--------|-------------|
| `timestamp` | When the event was recorded |
| `symbol` | Ticker |
| `event_type` | `POSITION_SNAPSHOT`, `CLOSE_OPTION`, `SELL_CALL`, `DRY_RUN_CLOSE`, `DRY_RUN_SELL_CALL` |
| `trade_details` | Human-readable description of the position or trade |
| `pnl` | Dollar PnL (unrealized for snapshots/closes, estimated premium for new call sales) |
| `pnl_pct` | Profit % where applicable |
| `dry_run` | `True` if no order was placed |
| `order_id` | IBKR order ID (empty for snapshots and dry runs) |

Load for analysis:

```python
import pandas as pd
from helper_functions import load_pnl_log

pnl = load_pnl_log()
# e.g. unrealized PnL over time
snapshots = pnl[pnl["event_type"] == "POSITION_SNAPSHOT"]
```

The dashboard appends a `POSITION_SNAPSHOT` row for each open position on every refresh. Trades append rows when the bot runs.

### Dry run

Dry run executes the **full decision logic** against your **live IBKR portfolio** but **never places orders**:

1. Connects to TWS/Gateway and downloads real positions
2. Evaluates every option for the 5% profit rule
3. Evaluates every stock for call coverage
4. Scans the option chain for covered-call candidates (same as live mode)
5. Logs what it **would** do to `pnl_log.csv` and `actions_log.csv` with `dry_run=True`

Use dry run to verify the bot sees your positions correctly and would take the actions you expect:

```bash
python bot.py --dry-run
```

Or click **Dry Run Bot** in the Streamlit sidebar.

## Project structure

```
auto_option_bot/
├── bot.py              # CLI bot runner
├── dashboard.py        # Streamlit dashboard
├── config.py           # Settings from .env
├── ibkr_api.py         # IB API wrapper
├── ibkr_logging.py     # Structured logging (IB message code classification)
├── helper_functions.py # Portfolio & trading logic
├── data/
│   ├── pnl_log.csv     # PnL history for analysis (created at runtime)
│   └── logs/           # Rotating log files (created at runtime)
└── requirements.txt
```

## Logging

The wrapper uses Python's `logging` module with IBKR-specific message classification per the [TWS API message codes](https://interactivebrokers.github.io/tws-api/message_codes.html):

| IB message type | Log level | Examples |
|-----------------|-----------|----------|
| Farm OK / status | DEBUG | 2104, 2106, 2158 |
| Warnings | WARNING | 2103, 2110, order rejects |
| Connectivity / connection | ERROR | 502, 326, 1100 |
| Orders & portfolio | INFO | order status, portfolio download |

Log files (rotating, 5 MB each):

- `data/logs/auto_option_bot.log` — bot + API activity
- `data/logs/ibkr_api.log` — detailed IBKR API messages

Configure in `.env`:

```
LOG_LEVEL=INFO          # DEBUG for verbose callback tracing
IBAPI_LOG_LEVEL=WARNING # Set to DEBUG to see ibapi library internals
```

## Important notes

- **Paper trade first** — test with port 7497 before going live
- Market data subscriptions may be required for option chains and live prices
- The bot uses snapshot market data; ensure your IBKR data permissions cover options
- This is not financial advice; use at your own risk
