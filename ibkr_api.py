from __future__ import annotations

import atexit
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.order import Order
from ibapi.ticktype import TickTypeEnum
from ibapi.wrapper import EWrapper

import config

from ibkr_logging import classify_ib_message, format_ib_message, get_logger, setup_logging

logger = get_logger("ibkr.api")
setup_logging()


# Market suffixes: 2800.HK, QQQ.US, etc.
_MARKET_SUFFIXES: dict[str, tuple[str, str, str]] = {
    "HK": ("SEHK", "HKD", "SEHK"),
    "US": ("SMART", "USD", ""),
    "L": ("LSE", "GBP", "LSE"),
    "T": ("TSEJ", "JPY", "TSEJ"),
    "SI": ("SGX", "SGD", "SGX"),
}

# Runtime cache: market:symbol -> underlying dict (includes conId)
_conid_cache: dict[str, dict] = {}

# Last active connection — disconnected on process exit (Ctrl+C / streamlit stop)
_active_ib_app = None


@dataclass(frozen=True)
class ParsedTicker:
    """Normalized ticker for IBKR contract lookup."""
    symbol: str
    exchange: str
    currency: str
    primary_exchange: str = ""
    raw: str = ""


def parse_ticker(raw: str) -> ParsedTicker:
    """
    Parse user ticker input into IBKR contract fields.

    Examples:
        QQQ      -> US stock
        2800     -> HK stock (numeric default)
        2800.HK  -> HK stock
        2800:SEHK -> HK stock
    """
    text = raw.strip().upper()
    if not text:
        raise ValueError("Ticker cannot be empty")

    for sep in (".", ":", "/", " "):
        if sep in text:
            base, suffix = text.split(sep, 1)
            base, suffix = base.strip(), suffix.strip()
            if suffix in _MARKET_SUFFIXES:
                exchange, currency, primary = _MARKET_SUFFIXES[suffix]
                return ParsedTicker(
                    symbol=base,
                    exchange=exchange,
                    currency=currency,
                    primary_exchange=primary,
                    raw=raw,
                )
            # Explicit exchange code e.g. 2800:SEHK
            if suffix in ("SEHK", "HKEX", "NASDAQ", "NYSE", "ARCA", "ISLAND", "SMART"):
                currency = "HKD" if suffix in ("SEHK", "HKEX") else "USD"
                primary = "SEHK" if suffix in ("SEHK", "HKEX") else ""
                return ParsedTicker(
                    symbol=base,
                    exchange=suffix if suffix != "HKEX" else "SEHK",
                    currency=currency,
                    primary_exchange=primary or suffix,
                    raw=raw,
                )

    if text.isdigit():
        exchange, currency, primary = _MARKET_SUFFIXES["HK"]
        return ParsedTicker(text, exchange, currency, primary, raw=raw)

    return ParsedTicker(text, "SMART", "USD", "", raw=raw)


def _store_tick_price(md: dict, tick_type: int, price: float) -> None:
    """Map IB tick types to market_data fields (live, delayed, frozen, ETF NAV)."""
    mapping = {
        TickTypeEnum.BID: "bid",
        TickTypeEnum.ASK: "ask",
        TickTypeEnum.LAST: "last",
        TickTypeEnum.CLOSE: "close",
        TickTypeEnum.DELAYED_BID: "delayed_bid",
        TickTypeEnum.DELAYED_ASK: "delayed_ask",
        TickTypeEnum.DELAYED_LAST: "delayed_last",
        TickTypeEnum.DELAYED_CLOSE: "delayed_close",
        TickTypeEnum.DELAYED_BID_OPTION: "delayed_bid",
        TickTypeEnum.DELAYED_ASK_OPTION: "delayed_ask",
        TickTypeEnum.DELAYED_LAST_OPTION: "delayed_last",
        TickTypeEnum.MARK_PRICE: "mark_price",
        TickTypeEnum.ETF_NAV_LAST: "nav_last",
        TickTypeEnum.ETF_FROZEN_NAV_LAST: "etf_frozen_nav_last",
        TickTypeEnum.ETF_NAV_CLOSE: "nav_close",
        TickTypeEnum.ETF_NAV_PRIOR_CLOSE: "nav_prior_close",
    }
    key = mapping.get(tick_type)
    if key and price and price > 0:
        md[key] = price


def best_price_from_md(md: dict) -> float:
    """Best available price from snapshot (live, delayed, close, or frozen NAV)."""
    return quote_from_market_data(md).mark


def _first_positive(*values) -> float:
    for value in values:
        if value and float(value) > 0:
            return float(value)
    return 0.0


@dataclass
class OptionQuote:
    bid: float
    ask: float
    last: float
    close: float
    mark: float
    mark_source: str


def quote_from_market_data(md: dict) -> OptionQuote:
    """
    Normalize IB snapshot ticks into display fields and a single mark price.

    With delayed/frozen data (MARKET_DATA_TYPE=3/4), IB often sends close or model
    prices but no live bid/ask — the scanner must show those instead of zeros.
    """
    bid = _first_positive(md.get("bid"), md.get("delayed_bid"), md.get("bid_opt"))
    ask = _first_positive(md.get("ask"), md.get("delayed_ask"), md.get("ask_opt"))
    last = _first_positive(md.get("last"), md.get("delayed_last"))
    close = _first_positive(md.get("close"), md.get("delayed_close"))

    mark = 0.0
    mark_source = ""
    for value, source in (
        (md.get("bid"), "bid"),
        (md.get("delayed_bid"), "delayed bid"),
        (md.get("bid_opt"), "computed bid"),
        (md.get("last"), "last"),
        (md.get("delayed_last"), "delayed last"),
        (md.get("close"), "close"),
        (md.get("delayed_close"), "delayed close"),
        (md.get("model_opt"), "model"),
        (md.get("mark_price"), "mark"),
        (md.get("ask"), "ask"),
        (md.get("delayed_ask"), "delayed ask"),
        (md.get("ask_opt"), "computed ask"),
    ):
        price = float(value or 0)
        if price > 0:
            mark = price
            mark_source = source
            break

    return OptionQuote(bid=bid, ask=ask, last=last, close=close, mark=mark, mark_source=mark_source)


