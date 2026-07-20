"""Shared portfolio, pricing, logging, and bot utilities."""

import os
from datetime import datetime

import pandas as pd

import config
from ibkr_logging import get_logger
from ibkr_api import (
    IBApi,
    cancel_portfolio,
    connect_ib,
    disconnect_ib,
    dte_from_expiry,
    ensure_ib_app_state,
    fetch_stock_price,
    get_stock_underlying,
    interruptible_sleep,
    make_option_contract,
    parse_ticker,
    place_limit_order,
    quote_from_market_data,
    register_ib_app,
    request_market_snapshot,
    request_option_chain,
    request_portfolio,
    request_portfolio_mktdata,
    resolve_account,
    wait_ib_event,
)

logger = get_logger("bot")


# --- Portfolio ---


def update_portfolio(app: IBApi, account: str = ""):
    """Refresh portfolio from IBKR and wait for market data on positions."""
    ensure_ib_app_state(app)
    app = ensure_connection(app)
    account = resolve_account(app, account)
    request_portfolio(app, account)

    app.greeks_received.clear()
    app.stocks_received.clear()
    request_portfolio_mktdata(app)

    if app.pending_greeks:
        wait_ib_event(app.greeks_received, 15, app)
    if app.pending_stocks:
        wait_ib_event(app.stocks_received, 15, app)

    interruptible_sleep(1, app)


def portfolio_to_dataframe(app: IBApi) -> pd.DataFrame:
    if not app.portfolio:
        return pd.DataFrame()
    return pd.DataFrame.from_dict(app.portfolio, orient="index")


def get_positions_by_type(app: IBApi) -> tuple[list[dict], list[dict]]:
    options = [p for p in app.portfolio.values() if p["secType"] == "OPT" and p["position"] != 0]
    stocks = [p for p in app.portfolio.values() if p["secType"] == "STK" and p["position"] > 0]
    return options, stocks


def is_option(pos: dict) -> bool:
    return pos.get("secType") == "OPT"


def is_stock(pos: dict) -> bool:
    return pos.get("secType") == "STK"


# --- CSV / logging ---


def append_to_csv(df: pd.DataFrame, filepath: str, columns: list[str], index: bool = True):
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    write_header = not os.path.isfile(filepath)
    df[columns].to_csv(filepath, mode="a", header=write_header, index=index)


def log_pnl(
    event_type: str,
    symbol: str,
    trade_details: str,
    pnl: float,
    pnl_pct: float | None = None,
    dry_run: bool = False,
    order_id: int | None = None,
):
    """Append a PnL row to pnl_log.csv for later analysis."""
    os.makedirs(config.DATA_DIR, exist_ok=True)
    row = pd.DataFrame([{
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "symbol": symbol,
        "event_type": event_type,
        "trade_details": trade_details,
        "pnl": round(pnl, 2),
        "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None,
        "dry_run": dry_run,
        "order_id": order_id,
    }])
    write_header = not os.path.isfile(config.PNL_LOG)
    row.to_csv(config.PNL_LOG, mode="a", header=write_header, index=False)


def load_pnl_log() -> pd.DataFrame:
    """Load the PnL log CSV for analysis."""
    if not os.path.isfile(config.PNL_LOG):
        return pd.DataFrame(columns=config.PNL_COLUMNS)
    df = pd.read_csv(config.PNL_LOG)
    if "timestamp" in df.columns:
        df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df


def log_action(action: str, symbol: str, details: str, order_id: int | None = None):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    row = pd.DataFrame(
        [{
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "action": action,
            "symbol": symbol,
            "details": details,
            "order_id": order_id,
        }]
    )
    write_header = not os.path.isfile(config.ACTIONS_LOG)
    row.to_csv(config.ACTIONS_LOG, mode="a", header=write_header, index=False)


# --- Position snapshots ---


def read_last_snapshot_time() -> datetime | None:
    """Return when position snapshots were last written, or None."""
    if not os.path.isfile(config.LAST_SNAPSHOT_FILE):
        return None
    try:
        text = open(config.LAST_SNAPSHOT_FILE, encoding="utf-8").read().strip()
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except (OSError, ValueError):
        return None


