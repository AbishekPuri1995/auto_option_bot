"""Streamlit dashboard for IBKR portfolio tracking and bot control."""

import os
import time

import pandas as pd
import plotly.express as px
import streamlit as st

import config
from call_scanner import iter_scan_calls_by_premium_pct
from helper_functions import (
    ensure_connection,
    get_call_coverage,
    get_or_create_app,
    load_pnl_log,
    load_position_snapshots,
    maybe_save_position_snapshots,
    option_profit_pct,
    portfolio_to_dataframe,
    read_last_snapshot_time,
    run_bot,
    seconds_until_next_snapshot,
    update_portfolio,
)
from vol_smile import iter_fetch_vol_smile
from ibkr_api import IBApi, disconnect_ib, dte_from_expiry, resolve_account

st.set_page_config(page_title="Auto Option Bot", layout="wide")


def enrich_scan_df(df: pd.DataFrame) -> pd.DataFrame:
    """Ensure derived scan columns exist (handles cached session results)."""
    if df.empty:
        return df
    out = df.copy()
    if "cushion_pct" not in out.columns and "premium_pct" in out.columns:
        out["cushion_pct"] = out["premium_pct"] + out.get("otm_pct", 0)
    if "breakeven_price" not in out.columns and "stock_price" in out.columns:
        out["breakeven_price"] = out["stock_price"] * (1 + out["cushion_pct"] / 100)
    return out


def format_scan_table(df: pd.DataFrame) -> pd.DataFrame:
    """Format scan results for display."""
    if df.empty:
        return df
    display = enrich_scan_df(df)
    display = display[[
        "expiry", "dte", "strike", "bid", "ask", "last", "close",
        "mark", "price_source", "premium_pct", "otm_pct", "cushion_pct",
        "breakeven_price", "stock_price",
    ]].copy()
    display.columns = [
        "Expiry", "DTE", "Strike", "Bid", "Ask", "Last", "Close",
        "Mark", "Price Used", "Premium %", "OTM %", "Full Cushion %",
        "Breakeven", "Stock Price",
    ]
    return display


def render_premium_chart(scan_df: pd.DataFrame, ticker: str, min_pct: float, max_pct: float):
    chart_df = enrich_scan_df(scan_df)
    for col in ("dte", "premium_pct", "strike", "bid"):
        chart_df[col] = pd.to_numeric(chart_df[col], errors="coerce")

    fig = px.scatter(
        chart_df,
        x="dte",
        y="premium_pct",
        color="strike",
        hover_data=[
            "expiry", "strike", "bid", "ask", "last", "close",
            "mark", "price_source", "otm_pct", "cushion_pct", "breakeven_price",
        ],
        title=f"{ticker} calls: premium % vs DTE ({min_pct}–{max_pct}% band)",
        labels={"dte": "Days to Expiry", "premium_pct": "Bid as % of Stock"},
    )
    fig.update_traces(
        marker=dict(size=14, opacity=0.85, line=dict(width=1, color="white")),
    )
    fig.add_hline(y=min_pct, line_dash="dash", line_color="green", annotation_text="Min %")
    fig.add_hline(y=max_pct, line_dash="dash", line_color="red", annotation_text="Max %")
    st.plotly_chart(fig, use_container_width=True)

# --- Session state: IB connection ---
if "app" not in st.session_state:
    st.session_state.app = None
if "connection_error" not in st.session_state:
    st.session_state.connection_error = None
if "skip_portfolio_once" not in st.session_state:
    st.session_state.skip_portfolio_once = False

if st.session_state.app is None:
    try:
        st.session_state.app = get_or_create_app()
        st.session_state.connection_error = None
    except Exception as e:
        st.session_state.connection_error = str(e)

app: IBApi | None = ensure_connection(st.session_state.app)
st.session_state.app = app
if app is None and st.session_state.connection_error is None:
    st.session_state.connection_error = (
        f"Could not connect to IBKR at {config.IB_HOST}:{config.IB_PORT}"
    )