def format_iv_pct(implied_vol: float) -> float:
    """Convert IB implied vol to a display percentage (handles decimal or percent form)."""
    if not implied_vol or implied_vol <= 0:
        return 0.0
    return implied_vol * 100 if implied_vol < 1 else implied_vol


def register_ib_app(app: IBApi | None) -> None:
    """Track the active IB connection for clean shutdown on exit."""
    global _active_ib_app
    _active_ib_app = app


def ensure_ib_app_state(app: IBApi) -> None:
    """Backfill attrs on IBApi instances created before a code reload."""
    if not hasattr(app, "_shutdown"):
        app._shutdown = False
    if not hasattr(app, "_reader_thread"):
        app._reader_thread = None


def interruptible_sleep(seconds: float, app: IBApi) -> None:
    """Sleep in short slices so Ctrl+C / shutdown is not blocked for long."""
    ensure_ib_app_state(app)
    deadline = time.time() + seconds
    while time.time() < deadline:
        if getattr(app, "_shutdown", False):
            raise KeyboardInterrupt("IB shutdown requested")
        time.sleep(min(0.15, max(0.0, deadline - time.time())))


def wait_ib_event(event: threading.Event, timeout: float, app: IBApi) -> bool:
    """Wait for an IB event, aborting promptly when shutdown is requested."""
    ensure_ib_app_state(app)
    deadline = time.time() + timeout
    while time.time() < deadline:
        remaining = deadline - time.time()
        if event.wait(timeout=min(0.3, remaining)):
            return True
        if getattr(app, "_shutdown", False):
            raise KeyboardInterrupt("IB shutdown requested")
    return event.is_set()


def make_contract_from_conid(con_id: int, exchange: str = "") -> Contract:
    c = Contract()
    c.conId = con_id
    if exchange:
        c.exchange = exchange
    return c


