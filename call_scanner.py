"""Call option scanner — premium band search with streaming results."""

import pandas as pd

import config
from ibkr_logging import get_logger
from ibkr_api import (
    IBApi,
    dte_from_expiry,
    fetch_stock_price,
    get_stock_underlying,
    make_option_contract,
    parse_ticker,
    quote_from_market_data,
    request_market_snapshot,
)
from helper_functions import load_option_chain

logger = get_logger("bot")


def _scan_row(
    symbol: str,
    expiry: str,
    strike: float,
    stock_price: float,
    quote,
    premium_pct: float,
) -> dict:
    otm_pct = (strike - stock_price) / stock_price * 100
    cushion_pct = premium_pct + otm_pct
    breakeven_price = stock_price * (1 + cushion_pct / 100)
    return {
        "symbol": symbol,
        "expiry": expiry,
        "dte": dte_from_expiry(expiry),
        "strike": strike,
        "bid": round(quote.bid, 3),
        "ask": round(quote.ask, 3),
        "last": round(quote.last, 3),
        "close": round(quote.close, 3),
        "mark": round(quote.mark, 3),
        "price_source": quote.mark_source,
        "premium_pct": round(premium_pct, 2),
        "otm_pct": round(otm_pct, 2),
        "cushion_pct": round(cushion_pct, 2),
        "breakeven_price": round(breakeven_price, 2),
        "stock_price": round(stock_price, 2),
    }


def iter_scan_calls_by_premium_pct(
    app: IBApi,
    symbol: str,
    min_premium_pct: float = 2.0,
    max_premium_pct: float = 5.0,
    min_dte: int | None = None,
    max_dte: int | None = None,
    stock_price: float | None = None,
):
    """
    Scan calls and yield streaming events for live UI updates.

    Events:
        meta     — spot, expirations, total contracts to check
        progress — checked count (every contract)
        match    — one matching row
        done     — final sorted DataFrame
        error    — fatal setup error message
    """
    min_dte = min_dte if min_dte is not None else config.MIN_DTE
    max_dte = max_dte if max_dte is not None else config.MAX_DTE
    parsed = parse_ticker(symbol)
    symbol = parsed.symbol

    loaded = load_option_chain(app, symbol)
    if not loaded:
        underlying = get_stock_underlying(app, symbol)
        if underlying:
            if not stock_price or stock_price <= 0:
                stock_price = fetch_stock_price(app, underlying)
            yield {
                "type": "done",
                "df": pd.DataFrame(),
                "spot": stock_price or 0.0,
                "expirations": [],
                "symbol": symbol,
            }
            return
        yield {"type": "error", "message": f"Could not resolve underlying for {symbol}"}
        return

    underlying, chain = loaded
    if not stock_price or stock_price <= 0:
        stock_price = fetch_stock_price(app, underlying)
    if stock_price <= 0:
        yield {"type": "error", "message": f"Could not get stock price for {symbol}"}
        return

    valid_expirations = [
        exp for exp in chain["expirations"]
        if min_dte <= dte_from_expiry(exp) <= max_dte
    ]
    if not valid_expirations:
        yield {
            "type": "done",
            "df": pd.DataFrame(),
            "spot": stock_price,
            "expirations": [],
            "symbol": symbol,
        }
        return

    trading_class = chain.get("tradingClass", "")
    opt_exchange = chain.get("exchange") or underlying["exchange"]
    opt_currency = underlying["currency"]
    opt_primary = underlying.get("primaryExchange", "")
    multiplier = str(chain.get("multiplier") or "100")

    strikes = [s for s in chain["strikes"] if s >= stock_price * 0.95]
    if not strikes:
        strikes = chain["strikes"]

    step = max(1, len(strikes) // 40)
    sampled_strikes = strikes[::step]
    expiries = valid_expirations[:8]
    total = len(expiries) * len(sampled_strikes)

    yield {
        "type": "meta",
        "symbol": symbol,
        "spot": stock_price,
        "expirations": valid_expirations,
        "total": total,
    }

    rows = []
    checked = 0
    for expiry in expiries:
        if getattr(app, "_shutdown", False):
            break
        for strike in sampled_strikes:
            if getattr(app, "_shutdown", False):
                break
            checked += 1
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
            md = request_market_snapshot(app, contract, req_id, wait_timeout=5)
            quote = quote_from_market_data(md)

            yield {"type": "progress", "checked": checked, "total": total}

            if quote.mark <= 0:
                continue

            premium_pct = (quote.mark / stock_price) * 100
            if not (min_premium_pct <= premium_pct <= max_premium_pct):
                continue

            row = _scan_row(symbol, expiry, strike, stock_price, quote, premium_pct)
            rows.append(row)
            yield {"type": "match", "row": row, "checked": checked, "total": total}

    if rows:
        result = pd.DataFrame(rows).sort_values(["dte", "premium_pct"], ascending=[True, True])
        logger.info(
            "Found %d calls for %s with premium %.1f%%-%.1f%% (price=%.2f)",
            len(result), symbol, min_premium_pct, max_premium_pct, stock_price,
        )
    else:
        result = pd.DataFrame()

    yield {
        "type": "done",
        "df": result,
        "spot": stock_price,
        "expirations": valid_expirations,
        "symbol": symbol,
    }