# --- Sidebar ---
st.sidebar.title("Auto Option Bot")
st.sidebar.markdown(f"**Host:** {config.IB_HOST}:{config.IB_PORT}")
connected = app is not None and app.isConnected()
st.sidebar.markdown(f"**Status:** {'Connected' if connected else 'Disconnected'}")
if app and app.client_id:
    st.sidebar.markdown(f"**Client ID:** {app.client_id}")

if connected and app.managed_accounts:
    st.sidebar.markdown(f"**Account:** {resolve_account(app, config.IB_ACCOUNT)}")

if st.sidebar.button("Connect / Reconnect"):
    try:
        st.session_state.app = get_or_create_app()
        st.session_state.connection_error = None
        st.rerun()
    except Exception as e:
        st.session_state.connection_error = str(e)
        st.sidebar.error(str(e))

if connected and st.sidebar.button("Disconnect IB"):
    disconnect_ib(app, config.IB_ACCOUNT)
    st.session_state.app = None
    st.sidebar.info("IBKR disconnected")
    st.rerun()

if not connected:
    st.error(f"Not connected to IBKR: {st.session_state.connection_error}")
    st.info(
        "**Checklist:**\n"
        "1. TWS or IB Gateway is running and logged in\n"
        "2. API enabled: Configure → API → Settings → *Enable ActiveX and Socket Clients*\n"
        f"3. Port matches `.env` — paper **7497**, live **7496** (yours: **{config.IB_PORT}**)\n"
        f"4. No other app is using client ID **{config.IB_CLIENT_ID}**\n"
        "5. Click **Connect / Reconnect** after starting TWS"
    )
    st.stop()

if st.sidebar.button("Refresh Portfolio"):
    st.session_state.pop("last_refresh", None)

if st.sidebar.button("Run Bot Now"):
    try:
        with st.spinner("Running bot..."):
            run_bot(st.session_state.app, account=config.IB_ACCOUNT, dry_run=False)
        st.sidebar.success("Bot run complete")
    except Exception as e:
        st.sidebar.error(str(e))

if st.sidebar.button("Dry Run Bot"):
    try:
        with st.spinner("Dry run..."):
            run_bot(st.session_state.app, account=config.IB_ACCOUNT, dry_run=True)
        st.sidebar.info("Dry run logged")
    except Exception as e:
        st.sidebar.error(str(e))

st.sidebar.markdown("---")
st.sidebar.markdown("**Settings**")
st.sidebar.markdown(f"- Profit take: {config.PROFIT_TAKE_PCT}%")
st.sidebar.markdown(f"- Min coverage: {config.MIN_COVERAGE_PCT}%")
st.sidebar.markdown(f"- Target premium: {config.TARGET_PREMIUM_PCT}%")
st.sidebar.markdown(f"- DTE range: {config.MIN_DTE}–{config.MAX_DTE} days")

auto_refresh = st.sidebar.checkbox("Auto-refresh portfolio (30s)", value=False)