def write_last_snapshot_time(when: datetime | None = None) -> None:
    when = when or datetime.now()
    os.makedirs(config.DATA_DIR, exist_ok=True)
    with open(config.LAST_SNAPSHOT_FILE, "w", encoding="utf-8") as handle:
        handle.write(when.strftime("%Y-%m-%d %H:%M:%S"))


def should_run_position_snapshot(interval_minutes: int | None = None) -> bool:
    """True if enough time has passed since the last stored snapshot."""
    interval = interval_minutes or config.POSITION_SNAPSHOT_INTERVAL_MINUTES
    last = read_last_snapshot_time()
    if last is None:
        return True
    elapsed = (datetime.now() - last).total_seconds()
    return elapsed >= interval * 60


def seconds_until_next_snapshot(interval_minutes: int | None = None) -> float:
    interval = interval_minutes or config.POSITION_SNAPSHOT_INTERVAL_MINUTES
    last = read_last_snapshot_time()
    if last is None:
        return 0.0
    remaining = interval * 60 - (datetime.now() - last).total_seconds()
    return max(0.0, remaining)


def _round_optional(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def build_position_snapshot_rows(app: IBApi) -> list[dict]:
    """Build one snapshot row per open position (includes option greeks when available)."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows: list[dict] = []

    for con_id, pos in app.portfolio.items():
        if pos.get("position", 0) == 0:
            continue

        row = {
            "timestamp": ts,
            "symbol": pos["symbol"],
            "secType": pos["secType"],
            "conId": con_id,
            "position": pos["position"],
            "marketPrice": round(float(pos.get("marketPrice") or 0), 4),
            "marketValue": round(float(pos.get("marketValue") or 0), 2),
            "avgCost": round(float(pos.get("avgCost") or 0), 2),
            "unrealizedPNL": round(float(pos.get("unrealizedPNL") or 0), 2),
            "realizedPNL": round(float(pos.get("realizedPNL") or 0), 2),
            "pnl_pct": None,
            "currency": pos.get("currency", ""),
            "exchange": pos.get("exchange", ""),
            "expiry": pos.get("expiry", "") or "",
            "strike": pos.get("strike", "") or "",
            "right": pos.get("right", "") or "",
            "multiplier": pos.get("multiplier", 1.0),
            "delta": None,
            "theta": None,
            "gamma": None,
            "vega": None,
            "impliedVol": None,
            "underlyingPrice": None,
        }

        if is_option(pos):
            row["pnl_pct"] = round(option_profit_pct(pos), 2)
            row["delta"] = _round_optional(pos.get("delta"))
            row["theta"] = _round_optional(pos.get("theta"))
            row["gamma"] = _round_optional(pos.get("gamma"))
            row["vega"] = _round_optional(pos.get("vega"))
            row["impliedVol"] = _round_optional(pos.get("impliedVol"))
            row["underlyingPrice"] = _round_optional(pos.get("underlyingPrice"))

        rows.append(row)

    return rows


def save_position_snapshots(app: IBApi) -> int:
    """
    Persist current prices, PnL, and option greeks to CSV and pnl_log.

    Returns the number of positions saved.
    """
    rows = build_position_snapshot_rows(app)
    if not rows:
        logger.info("No open positions to snapshot")
        return 0

    snapshot_df = pd.DataFrame(rows)
    append_to_csv(snapshot_df, config.POSITION_SNAPSHOTS_CSV, config.POSITION_SNAPSHOT_COLUMNS, index=False)

    portfolio_df = snapshot_df.copy()
    portfolio_df["p_key"] = (
        portfolio_df["symbol"].astype(str) + "_"
        + portfolio_df["secType"].astype(str) + "_"
        + portfolio_df["expiry"].fillna("").astype(str) + "_"
        + portfolio_df["strike"].fillna("").astype(str) + "_"
        + portfolio_df["right"].fillna("").astype(str)
    )
    portfolio_df["Timestamp"] = portfolio_df["timestamp"]
    portfolio_cols = [
        "p_key", "position", "marketPrice", "marketValue", "avgCost",
        "unrealizedPNL", "realizedPNL", "delta", "theta", "gamma", "vega",
        "impliedVol", "pnl_pct", "Timestamp",
    ]
    append_to_csv(portfolio_df, config.PORTFOLIO_CSV, portfolio_cols, index=True)

    greeks_df = (
        snapshot_df.groupby("symbol", dropna=False)
        .agg({
            "unrealizedPNL": "sum",
            "delta": "sum",
            "theta": "sum",
            "gamma": "sum",
            "vega": "sum",
        })
        .reset_index()
    )
    greeks_df.columns = ["symbol", "Total Unrealized P&L", "Total Delta", "Total Theta", "Total Gamma", "Total Vega"]
    greeks_df["Timestamp"] = rows[0]["timestamp"]
    append_to_csv(greeks_df, config.GREEKS_CSV, list(greeks_df.columns), index=False)

    log_portfolio_pnl_snapshot(app)
    write_last_snapshot_time()

    logger.info("Saved position snapshot for %d positions", len(rows))
    return len(rows)


def maybe_save_position_snapshots(
    app: IBApi,
    account: str = "",
    interval_minutes: int | None = None,
    force: bool = False,
    refresh: bool = True,
) -> bool:
    """
    Refresh portfolio and store snapshots if the interval has elapsed.

    Set refresh=False if the caller just ran update_portfolio (e.g. dashboard).
    Returns True if a snapshot was written.
    """
    interval = interval_minutes or config.POSITION_SNAPSHOT_INTERVAL_MINUTES
    if not force and not should_run_position_snapshot(interval):
        return False

    app = ensure_connection(app)
    if refresh:
        update_portfolio(app, account)
    save_position_snapshots(app)
    return True


def load_position_snapshots() -> pd.DataFrame:
    """Load the detailed position snapshot history."""
    if not os.path.isfile(config.POSITION_SNAPSHOTS_CSV):
        return pd.DataFrame(columns=config.POSITION_SNAPSHOT_COLUMNS)
    df = pd.read_csv(config.POSITION_SNAPSHOTS_CSV)
    if "timestamp" in df.columns:
        df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df


def log_portfolio_pnl_snapshot(app: IBApi):
    """Record unrealized PnL for every open position."""
    for pos in app.portfolio.values():
        if pos["position"] == 0:
            continue
        if is_option(pos):
            details = (
                f"{pos['secType']} {pos['position']}x {pos['expiry']} "
                f"{pos['strike']}{pos['right']} @ {pos.get('marketPrice', 0):.2f}"
            )
            pnl_pct = option_profit_pct(pos)
        else:
            details = f"{pos['secType']} {pos['position']}x @ {pos.get('marketPrice', 0):.2f}"
            pnl_pct = None

        log_pnl(
            event_type="POSITION_SNAPSHOT",
            symbol=pos["symbol"],
            trade_details=details,
            pnl=pos.get("unrealizedPNL", 0),
            pnl_pct=pnl_pct,
            dry_run=False,
        )


# --- Option pricing / profit ---


def hk_option_commission(option_value: float) -> float:
    """Single-leg HK option commission: 0.2% of contract value + HKD 1 exchange fee."""
    value = max(float(option_value or 0), 0.0)
    return config.HK_OPTION_COMMISSION_RATE * value + config.HK_OPTION_EXCHANGE_FEE


def is_hk_option(pos: dict) -> bool:
    currency = str(pos.get("currency") or "").upper()
    exchange = str(pos.get("exchange") or pos.get("primaryExchange") or "").upper()
    return currency == "HKD" or exchange in ("SEHK", "HKEX")


def option_profit_pct(pos: dict) -> float:
    """
    Calculate profit % for an option position.
    Long: (current value - cost - commissions) / (cost + open commission)
    Short: (credit - current liability - commissions) / (credit - open commission)

    HK options deduct round-trip commission on each leg:
    HKD 0.2% of option value + HKD 1.00 per contract.
    """
    mult = pos.get("multiplier", 100)
    market_price = pos.get("marketPrice", 0)
    avg_cost = abs(pos.get("avgCost", 0))
    if avg_cost == 0 or market_price == 0:
        return 0.0

    current_per_contract = market_price * mult

    if not is_hk_option(pos):
        if pos["position"] > 0:
            return (current_per_contract - avg_cost) / avg_cost * 100
        return (avg_cost - current_per_contract) / avg_cost * 100

    open_comm = hk_option_commission(avg_cost)
    close_comm = hk_option_commission(current_per_contract)
    total_comm = open_comm + close_comm

    if pos["position"] > 0:
        net_profit = current_per_contract - avg_cost - total_comm
        net_basis = avg_cost + open_comm
    else:
        net_profit = avg_cost - current_per_contract - total_comm
        net_basis = avg_cost - open_comm

    if net_basis <= 0:
        return 0.0
    return net_profit / net_basis * 100


def get_call_coverage(symbol: str, app: IBApi) -> float:
    """Return percentage of stock shares covered by short calls."""
    stock_shares = sum(
        p["position"] for p in app.portfolio.values()
        if p["symbol"] == symbol and is_stock(p) and p["position"] > 0
    )
    if stock_shares <= 0:
        return 100.0

    short_call_contracts = sum(
        abs(p["position"]) for p in app.portfolio.values()
        if p["symbol"] == symbol and is_option(p) and p["right"] == "C" and p["position"] < 0
    )
    covered_shares = short_call_contracts * 100
    return (covered_shares / stock_shares) * 100


# --- Option chain ---


def load_option_chain(app: IBApi, symbol: str, use_cache: bool = True) -> tuple[dict, dict] | None:
    """Resolve underlying and fetch option chain. Returns (underlying, chain) or None."""
    parsed = parse_ticker(symbol)
    underlying = get_stock_underlying(app, symbol)
    if not underlying:
        logger.warning("Could not resolve underlying for %s", symbol)
        return None

    chain_key = underlying["symbol"]
    cached = app.option_chains.get(chain_key)
    if use_cache and cached and cached.get("strikes"):
        logger.debug(
            "Using cached option chain for %s (%d strikes, %d expiries)",
            chain_key, len(cached["strikes"]), len(cached.get("expirations", [])),
        )
        return underlying, cached

    if chain_key in app.pending_chains:
        logger.info("Waiting for in-flight option chain request: %s", chain_key)
        if wait_ib_event(app.option_chain_ready, 20, app):
            cached = app.option_chains.get(chain_key)
            if cached and cached.get("strikes"):
                return underlying, cached
        logger.warning("Timed out waiting for in-flight option chain: %s", chain_key)
        return None

    try:
        request_option_chain(app, symbol, underlying)
    except ValueError as e:
        logger.warning("%s", e)
        return None

    if not wait_ib_event(app.option_chain_ready, 20, app):
        logger.warning("Timed out fetching option chain for %s", chain_key)
        return None

    chain = app.option_chains.get(chain_key)
    if not chain or not chain.get("strikes"):
        logger.warning(
            "No option chain data for %s — the symbol may not have listed options on IBKR",
            chain_key,
        )
        return None

    return underlying, chain


# --- Bot trading ---


def close_option_at_limit(app: IBApi, pos: dict, con_id: int) -> int | None:
    """Close an option position with a limit order at current market price."""
    contract = app.contracts[con_id]
    qty = abs(pos["position"])
    limit_price = pos["marketPrice"]
    if limit_price <= 0:
        logger.warning("Skipping close for %s — no valid market price", pos['symbol'])
        return None

    action = "SELL" if pos["position"] > 0 else "BUY"
    order_id = place_limit_order(app, contract, action, qty, limit_price)
    details = (
        f"Close {action} {qty} {pos['symbol']} {pos['expiry']} "
        f"{pos['strike']}{pos['right']} @ {limit_price:.2f} (profit {option_profit_pct(pos):.1f}%)"
    )
    logger.info(details)
    log_action("CLOSE_OPTION", pos["symbol"], details, order_id)
    log_pnl(
        event_type="CLOSE_OPTION",
        symbol=pos["symbol"],
        trade_details=details,
        pnl=pos.get("unrealizedPNL", 0),
        pnl_pct=option_profit_pct(pos),
        dry_run=False,
        order_id=order_id,
    )
    return order_id


def find_call_to_sell(app: IBApi, symbol: str, stock_price: float) -> dict | None:
    """
    Find a call option to sell:
    - 30-90 DTE
    - Premium ~2% of stock price (bid closest to target)
    """
    loaded = load_option_chain(app, symbol)
    if not loaded:
        return None

    underlying, chain = loaded
    target_premium = stock_price * (config.TARGET_PREMIUM_PCT / 100)
    valid_expirations = [
        exp for exp in chain["expirations"]
        if config.MIN_DTE <= dte_from_expiry(exp) <= config.MAX_DTE
    ]
    if not valid_expirations:
        logger.info("No expirations in %s-%s DTE range for %s", config.MIN_DTE, config.MAX_DTE, symbol)
        return None

    otm_strikes = [s for s in chain["strikes"] if s >= stock_price]
    if not otm_strikes:
        otm_strikes = chain["strikes"]

    best = None
    best_score = float("inf")
    trading_class = chain.get("tradingClass", "")
    opt_exchange = chain.get("exchange") or underlying["exchange"]
    opt_currency = underlying["currency"]
    opt_primary = underlying.get("primaryExchange", "")
    multiplier = str(chain.get("multiplier") or "100")

    step = max(1, len(otm_strikes) // 15)
    sampled_strikes = otm_strikes[::step]

    for expiry in valid_expirations[:4]:
        for strike in sampled_strikes:
            contract = make_option_contract(
                symbol,
                expiry,
                strike,
                "C",
                exchange=opt_exchange,
                currency=opt_currency,
                multiplier=multiplier,
                trading_class=trading_class,
                primary_exchange=opt_primary,
            )
            req_id = app.next_req_id()
            md = request_market_snapshot(app, contract, req_id)
            quote = quote_from_market_data(md)
            bid = quote.bid or quote.mark

            if bid <= 0:
                continue

            premium_diff = abs(bid - target_premium)
            if premium_diff < best_score:
                best_score = premium_diff
                best = {
                    "symbol": symbol,
                    "expiry": expiry,
                    "strike": strike,
                    "bid": bid,
                    "dte": dte_from_expiry(expiry),
                    "contract": contract,
                    "trading_class": trading_class,
                    "multiplier": float(multiplier),
                }

    return best


def sell_covered_call(app: IBApi, symbol: str, stock_shares: float, stock_price: float) -> int | None:
    """Sell a covered call for under-covered stock."""
    call = find_call_to_sell(app, symbol, stock_price)
    if not call:
        logger.info("No suitable call found for %s", symbol)
        return None

    current_coverage = get_call_coverage(symbol, app)
    needed_coverage = config.MIN_COVERAGE_PCT - current_coverage
    share_multiplier = call.get("multiplier", 100)
    contracts_needed = max(1, int((needed_coverage / 100 * stock_shares) / share_multiplier))

    max_contracts = int(stock_shares // share_multiplier)
    contracts_to_sell = min(contracts_needed, max_contracts)
    if contracts_to_sell <= 0:
        logger.warning("Not enough shares in %s to sell a covered call", symbol)
        return None

    order_id = place_limit_order(app, call["contract"], "SELL", contracts_to_sell, call["bid"])
    details = (
        f"Sell {contracts_to_sell} {symbol} {call['expiry']} {call['strike']}C "
        f"@ {call['bid']:.2f} (DTE {call['dte']}, premium {call['bid']/stock_price*100:.1f}% of stock)"
    )
    logger.info(details)
    log_action("SELL_CALL", symbol, details, order_id)
    estimated_premium = call["bid"] * 100 * contracts_to_sell
    log_pnl(
        event_type="SELL_CALL",
        symbol=symbol,
        trade_details=details,
        pnl=estimated_premium,
        pnl_pct=call["bid"] / stock_price * 100 if stock_price else None,
        dry_run=False,
        order_id=order_id,
    )
    return order_id


def run_bot(app: IBApi, account: str = "", dry_run: bool = False):
    """Main bot logic: take profits and sell covered calls."""
    logger.info("=" * 50)
    logger.info("Bot run at %s", datetime.now())
    logger.info("=" * 50)
    update_portfolio(app, account)

    options, stocks = get_positions_by_type(app)
    logger.info("Found %d option positions, %d stock positions", len(options), len(stocks))

    for pos in options:
        con_id = pos["conId"]
        profit = option_profit_pct(pos)
        if profit >= config.PROFIT_TAKE_PCT:
            logger.info("Option %s at %.1f%% profit — closing", pos['symbol'], profit)
            details = (
                f"Close {'SELL' if pos['position'] > 0 else 'BUY'} "
                f"{abs(pos['position'])} {pos['symbol']} {pos['expiry']} "
                f"{pos['strike']}{pos['right']} @ {pos.get('marketPrice', 0):.2f}"
            )
            if not dry_run:
                close_option_at_limit(app, pos, con_id)
            else:
                logger.info("[DRY RUN] %s", details)
                log_action("DRY_RUN_CLOSE", pos["symbol"], f"Would close at {profit:.1f}% profit")
                log_pnl(
                    event_type="DRY_RUN_CLOSE",
                    symbol=pos["symbol"],
                    trade_details=details,
                    pnl=pos.get("unrealizedPNL", 0),
                    pnl_pct=profit,
                    dry_run=True,
                )

    for pos in stocks:
        symbol = pos["symbol"]
        coverage = get_call_coverage(symbol, app)
        if coverage >= config.MIN_COVERAGE_PCT:
            logger.debug("%s: %.0f%% covered — OK", symbol, coverage)
            continue

        logger.info("%s: %.0f%% covered — looking for call to sell", symbol, coverage)
        stock_price = pos.get("marketPrice", 0)
        if stock_price <= 0:
            logger.warning("No market price for %s, skipping", symbol)
            continue

        if not dry_run:
            sell_covered_call(app, symbol, pos["position"], stock_price)
        else:
            call = find_call_to_sell(app, symbol, stock_price)
            if call:
                needed_coverage = config.MIN_COVERAGE_PCT - coverage
                contracts_needed = max(1, int((needed_coverage / 100 * pos["position"]) / 100))
                contracts_to_sell = min(contracts_needed, int(pos["position"] // 100))
                details = (
                    f"Would sell {contracts_to_sell} {symbol} {call['expiry']} "
                    f"{call['strike']}C @ {call['bid']:.2f} (DTE {call['dte']})"
                )
                estimated_premium = call["bid"] * 100 * contracts_to_sell
                logger.info("[DRY RUN] %s", details)
                log_action("DRY_RUN_SELL_CALL", symbol, details)
                log_pnl(
                    event_type="DRY_RUN_SELL_CALL",
                    symbol=symbol,
                    trade_details=details,
                    pnl=estimated_premium,
                    pnl_pct=call["bid"] / stock_price * 100,
                    dry_run=True,
                )
            else:
                logger.info("[DRY RUN] No suitable call found for %s", symbol)
                log_pnl(
                    event_type="DRY_RUN_SELL_CALL",
                    symbol=symbol,
                    trade_details=f"No suitable call found (coverage {coverage:.0f}%)",
                    pnl=0,
                    dry_run=True,
                )

    cancel_portfolio(app, account)
    logger.info("Bot run complete.")


# --- IB connection ---


def get_or_create_app() -> IBApi | None:
    """Connect to IBKR. Returns None if connection fails."""
    try:
        return connect_ib(config.IB_HOST, config.IB_PORT, config.IB_CLIENT_ID)
    except (TimeoutError, ConnectionError, OSError) as e:
        logger.error("IBKR connection failed: %s", e)
        return None


def ensure_connection(app: IBApi | None) -> IBApi | None:
    """Return a connected app, or reconnect if the previous one dropped."""
    if app is not None:
        ensure_ib_app_state(app)
    if app is not None and app.isConnected() and app.next_order_id is not None:
        register_ib_app(app)
        return app
    if app is not None:
        disconnect_ib(app, config.IB_ACCOUNT)
    app = get_or_create_app()
    register_ib_app(app)
    return app