class IBApi(EWrapper, EClient):
    def __init__(self):
        EClient.__init__(self, self)
        self.portfolio = {}
        self.contracts = {}
        self.req_id_map = {}  # reqId -> conId or special key
        self.done = threading.Event()
        self.greeks_received = threading.Event()
        self.stocks_received = threading.Event()
        self.pending_greeks = set()
        self.pending_stocks = set()
        self.next_order_id: Optional[int] = None
        self.order_id_ready = threading.Event()
        self.option_chains = {}  # symbol -> {expirations, strikes}
        self.option_chain_ready = threading.Event()
        self.pending_chains = set()
        self.contract_details = {}  # reqId -> list of ContractDetails
        self.contract_details_ready = threading.Event()
        self.pending_contract_details = set()
        self.market_data = {}  # reqId -> {bid, ask, last, ...}
        self.pending_market_data = set()
        self.market_data_ready = threading.Event()
        self.order_status = {}  # orderId -> status dict
        self._next_req_id = 10000
        self.managed_accounts: list[str] = []
        self.managed_accounts_ready = threading.Event()
        self._portfolio_subscribed = False
        self._subscribed_account = ""
        self.connection_errors: list[str] = []
        self.connection_failed = threading.Event()
        self.connection_error_msg = ""
        self.client_id: Optional[int] = None
        self.matching_symbols: dict[int, list] = {}
        self.req_id_to_conid: dict[int, int] = {}
        self._shutdown = False
        self._reader_thread: threading.Thread | None = None

    def keyboardInterrupt(self):
        """Called by ibapi reader thread on SIGINT — release socket promptly."""
        self._shutdown = True
        logger.info("Keyboard interrupt — closing IBKR connection")
        disconnect_ib(self)

    def next_req_id(self) -> int:
        self._next_req_id += 1
        return self._next_req_id

    def con_id_for_req(self, req_id: int) -> int | None:
        return self.req_id_to_conid.get(req_id)

    def _req_context(self, req_id: int) -> str:
        if req_id in self.req_id_map:
            return str(self.req_id_map[req_id])
        if req_id in self.contracts:
            c = self.contracts[req_id]
            return f"{c.symbol}/{c.secType}"
        return ""

    def error(self, reqId, errorCode, errorString, advancedOrderRejectJson=""):
        level, category = classify_ib_message(errorCode)
        if errorCode == 321 and "Snapshot market data" in errorString:
            level = logging.DEBUG
        msg = format_ib_message(reqId, errorCode, errorString, advancedOrderRejectJson)
        ctx = self._req_context(reqId)
        if ctx:
            msg = f"{msg} | context={ctx}"
        logger.log(level, msg)

        self.connection_errors.append(msg)
        if errorCode in (502, 503, 504):
            self.connection_error_msg = errorString
            self.connection_failed.set()
        elif errorCode == 326:
            self.connection_error_msg = (
                f"Client ID {self.client_id} is already in use. "
                "Close other API connections or change IB_CLIENT_ID in .env."
            )
            self.connection_failed.set()
        elif errorCode == 1100:
            logger.critical("Lost connectivity between IB and TWS — market data and orders may be affected")
            self._portfolio_subscribed = False
        elif errorCode in (1101, 1102):
            logger.info("IB connectivity restored (code %s)", errorCode)

        if errorCode == 200:
            if reqId in self.pending_market_data:
                self.pending_market_data.discard(reqId)
                if not self.pending_market_data:
                    self.market_data_ready.set()
            if reqId in self.contracts:
                logger.debug("Market data rejected for conId=%s — skipping", reqId)
                con_id = self.con_id_for_req(reqId) or reqId
                if con_id in self.pending_greeks:
                    self.pending_greeks.discard(con_id)
                    if not self.pending_greeks:
                        self.greeks_received.set()
                if con_id in self.pending_stocks:
                    self.pending_stocks.discard(con_id)
                    if not self.pending_stocks:
                        self.stocks_received.set()
        elif errorCode in (200, 321) and reqId in self.req_id_to_conid:
            con_id = self.req_id_to_conid[reqId]
            logger.debug("Market data error for reqId=%s conId=%s — skipping", reqId, con_id)
            self.pending_greeks.discard(con_id)
            self.pending_stocks.discard(con_id)
            if not self.pending_greeks:
                self.greeks_received.set()
            if not self.pending_stocks:
                self.stocks_received.set()

    def winError(self, text: str, lastError: int):
        logger.error("Windows socket error %s: %s", lastError, text)
        self.connection_error_msg = text
        self.connection_failed.set()

    def connectAck(self):
        logger.info("Socket connected to TWS/IB Gateway (clientId=%s)", self.client_id)

    def connectionClosed(self):
        logger.warning("Connection to TWS/IB Gateway closed")
        self._portfolio_subscribed = False
        self.order_id_ready.clear()

    def nextValidId(self, orderId: int):
        self.next_order_id = orderId
        self.order_id_ready.set()
        logger.info("Session ready — nextValidId=%s", orderId)

    def managedAccounts(self, accountsList: str):
        self.managed_accounts = [a for a in accountsList.split(",") if a]
        self.managed_accounts_ready.set()
        logger.info("Managed accounts: %s", ", ".join(self.managed_accounts))

    def updatePortfolio(
        self,
        contract,
        position,
        marketPrice,
        marketValue,
        averageCost,
        unrealizedPNL,
        realizedPNL,
        accountName,
    ):
        key = contract.conId
        try:
            multiplier = float(contract.multiplier) if contract.multiplier else 1.0
        except ValueError:
            multiplier = 1.0

        self.portfolio[key] = {
            "conId": key,
            "symbol": contract.symbol,
            "secType": contract.secType,
            "strike": contract.strike,
            "right": contract.right,
            "expiry": contract.lastTradeDateOrContractMonth,
            "position": position,
            "marketPrice": marketPrice,
            "marketValue": marketValue,
            "avgCost": averageCost,
            "unrealizedPNL": unrealizedPNL,
            "realizedPNL": realizedPNL,
            "delta": position,
            "theta": 0,
            "gamma": 0,
            "vega": 0,
            "impliedVol": None,
            "underlyingPrice": None,
            "multiplier": multiplier,
            "multiplier_raw": contract.multiplier,
            "currency": contract.currency,
            "exchange": contract.exchange,
            "primaryExchange": getattr(contract, "primaryExchange", ""),
            "localSymbol": contract.localSymbol,
        }
        self.contracts[key] = contract
        logger.debug(
            "Portfolio update: %s %s pos=%s price=%.4f pnl=%.2f",
            contract.symbol, contract.secType, position, marketPrice, unrealizedPNL,
        )

    def updateAccountValue(self, key, val, currency, accountName):
        logger.debug("Account value: %s=%s %s (%s)", key, val, currency, accountName)

    def updateAccountTime(self, timeStamp):
        logger.debug("Account time: %s", timeStamp)

    def accountDownloadEnd(self, accountName):
        self.done.set()
        logger.info(
            "Portfolio download complete for account %s (%d positions)",
            accountName, len(self.portfolio),
        )

    def positionEnd(self):
        self.done.set()
        logger.debug("Position download complete")

    def tickPrice(self, reqId, tickType, price, attrib):
        if reqId not in self.market_data:
            self.market_data[reqId] = {}
        md = self.market_data[reqId]
        _store_tick_price(md, tickType, price)

        last_like = {TickTypeEnum.LAST, TickTypeEnum.DELAYED_LAST, TickTypeEnum.CLOSE,
                     TickTypeEnum.DELAYED_CLOSE, TickTypeEnum.ETF_FROZEN_NAV_LAST}

        con_id = self.con_id_for_req(reqId) or (reqId if reqId in self.portfolio else None)
        if con_id is not None and con_id in self.portfolio and tickType in last_like:
            pos = self.portfolio[con_id]
            mult = pos.get("multiplier", 1.0)
            pos["marketPrice"] = price
            if pos["secType"] == "OPT":
                pos["marketValue"] = price * pos["position"] * mult
                pos["unrealizedPNL"] = (price * mult - pos["avgCost"]) * pos["position"]
            elif pos["secType"] == "STK":
                pos["marketValue"] = price * pos["position"]
                pos["unrealizedPNL"] = (price - pos["avgCost"]) * pos["position"]
            if con_id in self.pending_stocks:
                self.pending_stocks.discard(con_id)
                if not self.pending_stocks:
                    self.stocks_received.set()

    def tickGeneric(self, reqId, tickType, value):
        if tickType == TickTypeEnum.OPTION_IMPLIED_VOL and value and value > 0:
            md = self.market_data.setdefault(reqId, {})
            md["implied_vol"] = value

    def tickOptionComputation(
        self,
        reqId,
        tickType,
        tickAttrib,
        impliedVol,
        delta,
        optPrice,
        pvDividend,
        gamma,
        vega,
        theta,
        undPrice,
    ):
        if reqId in self.market_data or reqId in self.pending_market_data:
            md = self.market_data.setdefault(reqId, {})
            if optPrice and optPrice > 0:
                if tickType in (TickTypeEnum.BID_OPTION_COMPUTATION, TickTypeEnum.DELAYED_BID_OPTION):
                    md["bid_opt"] = optPrice
                elif tickType in (TickTypeEnum.ASK_OPTION_COMPUTATION, TickTypeEnum.DELAYED_ASK_OPTION):
                    md["ask_opt"] = optPrice
                elif tickType in (TickTypeEnum.MODEL_OPTION, TickTypeEnum.DELAYED_MODEL_OPTION):
                    md["model_opt"] = optPrice
            if impliedVol is not None and impliedVol > 0:
                preferred_iv_ticks = (
                    TickTypeEnum.MODEL_OPTION,
                    TickTypeEnum.DELAYED_MODEL_OPTION,
                    TickTypeEnum.LAST_OPTION_COMPUTATION,
                    TickTypeEnum.BID_OPTION_COMPUTATION,
                    TickTypeEnum.ASK_OPTION_COMPUTATION,
                    TickTypeEnum.DELAYED_BID_OPTION,
                    TickTypeEnum.DELAYED_ASK_OPTION,
                    TickTypeEnum.CUST_OPTION_COMPUTATION,
                )
                if tickType in preferred_iv_ticks:
                    md["implied_vol"] = impliedVol
                elif "implied_vol" not in md:
                    md["implied_vol"] = impliedVol

        con_id = self.con_id_for_req(reqId) or (reqId if reqId in self.portfolio else None)
        if con_id is None or con_id not in self.portfolio:
            return
        pos = self.portfolio[con_id]
        if undPrice is not None:
            pos["underlyingPrice"] = undPrice
        if delta is not None:
            pos["delta"] = delta * pos["position"] * pos.get("multiplier", 1.0)
        if theta is not None:
            pos["theta"] = theta * pos["position"] * pos.get("multiplier", 1.0)
        if gamma is not None:
            pos["gamma"] = gamma * pos["position"] * pos.get("multiplier", 1.0)
        if vega is not None:
            pos["vega"] = vega * pos["position"] * pos.get("multiplier", 1.0)
        if impliedVol is not None:
            pos["impliedVol"] = impliedVol
        if con_id in self.pending_greeks:
            self.pending_greeks.discard(con_id)
            if not self.pending_greeks:
                self.greeks_received.set()

    def securityDefinitionOptionParameter(
        self,
        reqId,
        exchange,
        underlyingConId,
        tradingClass,
        multiplier,
        expirations,
        strikes,
    ):
        key = self.req_id_map.get(reqId)
        if not key:
            return
        if key not in self.option_chains:
            self.option_chains[key] = {
                "exchange": exchange,
                "underlyingConId": underlyingConId,
                "tradingClass": tradingClass,
                "multiplier": multiplier,
                "expirations": sorted(expirations),
                "strikes": sorted(strikes),
            }
        else:
            chain = self.option_chains[key]
            chain["expirations"] = sorted(set(chain["expirations"]) | set(expirations))
            chain["strikes"] = sorted(set(chain["strikes"]) | set(strikes))
            if tradingClass:
                chain["tradingClass"] = tradingClass
            if multiplier:
                chain["multiplier"] = multiplier
            if exchange:
                chain["exchange"] = exchange
        logger.debug(
            "Option chain slice: symbol=%s exchange=%s expiries=%d strikes=%d",
            key, exchange, len(expirations), len(strikes),
        )

    def securityDefinitionOptionParameterEnd(self, reqId):
        key = self.req_id_map.get(reqId)
        if key and key in self.pending_chains:
            self.pending_chains.discard(key)
            if not self.pending_chains:
                self.option_chain_ready.set()
            chain = self.option_chains.get(key, {})
            logger.info(
                "Option chain ready: %s — %d expiries, %d strikes",
                key, len(chain.get("expirations", [])), len(chain.get("strikes", [])),
            )

    def contractDetails(self, reqId, contractDetails):
        self.contract_details.setdefault(reqId, []).append(contractDetails)

    def symbolSamples(self, reqId, contractDescriptions):
        self.matching_symbols[reqId] = list(contractDescriptions)
        logger.debug("symbolSamples reqId=%s count=%d", reqId, len(contractDescriptions))

    def contractDetailsEnd(self, reqId):
        if reqId in self.pending_contract_details:
            self.pending_contract_details.discard(reqId)
            if not self.pending_contract_details:
                self.contract_details_ready.set()
            count = len(self.contract_details.get(reqId, []))
            logger.debug("Contract details complete: reqId=%s count=%d", reqId, count)

    def tickSnapshotEnd(self, reqId):
        if reqId in self.pending_market_data:
            self.pending_market_data.discard(reqId)
            if not self.pending_market_data:
                self.market_data_ready.set()

    def orderStatus(
        self,
        orderId,
        status,
        filled,
        remaining,
        avgFillPrice,
        permId,
        parentId,
        lastFillPrice,
        clientId,
        whyHeld,
        mktCapPrice,
    ):
        self.order_status[orderId] = {
            "status": status,
            "filled": filled,
            "remaining": remaining,
            "avgFillPrice": avgFillPrice,
            "lastFillPrice": lastFillPrice,
        }
        logger.info(
            "Order status: id=%s status=%s filled=%s remaining=%s avgFill=%.4f",
            orderId, status, filled, remaining, avgFillPrice or 0,
        )

    def openOrder(self, orderId, contract, order, orderState):
        logger.info(
            "Open order: id=%s %s %s %s qty=%s @ %s",
            orderId, order.action, contract.symbol, contract.secType,
            order.totalQuantity, getattr(order, "lmtPrice", "MKT"),
        )

    def openOrderEnd(self):
        pass