last_snap = read_last_snapshot_time()
if last_snap:
    st.sidebar.caption(f"Last snapshot: {last_snap.strftime('%Y-%m-%d %H:%M:%S')}")
    mins_left = int(seconds_until_next_snapshot() // 60)
    secs_left = int(seconds_until_next_snapshot() % 60)
    st.sidebar.caption(
        f"Next auto-snapshot in ~{mins_left}m {secs_left:02d}s "
        f"(every {config.POSITION_SNAPSHOT_INTERVAL_MINUTES} min)"
    )
else:
    st.sidebar.caption("No position snapshots stored yet.")

if st.sidebar.button("Snapshot Positions Now"):
    try:
        with st.spinner("Saving position snapshot..."):
            saved = maybe_save_position_snapshots(app, config.IB_ACCOUNT, force=True)
        if saved:
            st.sidebar.success("Snapshot saved")
        else:
            st.sidebar.warning("No open positions to snapshot")
        st.rerun()
    except Exception as e:
        st.sidebar.error(str(e))

# --- Main tabs ---
st.title("Auto Option Bot")
tab_portfolio, tab_scanner = st.tabs(["Portfolio", "Call Option Scanner"])

# ===================== CALL OPTION SCANNER =====================
with tab_scanner:
    st.subheader("Call Option Scanner")
    st.caption(
        "Find call options whose **bid** is between a min and max % of the underlying price. "
        "**Full Cushion %** = Premium % + OTM % — how far spot can rise (from now) before a "
        "short call underperforms holding stock (breakeven ≈ strike + premium). "
        "Use **QQQ** for US stocks, **2800** or **2800.HK** for Hong Kong (SEHK/HKD)."
    )

    with st.form("call_scanner_form"):
        c1, c2, c3, c4, c5 = st.columns([2, 1, 1, 1, 1])
        with c1:
            scan_ticker = st.text_input("Ticker", value="QQQ")
        with c2:
            scan_min_pct = st.number_input("Min premium %", min_value=0.5, max_value=20.0, value=2.0, step=0.5)
        with c3:
            scan_max_pct = st.number_input("Max premium %", min_value=0.5, max_value=30.0, value=5.0, step=0.5)
        with c4:
            scan_min_dte = st.number_input("Min DTE", min_value=1, max_value=365, value=config.MIN_DTE)
        with c5:
            scan_max_dte = st.number_input("Max DTE", min_value=1, max_value=365, value=config.MAX_DTE)
        scan_submitted = st.form_submit_button("Scan Calls", type="primary")

    if scan_submitted and scan_ticker:
        scan_ticker = scan_ticker.upper().strip()
        if scan_min_pct > scan_max_pct:
            st.error("Min premium % must be less than or equal to max premium %.")
        else:
            status_ph = st.empty()
            progress_ph = st.empty()
            metric_ph = st.empty()
            table_ph = st.empty()

            scan_df = pd.DataFrame()
            spot = 0.0
            expirations: list[str] = []
            progress_bar = None
            live_rows: list[dict] = []

            try:
                for event in iter_scan_calls_by_premium_pct(
                    app,
                    scan_ticker,
                    min_premium_pct=scan_min_pct,
                    max_premium_pct=scan_max_pct,
                    min_dte=int(scan_min_dte),
                    max_dte=int(scan_max_dte),
                ):
                    if event["type"] == "meta":
                        spot = event["spot"]
                        expirations = event["expirations"]
                        total = event["total"]
                        metric_ph.metric(f"{scan_ticker} price", f"${spot:,.2f}")
                        status_ph.info(
                            f"Scanning **{scan_ticker}** — checking **{total}** contracts "
                            f"({scan_min_pct}–{scan_max_pct}% premium band)…"
                        )
                        progress_bar = progress_ph.progress(0.0, text="Starting scan…")
                    elif event["type"] == "progress" and progress_bar is not None:
                        pct = event["checked"] / event["total"] if event["total"] else 1.0
                        progress_bar.progress(
                            pct,
                            text=f"Checked {event['checked']}/{event['total']} contracts…",
                        )
                    elif event["type"] == "match":
                        live_rows.append(event["row"])
                        scan_df = pd.DataFrame(live_rows).sort_values(
                            ["dte", "premium_pct"], ascending=[True, True],
                        )
                        table_ph.dataframe(
                            format_scan_table(scan_df),
                            use_container_width=True,
                            hide_index=True,
                        )
                        status_ph.success(
                            f"**{len(scan_df)}** match(es) found — "
                            f"checked {event['checked']}/{event['total']} contracts"
                        )
                    elif event["type"] == "done":
                        scan_df = event["df"]
                        spot = event["spot"]
                        expirations = event["expirations"]
                    elif event["type"] == "error":
                        st.error(event["message"])
            except KeyboardInterrupt:
                disconnect_ib(app, config.IB_ACCOUNT)
                st.session_state.app = None
                status_ph.warning("Scan interrupted — IBKR disconnected.")
                if live_rows:
                    scan_df = pd.DataFrame(live_rows).sort_values(
                        ["dte", "premium_pct"], ascending=[True, True],
                    )
            except Exception as e:
                st.error(f"Scan failed: {e}")
                scan_df = pd.DataFrame()
                spot = 0.0
                expirations = []

            progress_ph.empty()
            if spot > 0 and scan_df.empty:
                status_ph.warning(
                    f"Scan complete — no calls matched the {scan_min_pct}–{scan_max_pct}% band."
                )
            elif not scan_df.empty:
                status_ph.success(f"Scan complete — **{len(scan_df)}** matching calls")

            st.session_state["scan_results"] = {
                "ticker": scan_ticker,
                "df": scan_df,
                "spot": spot,
                "expirations": expirations,
                "min_pct": scan_min_pct,
                "max_pct": scan_max_pct,
                "min_dte": int(scan_min_dte),
                "max_dte": int(scan_max_dte),
            }

    scan_results = st.session_state.get("scan_results")
    just_scanned = bool(scan_submitted and scan_ticker)
    if scan_results:
        scan_ticker = scan_results["ticker"]
        scan_df = scan_results["df"]
        spot = scan_results["spot"]
        scan_min_pct = scan_results["min_pct"]
        scan_max_pct = scan_results["max_pct"]
        scan_min_dte = scan_results["min_dte"]
        scan_max_dte = scan_results["max_dte"]

        if scan_ticker.endswith(".HK") or scan_ticker.isdigit():
            st.caption(
                "HK symbols use **SEHK/HKD**. Option chains and live quotes may only "
                "be available during Hong Kong trading hours."
            )

        if not just_scanned:
            if spot > 0:
                st.metric(f"{scan_ticker} price", f"${spot:,.2f}")
                st.caption(
                    f"Target bid range: ${spot * scan_min_pct / 100:,.2f} – "
                    f"${spot * scan_max_pct / 100:,.2f} ({scan_min_pct}–{scan_max_pct}% of spot)"
                )

            if scan_df.empty:
                if spot > 0:
                    st.warning(
                        f"No calls found for **{scan_ticker}** with bid between "
                        f"**{scan_min_pct}%–{scan_max_pct}%** of spot in **{scan_min_dte}–{scan_max_dte} DTE**. "
                        "Try widening the range, or retry during market hours for HK symbols."
                    )
                else:
                    st.error(
                        f"Could not resolve **{scan_ticker}**. For HK stocks use **2800** or **2800.HK**. "
                        "Check logs in `data/logs/ibkr_api.log` for details."
                    )
            else:
                st.success(f"Found **{len(scan_df)}** matching calls")
                if (scan_df["price_source"] != "bid").any():
                    st.caption(
                        "Bid/Ask may be **0** outside market hours — Premium % uses **close**, "
                        "**model**, or **delayed** prices when live quotes are unavailable "
                        f"(data type {config.MARKET_DATA_TYPE}: delayed frozen)."
                    )
                st.dataframe(format_scan_table(scan_df), use_container_width=True, hide_index=True)

        if not scan_df.empty:
            if just_scanned and (scan_df["price_source"] != "bid").any():
                st.caption(
                    "Bid/Ask may be **0** outside market hours — Premium % uses **close**, "
                    "**model**, or **delayed** prices when live quotes are unavailable "
                    f"(data type {config.MARKET_DATA_TYPE}: delayed frozen)."
                )
            render_premium_chart(scan_df, scan_ticker, scan_min_pct, scan_max_pct)

        expirations = scan_results.get("expirations") or []
        if spot > 0:
            st.divider()
            st.subheader("Volatility smile")
            st.caption(
                "Implied volatility vs strike for **calls and puts** at a single expiry. "
                "IV comes from IB's model (tickOptionComputation). "
                f"Typical load: ~30–90s ({config.VOL_SMILE_MAX_STRIKES} strikes × 2 sides)."
            )

            if not expirations:
                st.info(
                    "No expirations in the selected DTE range. Widen **Min/Max DTE** and scan again."
                )
            else:
                target_dte = (scan_min_dte + scan_max_dte) // 2
                default_idx = min(
                    range(len(expirations)),
                    key=lambda i: abs(dte_from_expiry(expirations[i]) - target_dte),
                )

                def _expiry_label(exp: str) -> str:
                    return f"{exp[:4]}-{exp[4:6]}-{exp[6:8]} ({dte_from_expiry(exp)} DTE)"

                sc1, sc2 = st.columns([3, 1])
                with sc1:
                    smile_expiry = st.selectbox(
                        "Expiry",
                        expirations,
                        index=default_idx,
                        format_func=_expiry_label,
                        key="smile_expiry_select",
                    )
                with sc2:
                    load_smile = st.button("Load smile", type="secondary", key="load_smile_btn")

                if load_smile:
                    st.session_state.skip_portfolio_once = True
                    smile_status = st.empty()
                    smile_progress = st.empty()
                    smile_df = pd.DataFrame()
                    smile_rows: list[dict] = []
                    progress_bar = None

                    try:
                        for event in iter_fetch_vol_smile(
                            app, scan_ticker, smile_expiry, stock_price=spot,
                        ):
                            if event["type"] == "meta":
                                smile_status.info(
                                    f"Fetching IV for **{scan_ticker}** — "
                                    f"**{event['total']}** contracts "
                                    f"({event['strikes']} strikes × calls & puts)…"
                                )
                                progress_bar = smile_progress.progress(
                                    0.0, text="Starting vol smile…",
                                )
                            elif event["type"] == "progress" and progress_bar is not None:
                                pct = event["checked"] / event["total"]
                                progress_bar.progress(
                                    pct,
                                    text=(
                                        f"{event['side']} strike {event['strike']} "
                                        f"({event['checked']}/{event['total']})"
                                    ),
                                )
                            elif event["type"] == "point":
                                smile_rows.append(event["row"])
                                smile_df = pd.DataFrame(smile_rows).sort_values(
                                    ["right", "strike"],
                                )
                            elif event["type"] == "error":
                                st.error(event["message"])
                            elif event["type"] == "done":
                                smile_df = event["df"]
                    except Exception as e:
                        st.error(f"Volatility smile failed: {e}")
                        smile_df = pd.DataFrame()

                    smile_progress.empty()
                    if not smile_df.empty:
                        smile_status.success(
                            f"Vol smile ready — **{len(smile_df)}** strikes with IV"
                        )
                    elif smile_df is not None:
                        smile_status.warning(
                            "No IV data returned. Retry during market hours."
                        )

                    st.session_state["scan_results"]["smile_df"] = smile_df
                    st.session_state["scan_results"]["smile_expiry"] = smile_expiry
                    if "smile_cache" not in st.session_state:
                        st.session_state.smile_cache = {}
                    st.session_state.smile_cache[f"{scan_ticker}:{smile_expiry}"] = smile_df
                    st.rerun()

                smile_cache_key = f"{scan_ticker}:{smile_expiry}"
                smile_df = st.session_state.get("smile_cache", {}).get(smile_cache_key)
                if smile_df is None:
                    smile_df = scan_results.get("smile_df")
                cached_smile_exp = scan_results.get("smile_expiry")
                if smile_df is not None and not smile_df.empty and cached_smile_exp == smile_expiry:
                    exp_label = _expiry_label(smile_expiry)
                    smile_chart = smile_df.copy()
                    smile_chart["strike"] = pd.to_numeric(smile_chart["strike"], errors="coerce")
                    smile_chart["iv_pct"] = pd.to_numeric(smile_chart["iv_pct"], errors="coerce")

                    fig_smile = px.line(
                        smile_chart,
                        x="strike",
                        y="iv_pct",
                        color="right",
                        markers=True,
                        hover_data=["dte", "moneyness", "otm_pct", "mark"],
                        title=f"{scan_ticker} vol smile — {exp_label}",
                        labels={"strike": "Strike", "iv_pct": "Implied Volatility (%)", "right": "Type"},
                        color_discrete_map={"Call": "#2563eb", "Put": "#dc2626"},
                    )
                    fig_smile.update_traces(line=dict(width=2), marker=dict(size=9))
                    fig_smile.add_vline(
                        x=spot,
                        line_dash="dash",
                        line_color="gray",
                        annotation_text="Spot",
                    )
                    st.plotly_chart(fig_smile, use_container_width=True)
                    call_n = int((smile_chart["right"] == "Call").sum())
                    put_n = int((smile_chart["right"] == "Put").sum())
                    st.caption(
                        f"{call_n} call + {put_n} put strikes with IV · spot = {spot:,.2f}"
                    )
                    if put_n == 0 and call_n > 0:
                        st.caption(
                            "No put IV returned — common outside HK market hours or without "
                            "OPRA/SEHK options data. Retry during the session or check IB market-data subscriptions."
                        )
                    elif call_n == 0 and put_n > 0:
                        st.caption("No call IV returned for this expiry.")
                elif load_smile:
                    st.warning(
                        "No IV data returned for this expiry. "
                        "Retry during market hours or pick a different expiry."
                    )
                elif smile_df is not None and cached_smile_exp != smile_expiry:
                    st.info("Expiry changed — click **Load smile** to refresh the chart.")

# ===================== PORTFOLIO =====================
with tab_portfolio:
    st.subheader("IBKR Portfolio Dashboard")

    skip_portfolio = st.session_state.pop("skip_portfolio_once", False)
    df = pd.DataFrame()

    try:
        if skip_portfolio:
            st.caption("Skipped portfolio refresh (vol smile fetch in progress or just completed).")
            df = portfolio_to_dataframe(app)
            if df.empty:
                with st.spinner("Loading portfolio..."):
                    update_portfolio(app, config.IB_ACCOUNT)
                df = portfolio_to_dataframe(app)
        else:
            with st.spinner("Loading portfolio..."):
                update_portfolio(app, config.IB_ACCOUNT)
            df = portfolio_to_dataframe(app)
    except (TimeoutError, ConnectionError, RuntimeError) as e:
        st.error(f"Could not load portfolio: {e}")
        st.info(
            "Check that TWS or IB Gateway is running, API connections are enabled "
            f"(port {config.IB_PORT}), and no other app is using client ID {config.IB_CLIENT_ID}."
        )
        st.stop()

    if df.empty:
        st.warning("No positions found. Ensure TWS/Gateway is running and connected.")
        st.stop()

    # Add computed columns
    df["profit_pct"] = df.apply(
        lambda r: option_profit_pct(r.to_dict()) if r["secType"] == "OPT" else None,
        axis=1,
    )

    # Coverage for stocks
    stock_symbols = df.loc[df["secType"] == "STK", "symbol"].unique()
    coverage_map = {sym: get_call_coverage(sym, app) for sym in stock_symbols}
    df["call_coverage_pct"] = df["symbol"].map(coverage_map)

    # Filter
    symbols = sorted(df["symbol"].unique())
    selected_symbol = st.selectbox("Filter by Symbol:", ["All"] + symbols)

    display_df = df if selected_symbol == "All" else df[df["symbol"] == selected_symbol]

    # Summary metrics
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Total Positions", len(df))
    col2.metric("Unrealized P&L", f"${df['unrealizedPNL'].sum():,.2f}")
    col3.metric("Options", len(df[df["secType"] == "OPT"]))
    col4.metric("Stocks", len(df[df["secType"] == "STK"]))

    st.subheader("Positions")
    show_cols = [
        "symbol", "secType", "position", "marketPrice", "marketValue",
        "avgCost", "unrealizedPNL", "profit_pct", "call_coverage_pct",
        "expiry", "strike", "right", "delta", "theta",
    ]
    available_cols = [c for c in show_cols if c in display_df.columns]
    st.dataframe(display_df[available_cols], use_container_width=True)

    # Alerts
    st.subheader("Alerts")
    alerts = []
    for _, row in df[df["secType"] == "OPT"].iterrows():
        pct = option_profit_pct(row.to_dict())
        if pct >= config.PROFIT_TAKE_PCT:
            alerts.append(f"**{row['symbol']}** option at **{pct:.1f}%** profit — eligible to close")

    for sym in stock_symbols:
        cov = coverage_map.get(sym, 0)
        if cov < config.MIN_COVERAGE_PCT:
            alerts.append(f"**{sym}** only **{cov:.0f}%** covered by calls — eligible for covered call")

    if alerts:
        for a in alerts:
            st.warning(a)
    else:
        st.success("No action alerts.")

    # Persist prices, PnL, and option greeks every N minutes (not every page refresh)
    if maybe_save_position_snapshots(app, config.IB_ACCOUNT, refresh=False):
        st.caption(
            f"Saved position snapshot to `{config.POSITION_SNAPSHOTS_CSV}` "
            f"(every {config.POSITION_SNAPSHOT_INTERVAL_MINUTES} min)."
        )

    # PnL history from pnl_log.csv
    pnl_df = load_pnl_log()
    if not pnl_df.empty:
        st.subheader("PnL Log")
        st.caption(f"Stored at `{config.PNL_LOG}` — load with `pd.read_csv(...)` for analysis")

        col_a, col_b = st.columns(2)
        with col_a:
            event_filter = st.multiselect(
                "Filter by event type:",
                sorted(pnl_df["event_type"].unique()),
                default=sorted(pnl_df["event_type"].unique()),
            )
        with col_b:
            show_dry_run = st.checkbox("Include dry run entries", value=True)

        filtered = pnl_df[pnl_df["event_type"].isin(event_filter)]
        if not show_dry_run:
            filtered = filtered[~filtered["dry_run"].astype(bool)]

        st.dataframe(filtered.sort_values("timestamp", ascending=False).head(100), use_container_width=True)

        snapshots = filtered[filtered["event_type"] == "POSITION_SNAPSHOT"]
        if not snapshots.empty:
            fig_pnl = px.line(
                snapshots,
                x="timestamp",
                y="pnl",
                color="symbol",
                title="Unrealized P&L Over Time (from pnl_log.csv)",
                labels={"timestamp": "Timestamp", "pnl": "PnL ($)"},
            )
            st.plotly_chart(fig_pnl, use_container_width=True)

    # Position snapshot history
    snap_df = load_position_snapshots()
    if not snap_df.empty:
        st.subheader("Position Snapshot History")
        st.caption(f"Stored every {config.POSITION_SNAPSHOT_INTERVAL_MINUTES} min at `{config.POSITION_SNAPSHOTS_CSV}`")
        latest_ts = snap_df["timestamp"].max()
        latest = snap_df[snap_df["timestamp"] == latest_ts].copy()
        snap_cols = [
            "symbol", "secType", "position", "marketPrice", "unrealizedPNL",
            "pnl_pct", "delta", "theta", "gamma", "vega", "impliedVol",
        ]
        show_snap = [c for c in snap_cols if c in latest.columns]
        st.dataframe(latest[show_snap], use_container_width=True, hide_index=True)

        fig_price = px.line(
            snap_df,
            x="timestamp",
            y="marketPrice",
            color="symbol",
            line_dash="secType",
            title="Position Prices Over Time",
            labels={"timestamp": "Time", "marketPrice": "Market Price"},
        )
        st.plotly_chart(fig_price, use_container_width=True)

    # Greeks summary (live from current portfolio)
    st.subheader("Summary by Symbol (live)")
    greeks_df = (
        df.groupby("symbol")
        .agg({"unrealizedPNL": "sum", "delta": "sum", "theta": "sum", "gamma": "sum", "vega": "sum"})
        .reset_index()
    )
    greeks_df.columns = ["symbol", "Total Unrealized P&L", "Total Delta", "Total Theta", "Total Gamma", "Total Vega"]
    st.dataframe(greeks_df, use_container_width=True)

    if os.path.isfile(config.GREEKS_CSV):
        st.subheader("Greeks Summary History")
        hist = pd.read_csv(config.GREEKS_CSV)
        if not hist.empty and "Timestamp" in hist.columns:
            hist["Timestamp"] = pd.to_datetime(hist["Timestamp"])
            fig = px.line(
                hist,
                x="Timestamp",
                y="Total Unrealized P&L",
                color="symbol",
                title="Total Unrealized P&L by Symbol",
                labels={"Timestamp": "Timestamp", "Total Unrealized P&L": "Total Unrealized P&L"},
            )
            st.plotly_chart(fig, use_container_width=True)

    # Actions log
    if os.path.isfile(config.ACTIONS_LOG):
        st.subheader("Recent Bot Actions")
        actions = pd.read_csv(config.ACTIONS_LOG).tail(20)
        st.dataframe(actions, use_container_width=True)

    if auto_refresh:
        time.sleep(30)
        st.rerun()
