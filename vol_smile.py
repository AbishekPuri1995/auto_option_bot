"""Volatility smile — fetch implied vol across strikes for one expiry."""

import time

import pandas as pd

import config
from ibkr_logging import get_logger
from ibkr_api import (
    IBApi,
    dte_from_expiry,
    fetch_stock_price,
    format_iv_pct,
    make_option_contract,
    parse_ticker,
    quote_from_market_data,
    request_market_snapshot,
)
from helper_functions import load_option_chain

logger = get_logger("bot")


def iter_fetch_vol_smile(
    app: IBApi,
    symbol: str,
    expiry: str,
    stock_price: float | None = None,
    strike_span: float = 0.40,
    max_strikes: int | None = None,
    rights: tuple[str, ...] = ("C", "P"),
    iv_timeout: float | None = None,
):
    """
    Stream vol-smile fetch events for live UI updates.

    Events: meta, progress, point, done, error
    """
    max_strikes = max_strikes or config.VOL_SMILE_MAX_STRIKES
    iv_timeout = iv_timeout if iv_timeout is not None else config.VOL_SMILE_IV_TIMEOUT
    started_at = time.time()
    parsed = parse_ticker(symbol)
    symbol = parsed.symbol
    logger.info("Vol smile started: %s expiry=%s", symbol, expiry)

    loaded = load_option_chain(app, symbol)
    if not loaded:
        yield {"type": "error", "message": f"Could not load option chain for {symbol}"}
        return

    underlying, chain = loaded
    if not stock_price or stock_price <= 0:
        stock_price = fetch_stock_price(app, underlying)
    if stock_price <= 0:
        yield {"type": "error", "message": f"Could not get stock price for {symbol}"}
        return

    lo = stock_price * (1 - strike_span)
    hi = stock_price * (1 + strike_span)
    strikes = sorted(s for s in chain["strikes"] if lo <= s <= hi)
    if not strikes:
        strikes = sorted(chain["strikes"])
    if len(strikes) > max_strikes:
        step = max(1, len(strikes) // max_strikes)
        strikes = strikes[::step]

    trading_class = chain.get("tradingClass", "")
    opt_exchange = chain.get("exchange") or underlying["exchange"]
    opt_currency = underlying["currency"]
    opt_primary = underlying.get("primaryExchange", "")
    multiplier = str(chain.get("multiplier") or "100")
    total = len(strikes) * len(rights)

    yield {
        "type": "meta",
        "symbol": symbol,
        "expiry": expiry,
        "spot": stock_price,
        "total": total,
        "strikes": len(strikes),
    }

    rows = []
    checked = 0
    for right in rights:
        if getattr(app, "_shutdown", False):
            break
        side = "Call" if right == "C" else "Put"
        for strike in strikes:
            if getattr(app, "_shutdown", False):
                break
            checked += 1
            logger.info(
                "Vol smile %s: %s strike=%s (%d/%d)",
                symbol, side, strike, checked, total,
            )
            yield {
                "type": "progress",
                "checked": checked,
                "total": total,
                "side": side,
                "strike": strike,
            }

            contract = make_option_contract(
                symbol,
                expiry,
                strike,
                right,
                exchange=opt_exchange,
                currency=opt_currency,
                multiplier=multiplier,
                trading_class=trading_class,
                primary_exchange=opt_primary,
            )
            req_id = app.next_req_id()
            md = request_market_snapshot(
                app, contract, req_id, wait_timeout=iv_timeout, wait_for_iv=True,
            )
            iv = md.get("implied_vol") or 0
            if iv <= 0:
                logger.debug("No IV: %s %s strike=%s exp=%s", symbol, side, strike, expiry)
                continue

            quote = quote_from_market_data(md)
            iv_pct = format_iv_pct(iv)
            if right == "C":
                otm_pct = (strike - stock_price) / stock_price * 100
            else:
                otm_pct = (stock_price - strike) / stock_price * 100

            row = {
                "expiry": expiry,
                "dte": dte_from_expiry(expiry),
                "right": side,
                "strike": strike,
                "iv_pct": round(iv_pct, 2),
                "moneyness": round(strike / stock_price, 4),
                "otm_pct": round(otm_pct, 2),
                "mark": round(quote.mark, 3),
                "stock_price": round(stock_price, 2),
            }
            rows.append(row)
            yield {"type": "point", "row": row}

    if rows:
        result = pd.DataFrame(rows).sort_values(["right", "strike"])
        call_n = int((result["right"] == "Call").sum())
        put_n = int((result["right"] == "Put").sum())
        elapsed = time.time() - started_at
        logger.info(
            "Vol smile done: %s exp=%s — %d call + %d put strikes with IV (%.1fs)",
            symbol, expiry, call_n, put_n, elapsed,
        )
    else:
        result = pd.DataFrame()
        elapsed = time.time() - started_at
        logger.warning(
            "Vol smile done: %s exp=%s — no IV data returned (%.1fs)",
            symbol, expiry, elapsed,
        )

    yield {"type": "done", "df": result}