def hk_symbol_variants(symbol: str) -> list[str]:
    """HK tickers may appear as 700, 0700, or 2800 depending on source."""
    sym = symbol.strip().upper()
    variants = [sym]
    if sym.isdigit():
        stripped = sym.lstrip("0") or sym
        if stripped not in variants:
            variants.append(stripped)
        padded = sym.zfill(4)
        if padded not in variants:
            variants.append(padded)
    return variants


def is_sehk_market(parsed: ParsedTicker) -> bool:
    return (
        parsed.exchange == "SEHK"
        or parsed.currency == "HKD"
        or (parsed.symbol.isdigit() and parsed.primary_exchange == "SEHK")
    )


def underlying_from_contract(contract: Contract, raw_ticker: str = "") -> dict:
    sym = contract.symbol
    is_hk = contract.currency == "HKD"
    return {
        "conId": contract.conId,
        "symbol": sym,
        "exchange": contract.exchange or ("SEHK" if is_hk else "SMART"),
        "currency": contract.currency or ("HKD" if is_hk else "USD"),
        "primaryExchange": getattr(contract, "primaryExchange", "") or ("SEHK" if is_hk else ""),
        "secType": contract.secType or "STK",
        "localSymbol": getattr(contract, "localSymbol", ""),
        "market": raw_ticker or sym,
    }


def pick_sehk_contract(details: list, target_symbol: str) -> Contract | None:
    """Choose the best SEHK/HKD stock contract from contract details."""
    if not details:
        return None

    targets = set(hk_symbol_variants(target_symbol))
    scored: list[tuple[int, Contract]] = []

    for cd in details:
        c = cd.contract
        if c.secType != "STK" or c.currency != "HKD":
            continue
        sym_ok = c.symbol in targets or c.symbol.lstrip("0") in targets
        if not sym_ok and not target_symbol.isdigit():
            continue

        score = 0
        if getattr(c, "primaryExchange", "") == "SEHK":
            score += 10
        if c.exchange == "SEHK":
            score += 8
        if c.symbol in targets:
            score += 5
        if sym_ok:
            score += 3
        scored.append((score, c))

    if not scored:
        for cd in details:
            c = cd.contract
            if c.secType == "STK" and c.currency == "HKD":
                scored.append((1, c))

    if not scored:
        return None

    scored.sort(key=lambda x: -x[0])
    return scored[0][1]


def fetch_matching_symbols(app: IBApi, pattern: str, timeout: float = 10) -> list:
    """Search IBKR symbol directory for matching contracts."""
    req_id = app.next_req_id()
    app.matching_symbols.pop(req_id, None)
    app.reqMatchingSymbols(req_id, pattern)

    deadline = time.time() + timeout
    while time.time() < deadline:
        if req_id in app.matching_symbols:
            return app.matching_symbols.get(req_id, [])
        time.sleep(0.1)

    return []


def resolve_sehk_stock(app: IBApi, parsed: ParsedTicker) -> dict | None:
    """
    Resolve a Hong Kong (SEHK) stock to the correct conId.

    IBKR requires exchange=SEHK, currency=HKD for HK listings.
    """
    cache_key = f"SEHK:{parsed.symbol}"
    if cache_key in _conid_cache:
        logger.debug("Using cached SEHK contract for %s (conId=%s)", parsed.symbol, _conid_cache[cache_key]["conId"])
        return _conid_cache[cache_key].copy()

    for sym in hk_symbol_variants(parsed.symbol):
        # Primary: direct SEHK listing (matches TWS contract description)
        for exchange, primary in (("SEHK", "SEHK"), ("SMART", "SEHK")):
            contract = make_stock_contract(sym, exchange, "HKD", primary)
            logger.debug("SEHK lookup: symbol=%s exchange=%s primary=%s", sym, exchange, primary)
            details = fetch_contract_details(app, contract, timeout=12)
            picked = pick_sehk_contract(details, parsed.symbol)
            if picked and picked.conId:
                result = underlying_from_contract(picked, parsed.raw)
                _conid_cache[cache_key] = result
                logger.info(
                    "Resolved SEHK %s -> conId=%s symbol=%s exchange=%s primary=%s",
                    parsed.raw or sym, result["conId"], result["symbol"],
                    result["exchange"], result["primaryExchange"],
                )
                return result.copy()

        # Fallback: qualify by conId from matching symbols search
        for pattern in hk_symbol_variants(sym):
            descriptions = fetch_matching_symbols(app, pattern, timeout=10)
            for desc in descriptions:
                c = desc.contract
                if c.secType != "STK" or c.currency != "HKD":
                    continue
                if c.conId:
                    qual = make_contract_from_conid(c.conId, "SEHK")
                    details = fetch_contract_details(app, qual, timeout=12)
                    picked = pick_sehk_contract(details, parsed.symbol) or c
                    if picked.conId:
                        result = underlying_from_contract(picked, parsed.raw)
                        _conid_cache[cache_key] = result
                        logger.info(
                            "Resolved SEHK %s via symbol search -> conId=%s",
                            parsed.raw or sym, result["conId"],
                        )
                        return result.copy()

    logger.warning("Could not resolve SEHK contract for %s", parsed.raw or parsed.symbol)
    return None


def _symbols_match(a: str, b: str) -> bool:
    return a == b or a in hk_symbol_variants(b) or b in hk_symbol_variants(a)


def resolve_us_stock(app: IBApi, parsed: ParsedTicker) -> dict | None:
    """Resolve a US (or non-HK) stock via contract details."""
    cache_key = f"US:{parsed.symbol}"
    if cache_key in _conid_cache:
        return _conid_cache[cache_key].copy()

    sym = parsed.symbol
    candidates: list[tuple[str, str, str]] = []
    if parsed.exchange and parsed.currency:
        candidates.append((parsed.exchange, parsed.currency, parsed.primary_exchange))
    candidates.extend([
        ("SMART", "USD", ""),
        ("SMART", "USD", "ISLAND"),
        ("SMART", "USD", "ARCA"),
        ("NASDAQ", "USD", ""),
        ("NYSE", "USD", ""),
    ])

    seen: set[tuple[str, str, str]] = set()
    for exchange, currency, primary in candidates:
        key = (exchange, currency, primary)
        if key in seen:
            continue
        seen.add(key)

        contract = make_stock_contract(sym, exchange, currency, primary)
        details = fetch_contract_details(app, contract, timeout=12)
        if not details:
            continue

        c = details[0].contract
        result = {
            "conId": c.conId,
            "symbol": c.symbol,
            "exchange": c.exchange,
            "currency": c.currency,
            "primaryExchange": getattr(c, "primaryExchange", ""),
            "secType": c.secType or "STK",
            "localSymbol": getattr(c, "localSymbol", ""),
            "market": parsed.raw or sym,
        }
        _conid_cache[cache_key] = result
        logger.info(
            "Resolved %s -> conId=%s exchange=%s currency=%s",
            parsed.raw or sym, c.conId, c.exchange, c.currency,
        )
        return result.copy()

    return None


def normalize_contract_for_mktdata(contract: Contract, pos: dict | None = None) -> Contract:
    """
    Build a fully-qualified contract for reqMktData.
    Portfolio callbacks often omit exchange — HK stocks require SEHK.
    """
    c = Contract()
    c.conId = contract.conId
    c.symbol = contract.symbol
    c.secType = contract.secType

    currency = contract.currency or (pos or {}).get("currency", "")
    if not currency and contract.symbol and str(contract.symbol).isdigit():
        currency = "HKD"
    c.currency = currency or "USD"

    exchange = contract.exchange or (pos or {}).get("exchange", "")
    primary = getattr(contract, "primaryExchange", "") or (pos or {}).get("primaryExchange", "")

    if not exchange:
        if c.currency == "HKD":
            exchange = "SEHK"
            primary = primary or "SEHK"
        else:
            exchange = "SMART"

    c.exchange = exchange
    if primary:
        c.primaryExchange = primary
    elif c.currency == "HKD":
        c.primaryExchange = "SEHK"

    if contract.secType == "OPT":
        c.lastTradeDateOrContractMonth = contract.lastTradeDateOrContractMonth
        c.strike = contract.strike
        c.right = contract.right
        c.multiplier = contract.multiplier
        if getattr(contract, "tradingClass", ""):
            c.tradingClass = contract.tradingClass
        if getattr(contract, "localSymbol", ""):
            c.localSymbol = contract.localSymbol

    return c


def request_portfolio_mktdata(app: IBApi) -> None:
    """Subscribe to market data for all open portfolio positions."""
    app.req_id_to_conid.clear()
    app.pending_greeks.clear()
    app.pending_stocks.clear()

    for con_id, pos in app.portfolio.items():
        raw = app.contracts.get(con_id)
        if not raw:
            continue
        contract = normalize_contract_for_mktdata(raw, pos)
        req_id = app.next_req_id()
        app.req_id_to_conid[req_id] = con_id

        if pos["secType"] == "OPT":
            app.pending_greeks.add(con_id)
            logger.debug(
                "reqMktData OPT %s reqId=%s conId=%s exchange=%s",
                pos["symbol"], req_id, con_id, contract.exchange,
            )
            app.reqMktData(req_id, contract, "", False, False, [])
        elif pos["secType"] == "STK":
            app.pending_stocks.add(con_id)
            logger.debug(
                "reqMktData STK %s reqId=%s conId=%s exchange=%s currency=%s",
                pos["symbol"], req_id, con_id, contract.exchange, contract.currency,
            )
            app.reqMktData(req_id, contract, "", False, False, [])


def make_stock_contract(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str = "",
) -> Contract:
    c = Contract()
    c.symbol = str(symbol)
    c.secType = "STK"
    c.exchange = exchange
    c.currency = currency
    if primary_exchange:
        c.primaryExchange = primary_exchange
    return c


def make_option_contract(
    symbol: str,
    expiry: str,
    strike: float,
    right: str = "C",
    exchange: str = "SMART",
    currency: str = "USD",
    multiplier: str = "100",
    trading_class: str = "",
    primary_exchange: str = "",
) -> Contract:
    c = Contract()
    c.symbol = str(symbol)
    c.secType = "OPT"
    c.currency = currency
    c.lastTradeDateOrContractMonth = expiry
    c.strike = strike
    c.right = right
    c.multiplier = multiplier
    if trading_class:
        c.tradingClass = trading_class

    # HK options: route via SMART with SEHK primary (matches TWS defaults)
    if currency == "HKD":
        c.exchange = "SMART"
        c.primaryExchange = primary_exchange or "SEHK"
    else:
        c.exchange = exchange or "SMART"
        if primary_exchange:
            c.primaryExchange = primary_exchange
    return c


def normalize_option_for_mktdata(contract: Contract) -> Contract:
    """Return a copy of an option contract qualified for reqMktData snapshots."""
    c = Contract()
    c.symbol = contract.symbol
    c.secType = contract.secType
    c.currency = contract.currency
    c.lastTradeDateOrContractMonth = contract.lastTradeDateOrContractMonth
    c.strike = contract.strike
    c.right = contract.right
    c.multiplier = contract.multiplier
    if getattr(contract, "tradingClass", ""):
        c.tradingClass = contract.tradingClass
    if getattr(contract, "localSymbol", ""):
        c.localSymbol = contract.localSymbol

    if contract.currency == "HKD":
        c.exchange = "SMART"
        c.primaryExchange = getattr(contract, "primaryExchange", "") or "SEHK"
    else:
        c.exchange = contract.exchange or "SMART"
        primary = getattr(contract, "primaryExchange", "")
        if primary:
            c.primaryExchange = primary
    return c


def make_limit_order(action: str, quantity: float, limit_price: float) -> Order:
    order = Order()
    order.action = action
    order.totalQuantity = abs(quantity)
    order.orderType = "LMT"
    order.lmtPrice = round(limit_price, 2)
    order.tif = "DAY"
    order.transmit = True
    return order


def connect_ib(host: str, port: int, client_id: int, timeout: float = 15) -> IBApi:
    """Connect to TWS/IB Gateway, retrying with alternate client IDs if needed."""
    last_error = ""
    client_ids = [client_id] + [client_id + i for i in range(1, 6)] + list(range(1, 6))
    logger.info("Connecting to IBKR at %s:%s (preferred clientId=%s)", host, port, client_id)

    for cid in client_ids:
        app = IBApi()
        app.client_id = cid
        app.connection_failed.clear()
        app.order_id_ready.clear()
        app.connection_error_msg = ""

        app.connect(host, port, clientId=cid)
        thread = threading.Thread(target=app.run, daemon=True, name=f"ibkr-{cid}")
        thread.start()
        app._reader_thread = thread

        deadline = time.time() + timeout
        while time.time() < deadline:
            if app.order_id_ready.is_set() and app.isConnected():
                app.reqMarketDataType(config.MARKET_DATA_TYPE)
                app.reqManagedAccts()
                wait_ib_event(app.managed_accounts_ready, 5, app)
                logger.info("Connected to IBKR on %s:%s (clientId=%s)", host, port, cid)
                register_ib_app(app)
                return app
            if app.connection_failed.is_set():
                last_error = app.connection_error_msg or f"Connection failed (clientId={cid})"
                logger.warning("Connect attempt failed (clientId=%s): %s", cid, last_error)
                break
            time.sleep(0.1)

        if not app.connection_failed.is_set() and not app.order_id_ready.is_set():
            last_error = (
                f"No response from IBKR on {host}:{port} (clientId={cid}). "
                "Is TWS/IB Gateway running with API enabled?"
            )
            logger.warning("Connect timed out (clientId=%s)", cid)

        try:
            app.disconnect()
        except Exception:
            pass
        time.sleep(0.3)

    logger.error("All connection attempts failed: %s", last_error)
    raise TimeoutError(last_error or f"Could not connect to IBKR at {host}:{port}")


def resolve_account(app: IBApi, account: str = "") -> str:
    """Return explicit account or first managed account from IBKR."""
    if account:
        return account
    if not app.managed_accounts:
        app.managed_accounts_ready.clear()
        app.reqManagedAccts()
        wait_ib_event(app.managed_accounts_ready, 5, app)
    if not app.managed_accounts:
        raise RuntimeError(
            "No IBKR account available. Set IB_ACCOUNT in .env or log into TWS/Gateway."
        )
    return app.managed_accounts[0]


def request_portfolio(app: IBApi, account: str = "", timeout: float = 45):
    if not app.isConnected():
        raise ConnectionError("Not connected to IBKR. Restart TWS/Gateway and refresh the dashboard.")

    account = resolve_account(app, account)
    app.done.clear()
    app.connection_errors.clear()
    logger.info("Requesting portfolio for account %s", account)

    # Unsubscribe first so accountDownloadEnd fires reliably on re-request
    if app._portfolio_subscribed:
        logger.debug("Unsubscribing previous account updates for %s", app._subscribed_account)
        app.reqAccountUpdates(False, app._subscribed_account)
        app._portfolio_subscribed = False
        interruptible_sleep(0.5, app)

    app.reqAccountUpdates(True, account)
    app._portfolio_subscribed = True
    app._subscribed_account = account

    if not wait_ib_event(app.done, timeout, app):
        if app.portfolio:
            logger.warning(
                "accountDownloadEnd not received — using %d cached positions",
                len(app.portfolio),
            )
            return
        recent_errors = "; ".join(app.connection_errors[-3:])
        logger.error("Portfolio download timed out for account %s: %s", account, recent_errors)
        raise TimeoutError(
            f"Timed out waiting for portfolio download (account={account}). "
            f"Recent IBKR messages: {recent_errors or 'none'}"
        )


def cancel_portfolio(app: IBApi, account: str = ""):
    if not app.isConnected() or not app._portfolio_subscribed:
        return
    try:
        account = resolve_account(app, account)
    except RuntimeError:
        account = app._subscribed_account
    if account:
        logger.debug("Unsubscribing account updates for %s", account)
        app.reqAccountUpdates(False, account)
        app._portfolio_subscribed = False
        app._subscribed_account = ""


def cancel_all_market_data(app: IBApi) -> None:
    """Cancel open market-data lines so disconnect is not blocked."""
    req_ids = set(app.pending_market_data) | set(app.req_id_to_conid.keys())
    for req_id in req_ids:
        try:
            app.cancelMktData(req_id)
        except Exception:
            pass
    app.pending_market_data.clear()


def disconnect_ib(app: IBApi | None = None, account: str = "") -> None:
    """Cancel subscriptions and close the IBKR socket (safe to call multiple times)."""
    global _active_ib_app
    target = app or _active_ib_app
    if target is None:
        return

    ensure_ib_app_state(target)
    target._shutdown = True
    try:
        cancel_all_market_data(target)
        cancel_portfolio(target, account or config.IB_ACCOUNT)
    except Exception as exc:
        logger.debug("IBKR pre-disconnect cleanup: %s", exc)

    try:
        if target.isConnected():
            target.disconnect()
            logger.info("IBKR connection closed")
    except Exception as exc:
        logger.debug("IBKR disconnect: %s", exc)

    if target is _active_ib_app:
        _active_ib_app = None


def _shutdown_ib_on_exit() -> None:
    disconnect_ib()


atexit.register(_shutdown_ib_on_exit)


def fetch_contract_details(app: IBApi, contract: Contract, timeout: float = 10) -> list:
    """Request contract details and wait for the response."""
    req_id = app.next_req_id()
    app.contract_details[req_id] = []
    app.pending_contract_details.add(req_id)
    app.reqContractDetails(req_id, contract)

    deadline = time.time() + timeout
    while time.time() < deadline:
        if req_id not in app.pending_contract_details:
            break
        if getattr(app, "_shutdown", False):
            raise KeyboardInterrupt("IB shutdown requested")
        time.sleep(0.1)

    app.pending_contract_details.discard(req_id)
    return app.contract_details.get(req_id, [])


def get_stock_underlying(app: IBApi, symbol: str) -> dict | None:
    """Resolve underlying stock conId/exchange/currency from portfolio or contract lookup."""
    parsed = parse_ticker(symbol)
    sym = parsed.symbol
    variants = set(hk_symbol_variants(sym))

    # 1. Portfolio — most reliable when position exists
    for con_id, pos in app.portfolio.items():
        if pos["secType"] != "STK" or pos["position"] == 0:
            continue
        pos_sym = pos["symbol"]
        if pos_sym not in variants and pos_sym != sym and not _symbols_match(pos_sym, sym):
            continue
        contract = app.contracts.get(con_id)
        if contract:
            result = underlying_from_contract(contract, parsed.raw or symbol)
            result["conId"] = con_id
        else:
            result = {
                "conId": con_id,
                "symbol": pos_sym,
                "exchange": pos.get("exchange") or parsed.exchange,
                "currency": pos.get("currency") or parsed.currency,
                "primaryExchange": parsed.primary_exchange,
                "secType": "STK",
                "market": "portfolio",
            }
        cache_key = f"SEHK:{sym}" if is_sehk_market(parsed) else f"US:{sym}"
        _conid_cache[cache_key] = result
        logger.info("Resolved %s from portfolio -> conId=%s", symbol, result["conId"])
        return result

    # 2. SEHK — dedicated resolver (exchange=SEHK, currency=HKD)
    if is_sehk_market(parsed):
        return resolve_sehk_stock(app, parsed)

    # 3. US / other markets
    return resolve_us_stock(app, parsed)


def fetch_stock_price(app: IBApi, underlying: dict, timeout: float = 8) -> float:
    """Get stock price via snapshot (supports live, delayed, close, frozen NAV)."""
    raw = make_contract_from_conid(
        underlying["conId"],
        underlying.get("exchange", ""),
    )
    contract = normalize_contract_for_mktdata(raw, underlying)
    req_id = app.next_req_id()
    md = request_market_snapshot(app, contract, req_id, wait_timeout=timeout)
    price = best_price_from_md(md)
    if price:
        logger.info(
            "Stock price for %s: %.2f (source: %s)",
            underlying["symbol"], price,
            next((k for k in md if md.get(k) == price), "unknown"),
        )
    else:
        logger.warning("No price data for %s — market may be closed or data frozen", underlying["symbol"])
    return price


def request_option_chain(app: IBApi, symbol: str, underlying: dict | None = None):
    if underlying is None:
        underlying = get_stock_underlying(app, symbol)
    if not underlying or not underlying.get("conId"):
        raise ValueError(f"Could not resolve underlying contract for {symbol}")

    chain_key = underlying["symbol"]
    app.option_chain_ready.clear()
    app.pending_chains.add(chain_key)
    req_id = app.next_req_id()
    app.req_id_map[req_id] = chain_key
    logger.info(
        "Requesting option chain: %s conId=%s exchange=%s currency=%s",
        chain_key, underlying["conId"], underlying.get("exchange"), underlying.get("currency"),
    )
    app.reqSecDefOptParams(req_id, chain_key, "", "STK", underlying["conId"])


def request_market_snapshot(
    app: IBApi,
    contract: Contract,
    req_id: int,
    wait_timeout: float = 8,
    wait_for_iv: bool = False,
    generic_ticks: str = "",
) -> dict:
    """
    Request market data for a contract and wait for ticks.

    Stocks use IB snapshot mode (single shot). Options use a short streaming
    subscription because snapshot + option model ticks triggers IB error 321.

    Set wait_for_iv=True when IV is required (vol smile) — waits for implied_vol
    ticks instead of returning early on bid/close alone.
    """
    contract = normalize_option_for_mktdata(contract) if contract.secType == "OPT" else contract
    app.market_data[req_id] = {}
    app.pending_market_data.add(req_id)

    is_option = contract.secType == "OPT"
    ticks = generic_ticks
    if is_option and wait_for_iv and not ticks:
        ticks = "106"

    if is_option:
        app.reqMktData(req_id, contract, ticks, False, False, [])
    else:
        app.reqMktData(req_id, contract, "", True, False, [])

    deadline = datetime.now().timestamp() + wait_timeout
    started = time.time()
    try:
        while datetime.now().timestamp() < deadline:
            ensure_ib_app_state(app)
            if getattr(app, "_shutdown", False):
                raise KeyboardInterrupt("IB shutdown requested")
            md = app.market_data.get(req_id, {})
            if is_option and wait_for_iv:
                if md.get("implied_vol", 0) > 0:
                    interruptible_sleep(0.2, app)
                    break
                if req_id not in app.pending_market_data:
                    break
                # Streaming options: if ticks arrived but no IV, stop waiting early
                elapsed = time.time() - started
                if elapsed >= min(1.5, wait_timeout * 0.6) and md:
                    has_quote = best_price_from_md(md) > 0 or md.get("model_opt") or md.get("bid_opt")
                    if has_quote and md.get("implied_vol", 0) <= 0:
                        break
            elif is_option:
                if best_price_from_md(md) > 0 or md.get("implied_vol", 0) > 0:
                    interruptible_sleep(0.25, app)
                    break
                if req_id not in app.pending_market_data:
                    break
            elif req_id not in app.pending_market_data:
                break
            interruptible_sleep(0.05, app)
    except KeyboardInterrupt:
        if is_option:
            try:
                app.cancelMktData(req_id)
            except Exception:
                pass
        app.pending_market_data.discard(req_id)
        raise

    if is_option:
        try:
            app.cancelMktData(req_id)
        except Exception:
            pass

    app.pending_market_data.discard(req_id)
    return app.market_data.get(req_id, {})


def place_limit_order(app: IBApi, contract: Contract, action: str, quantity: float, limit_price: float) -> int:
    if app.next_order_id is None:
        raise RuntimeError("Order ID not available")
    order_id = app.next_order_id
    app.next_order_id += 1
    order = make_limit_order(action, quantity, limit_price)
    logger.info(
        "Placing limit order: id=%s %s %s qty=%s @ %.2f",
        order_id, action, contract.symbol, quantity, limit_price,
    )
    app.placeOrder(order_id, contract, order)
    return order_id


def dte_from_expiry(expiry: str) -> int:
    """Return days to expiration from YYYYMMDD string."""
    exp_date = datetime.strptime(expiry, "%Y%m%d").date()
    return (exp_date - datetime.now().date()).days
