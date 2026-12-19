"""ETH 1m 脉冲质检实盘/模拟监控看板（含完整新闻情报模块）。

启动方式：
    uv run python -m eth_pulse_live dashboard
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from eth_pulse_live.config import (
    DISPLAY_ZONE,
    LEVERAGE,
    LIGHT_QUANTITY,
    MARGIN_TYPE,
    NORMAL_QUANTITY,
    PULSE_THRESHOLD,
    SYMBOL,
    load_config,
)
from eth_pulse_live.engine import latest_closed_hour, run_once
from eth_pulse_live.exchange import (
    BinanceFuturesClient,
    ExchangeApiError,
    fetch_closed_1h_candles,
    fetch_hour_1m_candles,
    read_server_time,
)
from eth_pulse_live.history_view import show_history_replay
from eth_pulse_live.order_book import fetch_order_book_snapshot
from eth_pulse_live.storage import (
    get_dry_cash,
    get_state,
    is_paused,
    list_recent_order_books,
    list_recent_orders,
    list_recent_runs,
    load_active_position,
    load_ws_latest_book,
    query_ws_klines_1m,
    set_paused,
)
from eth_pulse_live.ws_feed import fetch_one_ws_depth20

UP_COLOR = "#47CEB1"
DOWN_COLOR = "#F47F82"
PULSE_COLOR = "#FFC66E"
INVALIDATION_COLOR = "#B388FF"


def _to_local(dt: datetime) -> datetime:
    return dt.astimezone(DISPLAY_ZONE).replace(tzinfo=None)


def _fmt_bj(iso_or_dt: str | datetime | None) -> str:
    if not iso_or_dt:
        return "—"
    dt = datetime.fromisoformat(iso_or_dt) if isinstance(iso_or_dt, str) else iso_or_dt
    return _to_local(dt).strftime("%Y-%m-%d %H:%M")


def _fmt_bj_sec(iso_or_dt: str | datetime | None) -> str:
    if not iso_or_dt:
        return "—"
    dt = datetime.fromisoformat(iso_or_dt) if isinstance(iso_or_dt, str) else iso_or_dt
    return _to_local(dt).strftime("%Y-%m-%d %H:%M:%S")


def _build_live_1h_chart(candles, active_pos, orders: list[dict]) -> go.Figure:
    view = candles[-72:]
    xs = [_to_local(c.open_time) for c in view]
    fig = go.Figure(
        go.Candlestick(
            x=xs,
            open=[c.open for c in view],
            high=[c.high for c in view],
            low=[c.low for c in view],
            close=[c.close for c in view],
            increasing_line_color=UP_COLOR,
            decreasing_line_color=DOWN_COLOR,
            name="1h K 线",
            showlegend=False,
        )
    )
    if active_pos is not None:
        fig.add_hline(
            y=active_pos.invalidation,
            line_dash="dash",
            line_color=INVALIDATION_COLOR,
            annotation_text=f"失效位 {active_pos.invalidation:,.2f}",
            annotation_position="top right",
            annotation_font=dict(color=INVALIDATION_COLOR, size=11),
        )
        fig.add_hline(
            y=active_pos.entry_price,
            line_dash="dot",
            line_color=UP_COLOR if active_pos.side == "LONG" else DOWN_COLOR,
            annotation_text=f"开仓 {active_pos.entry_price:,.2f}",
            annotation_position="bottom right",
        )

    min_t = view[0].open_time
    for od in orders:
        try:
            ot = datetime.fromisoformat(od["cutoff_utc"])
        except ValueError:
            continue
        if ot < min_t:
            continue
        act = od["action"]
        sym = "triangle-up" if act == "开多" else ("triangle-down" if act == "开空" else "x")
        col = UP_COLOR if act == "开多" else (DOWN_COLOR if act == "开空" else PULSE_COLOR)
        fig.add_trace(
            go.Scatter(
                x=[_to_local(ot)],
                y=[od["price"]],
                mode="markers",
                marker=dict(symbol=sym, size=12, color=col, line=dict(width=1.2, color="#FFF")),
                name=f"{act} {od['price']:.2f}",
                hovertemplate=f"{act} {od['quantity']} ETH @ {od['price']:.2f}<br>{od['reason']}<extra></extra>",
                showlegend=False,
            )
        )

    fig.update_layout(
        height=430,
        margin=dict(l=10, r=16, t=24, b=24),
        hovermode="x unified",
        xaxis_rangeslider_visible=False,
        yaxis=dict(side="right", title="价格 (USDT)"),
    )
    return fig


def _build_last_hour_1m_chart(rows_1m: list[dict]) -> go.Figure:
    xs = [_to_local(datetime.fromtimestamp(r["open_time_ms"] / 1000, tz=UTC)) for r in rows_1m]
    pulse_xs, pulse_ys, pulse_txt = [], [], []
    for r, x in zip(rows_1m, xs):
        body = (r["close"] - r["open"]) / r["open"] * 100.0 if r["open"] else 0.0
        if abs(body) >= PULSE_THRESHOLD * 100.0:
            pulse_xs.append(x)
            pulse_ys.append(r["high"] if body > 0 else r["low"])
            pulse_txt.append(f"{body:+.2f}%")

    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.05, row_heights=[0.74, 0.26])
    fig.add_trace(
        go.Candlestick(
            x=xs,
            open=[r["open"] for r in rows_1m],
            high=[r["high"] for r in rows_1m],
            low=[r["low"] for r in rows_1m],
            close=[r["close"] for r in rows_1m],
            increasing_line_color=UP_COLOR,
            decreasing_line_color=DOWN_COLOR,
            showlegend=False,
        ),
        row=1,
        col=1,
    )
    if pulse_xs:
        fig.add_trace(
            go.Scatter(
                x=pulse_xs,
                y=pulse_ys,
                mode="markers+text",
                marker=dict(symbol="star", size=11, color=PULSE_COLOR),
                text=pulse_txt,
                textposition="top center",
                textfont=dict(size=10, color=PULSE_COLOR),
                name="1m 脉冲 (≥0.5%)",
            ),
            row=1,
            col=1,
        )
    fig.add_trace(
        go.Bar(x=xs, y=[r["taker_buy_usdt"] / 1e6 for r in rows_1m], marker_color=UP_COLOR, name="主动买(M)"),
        row=2,
        col=1,
    )
    fig.add_trace(
        go.Bar(x=xs, y=[-r["taker_sell_usdt"] / 1e6 for r in rows_1m], marker_color=DOWN_COLOR, name="主动卖(M)"),
        row=2,
        col=1,
    )
    fig.update_layout(
        height=360,
        barmode="relative",
        margin=dict(l=10, r=16, t=34, b=24),
        hovermode="x unified",
        xaxis_rangeslider_visible=False,
        xaxis2_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
    )
    fig.update_yaxes(side="right", title_text="价格", row=1, col=1)
    fig.update_yaxes(side="right", title_text="主买/卖(M)", row=2, col=1)
    return fig


def _build_order_book_chart(book: dict) -> go.Figure:
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    # 从高价到低价排列：上方卖盘，下方买盘
    ask_rows = list(reversed(asks))
    bid_rows = list(bids)

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            y=[f"{r['price']:.2f}" for r in ask_rows],
            x=[r["usdt"] / 1e6 for r in ask_rows],
            orientation="h",
            marker_color=DOWN_COLOR,
            name="卖盘挂单 (M USDT)",
            customdata=[[r["qty"], r["cum_usdt"] / 1e6] for r in ask_rows],
            hovertemplate="卖价 %{y}<br>挂单 %{x:.3f}M USDT (%{customdata[0]:.2f} ETH)<br>累计 %{customdata[1]:.2f}M<extra></extra>",
        )
    )
    fig.add_trace(
        go.Bar(
            y=[f"{r['price']:.2f}" for r in bid_rows],
            x=[r["usdt"] / 1e6 for r in bid_rows],
            orientation="h",
            marker_color=UP_COLOR,
            name="买盘挂单 (M USDT)",
            customdata=[[r["qty"], r["cum_usdt"] / 1e6] for r in bid_rows],
            hovertemplate="买价 %{y}<br>挂单 %{x:.3f}M USDT (%{customdata[0]:.2f} ETH)<br>累计 %{customdata[1]:.2f}M<extra></extra>",
        )
    )
    fig.update_layout(
        height=420,
        margin=dict(l=10, r=16, t=34, b=24),
        barmode="overlay",
        yaxis=dict(categoryorder="array", categoryarray=[f"{r['price']:.2f}" for r in reversed(ask_rows + bid_rows)], title="价位 (USDT)"),
        xaxis=dict(title="单档金额 (M USDT)"),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
    )
    return fig


def _render_order_book_content(recent_books: list[dict]) -> None:
    book = None
    source_note = ""

    # 1. 优先读后台 WebSocket 采集线程实时写入的最新盘口（0 REST 权重）
    ws_cached = load_ws_latest_book()
    if ws_cached and ws_cached.get("timestamp_utc"):
        try:
            age = (datetime.now(UTC) - datetime.fromisoformat(ws_cached["timestamp_utc"])).total_seconds()
            if age <= 30:
                book = ws_cached
                source_note = f"WebSocket 实时流 · {_fmt_bj_sec(book['timestamp_utc'])}（北京时间，0 REST 权重）"
        except ValueError:
            pass

    # 2. 若后台采集未运行，直接单次通过 WebSocket 抓一帧 20 档盘口（同样 0 REST 权重）
    if book is None:
        import asyncio
        try:
            book = asyncio.run(fetch_one_ws_depth20(symbol=SYMBOL, timeout=8.0))
            source_note = f"WebSocket 即时快照 · {_fmt_bj_sec(book['timestamp_utc'])}（北京时间，0 REST 权重）"
        except Exception as ws_exc:  # noqa: BLE001
            # 3. WebSocket 失败再降级 REST，最后降级本地历史快照
            try:
                book = fetch_order_book_snapshot(SYMBOL, limit=20)
                source_note = f"REST 快照 · {_fmt_bj_sec(book['timestamp_utc'])}（WS 异常: {ws_exc}）"
            except Exception as rest_exc:  # noqa: BLE001
                if recent_books:
                    import json
                    try:
                        book = json.loads(recent_books[0]["snapshot_json"])
                        source_note = f"实时拉取失败，当前显示最近已存快照 · {_fmt_bj_sec(book['timestamp_utc'])}"
                    except ValueError:
                        book = None
                if book is None:
                    st.warning(f"暂无法获取实时盘口（WS: {ws_exc}；REST: {rest_exc}）")
                    return

    st.caption(source_note)
    ob1, ob2, ob3, ob4 = st.columns(4)
    ob1.metric(
        "买一 / 卖一",
        f"{book['best_bid']:.2f} / {book['best_ask']:.2f}",
        f"点差 {book['spread_usdt']:.2f} U ({book['spread_bps']:.2f} bps)",
        delta_color="off",
    )
    ob2.metric(
        "20 档买盘深度",
        f"{book['bid_depth_usdt'] / 1e6:.2f}M U",
        f"最大买墙 {book['top_bid_wall']['price']:.2f} ({book['top_bid_wall']['usdt']/1e6:.2f}M)",
        delta_color="off",
    )
    ob3.metric(
        "20 档卖盘深度",
        f"{book['ask_depth_usdt'] / 1e6:.2f}M U",
        f"最大卖墙 {book['top_ask_wall']['price']:.2f} ({book['top_ask_wall']['usdt']/1e6:.2f}M)",
        delta_color="off",
    )
    imb = book["depth_imbalance"] * 100.0
    imb_desc = "买盘占优" if imb > 5 else ("卖盘占优" if imb < -5 else "买卖均衡")
    ob4.metric("盘口失衡度", f"{imb:+.1f}%", imb_desc, delta_color="off")

    chart_col, table_col = st.columns([1.35, 1.0], gap="medium")
    with chart_col:
        st.plotly_chart(_build_order_book_chart(book), width="stretch", key="live_ob_chart")
    with table_col:
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        n = min(len(bids), len(asks))
        st.dataframe(
            [
                {
                    "档": i + 1,
                    "买价": round(bids[i]["price"], 2),
                    "买额(万U)": round(bids[i]["usdt"] / 1e4, 1),
                    "卖价": round(asks[i]["price"], 2),
                    "卖额(万U)": round(asks[i]["usdt"] / 1e4, 1),
                }
                for i in range(n)
            ],
            hide_index=True,
            height=420,
            width="stretch",
        )


@st.fragment(run_every=2)
def _live_order_book_fragment(recent_books: list[dict]) -> None:
    _render_order_book_content(recent_books)


def _render_order_book_section(recent_books: list[dict]) -> None:
    head_l, head_r = st.columns([3, 1], vertical_alignment="center")
    head_l.subheader("🧱 实时 20 档盘口深度与买卖墙（WebSocket 优先）")
    auto_refresh = head_r.toggle("动态自动刷新 (2秒)", value=True, key="ob_auto_refresh")
    if auto_refresh:
        _live_order_book_fragment(recent_books)
    else:
        _render_order_book_content(recent_books)


@st.cache_data(ttl=60, show_spinner=False)
def _cached_1h_candles():
    _, server_now = read_server_time()
    cutoff = latest_closed_hour(server_now)
    candles_1h = fetch_closed_1h_candles(cutoff, bars=120, symbol=SYMBOL)
    return cutoff, candles_1h


def _render_news_panel(news: dict | None) -> None:
    st.subheader("📰 新闻情报（美联储 + 币安广场）")
    if not news or not news.get("enabled"):
        st.caption("新闻模块未启用或尚无记录。")
        return

    sources = news.get("sources") or {}
    if sources:
        st.caption(" · ".join(f"{k}: {v}" for k, v in sources.items()))
    if news.get("pending_fomc"):
        st.warning("⚠️ 宏观高波动预警：当前处于 FOMC 利率决议公布窗口（待官方声明确认）！")
    if news.get("error"):
        st.caption(f"备注：{news['error']}")

    analysis = news.get("analysis")
    cards_map = (analysis.get("cards") or {}) if isinstance(analysis, dict) else {}

    if isinstance(analysis, dict):
        if analysis.get("summary"):
            st.info(f"**AI 新闻要点**：{analysis['summary']}")
        events = analysis.get("events") or []
        if events:
            for ev in events:
                with st.container(border=True):
                    st.markdown(f"**{ev.get('title', '')}**  `{ev.get('relevance', '')}` · `{ev.get('status', '')}`")
                    st.write(ev.get("fact", ""))
                    if ev.get("why_eth"):
                        st.caption(f"与 ETH 关系：{ev['why_eth']}")
                    if ev.get("event_time_zh"):
                        st.caption(f"事件时间：{ev['event_time_zh']}")

    items = news.get("items") or []
    if not items:
        st.caption("本小时窗口内暂无 ETH/加密/宏观重点新闻。")
        return

    with st.expander(f"查看原始新闻卡片（{len(items)} 条）", expanded=not bool(analysis)):
        for it in items:
            card = cards_map.get(it.get("id")) if isinstance(cards_map, dict) else None
            title = (card or {}).get("title") or it.get("title", "")
            summary = (card or {}).get("summary") or it.get("summary", "")
            pub = _fmt_bj(it.get("published") or it.get("seen"))
            st.markdown(f"- **[{it.get('source', '')} · {it.get('category', '')}]** [{title}]({it.get('url', '')}) `{pub}`")
            if summary:
                st.caption(summary[:220])


def main() -> None:
    st.set_page_config(page_title="ETH 1m 脉冲实盘监控", layout="wide")
    worker_info = get_state("worker_info") or {}
    cfg = load_config(mode_override=worker_info.get("mode"))
    paused = is_paused()
    active_pos = load_active_position(cfg.mode)
    runs = list_recent_runs(limit=72)
    orders = list_recent_orders(limit=100)
    recent_books = list_recent_order_books(limit=24)
    hb = get_state("last_heartbeat")
    acct_check = get_state("account_check") or {}

    mode_badge = "🔴 实盘 LIVE（真实下单）" if cfg.is_live else "🟢 模拟 DRY_RUN（不发真实订单）"
    st.title(f"ETH 1m 脉冲质检实盘监控 · {mode_badge}")
    if cfg.is_live and acct_check.get("ok") is False:
        st.error(f"币安实盘账户自检未通过（开仓前会重试校验）：{acct_check.get('error', '')}")
    st.caption(
        f"标的：`{SYMBOL}` ｜ 模式：`{'全仓 CROSSED' if MARGIN_TYPE == 'CROSSED' else MARGIN_TYPE}` · `{LEVERAGE}x` · 自动适配单向/双向持仓 "
        f"｜ 仓位：轻仓 `{LIGHT_QUANTITY} ETH` / 普通仓 `{NORMAL_QUANTITY} ETH` "
        f"｜ 白名单：横盘破位(有脉冲·日线非升)、两根强反弹(有脉冲·F2动态仓)、脉冲回踩确认(上小时阳脉冲·日线非跌)"
    )

    page = st.radio(
        "页面切换",
        ("⚡ 实时监控与盘口", "📅 价格与新闻回看（日K → 时K → 分K）"),
        horizontal=True,
        label_visibility="collapsed",
    )
    if page.startswith("📅"):
        show_history_replay()
        return

    # 操作栏
    b1, b2, b3, b4 = st.columns([1.3, 1.3, 1.3, 3.1])
    if b1.button("▶ 立即评估最新整点 (DRY_RUN)", width="stretch", type="primary"):
        dry_cfg = load_config(mode_override="DRY_RUN")
        with st.spinner("正在拉取最新 1h + 1m K 线与新闻并评估…"):
            try:
                res = run_once(dry_cfg, force=True)
                st.success(f"评估完成：动作 `{res.get('action')}` · 1m最大实体 `{res.get('max_1m_body_pct', 0):.2f}%`")
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"评估失败：{exc}")

    if b2.button("⏸ 暂停自动执行" if not paused else "▶ 恢复自动执行", width="stretch"):
        set_paused(not paused)
        st.rerun()

    if b3.button("🔄 刷新页面", width="stretch"):
        st.rerun()

    hb_text = f"最近心跳：{_fmt_bj(hb['time'])}（整点 {_fmt_bj(hb['cutoff'])}）" if hb else "尚未运行整点评估"
    ws_st = get_state("ws_status") or {}
    ws_text = "🟢 WS 已连 (1m+盘口)" if ws_st.get("connected") else "⚪ WS 未启动（启动 run 守护后常驻）"
    b4.caption(f"状态：{'⏸ 已暂停' if paused else '✅ 运行就绪'} ｜ {ws_text} ｜ {hb_text}")

    # 顶部指标卡
    c1, c2, c3, c4 = st.columns(4)
    if cfg.is_live and cfg.binance_api_key:
        try:
            client = BinanceFuturesClient(cfg.binance_api_key, cfg.binance_api_secret)
            bal = client.read_usdt_balance()
            c1.metric("币安 USDT 余额", f"{bal['wallet']:,.2f} U", f"可用 {bal['available']:,.2f} U", delta_color="off")
        except ExchangeApiError as exc:
            c1.metric("币安 USDT 余额", "读取失败", str(exc)[:30], delta_color="off")
    else:
        dry_cash = get_dry_cash()
        c1.metric("DRY_RUN 模拟现金", f"{dry_cash:,.2f} USDT", f"净变动 {dry_cash - 1000.0:+.2f} U", delta_color="off")

    if active_pos:
        side_cn = "持多" if active_pos.side == "LONG" else "持空"
        c2.metric("当前持仓", f"{side_cn} {active_pos.quantity} ETH", f"开仓 {active_pos.entry_price:,.2f} · 失效位 {active_pos.invalidation:,.2f}", delta_color="off")
    else:
        c2.metric("当前持仓", "空仓", "等待白名单信号", delta_color="off")

    latest = runs[0] if runs else None
    if latest:
        pulse_label = f"⚡ 有 ({latest['max_1m_body_pct']:.2f}%)" if latest["has_pulse"] else f"无 ({latest['max_1m_body_pct']:.2f}%)"
        c3.metric("最近整点 1m 脉冲", pulse_label, f"收盘 {latest['close_price']:,.2f}", delta_color="off")
        c4.metric("最近整点决策", latest["action"], _fmt_bj(latest["cutoff_utc"]), delta_color="off")
    else:
        c3.metric("最近整点 1m 脉冲", "—", "尚未评估", delta_color="off")
        c4.metric("最近整点决策", "—", "点击上方立即评估", delta_color="off")

    st.divider()

    # 主区：左图右新闻
    left_col, right_col = st.columns([1.65, 1.0], gap="large")
    with left_col:
        st.subheader("📈 实时 1h 结构（REST 缓存）与 1m 脉冲（WebSocket 优先）")
        cutoff = latest_closed_hour(datetime.now(UTC))
        try:
            cutoff, candles_1h = _cached_1h_candles()
            st.caption(f"1h K 线（近 72 小时，最新已收盘整点：{_fmt_bj(cutoff)} 北京时间，60秒缓存）")
            st.plotly_chart(_build_live_1h_chart(candles_1h, active_pos, orders), width="stretch")
        except ExchangeApiError as exc:
            st.warning(f"拉取 1h 行情失败（REST 限流或代理异常）：{exc}")

        # 1m 微观图优先读本地 WebSocket 实时落盘数据
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        ws_1m_rows = query_ws_klines_1m(now_ms - 90 * 60_000, now_ms + 60_000)
        if ws_1m_rows:
            st.caption(f"1m 微观图 · WebSocket 本地实时流（近 {len(ws_1m_rows)} 根，0 REST 权重）")
            st.plotly_chart(_build_last_hour_1m_chart(ws_1m_rows), width="stretch")
        else:
            try:
                rows_1m = fetch_hour_1m_candles(cutoff - timedelta(hours=1), symbol=SYMBOL)
                if rows_1m:
                    st.caption(f"最近信号小时 1m 微观图 · REST 补齐（{_fmt_bj(cutoff - timedelta(hours=1))} ~ {_fmt_bj(cutoff)}）")
                    st.plotly_chart(_build_last_hour_1m_chart(rows_1m), width="stretch")
            except ExchangeApiError:
                st.caption("本地尚无 WebSocket 1m 数据（启动 `run` 守护进程后自动持续录制）。")

    with right_col:
        _render_news_panel(latest.get("news") if latest else None)

    st.divider()
    _render_order_book_section(recent_books)

    st.divider()

    # 底部：评估记录、成交记录与历史盘口
    t1, t2, t3 = st.tabs(["🕒 最近每小时评估记录", "🧾 模拟/实盘成交明细", "🧱 历史整点盘口快照"])
    with t1:
        if runs:
            st.dataframe(
                [
                    {
                        "整点(北京)": _fmt_bj(r["cutoff_utc"]),
                        "模式": r["mode"],
                        "收盘价": round(r["close_price"], 2),
                        "日线方向": r.get("daily_direction") or "—",
                        "原始信号": r.get("raw_signal_reason") or "—",
                        "1m脉冲": "⚡有" if r["has_pulse"] else "无",
                        "最大1m实体%": round(r["max_1m_body_pct"], 2),
                        "最终动作": r["action"],
                        "判定说明": r["filter_note"],
                        "平仓说明": r.get("exit_note") or "—",
                    }
                    for r in runs
                ],
                hide_index=True,
                width="stretch",
            )
        else:
            st.caption("暂无评估记录。")

    with t2:
        if orders:
            st.dataframe(
                [
                    {
                        "整点(北京)": _fmt_bj(o["cutoff_utc"]),
                        "模式": o["mode"],
                        "动作": o["action"],
                        "数量(ETH)": o["quantity"],
                        "均价": round(o["price"], 2),
                        "手续费(U)": round(o["fee"], 3),
                        "净盈亏(U)": round(o["realized_pnl"], 2) if o["realized_pnl"] is not None else None,
                        "依据": o["reason"],
                        "状态": o["status"],
                        "单号": o["client_order_id"],
                    }
                    for o in orders
                ],
                hide_index=True,
                width="stretch",
            )
        else:
            st.caption("暂无成交记录。")

    with t3:
        if recent_books:
            st.dataframe(
                [
                    {
                        "时间(北京)": _fmt_bj(b["captured_at"]),
                        "买一": round(b["best_bid"], 2),
                        "卖一": round(b["best_ask"], 2),
                        "点差(bps)": round(b["spread_bps"], 2),
                        "20档买盘(M U)": round(b["bid_depth_usdt"] / 1e6, 2),
                        "20档卖盘(M U)": round(b["ask_depth_usdt"] / 1e6, 2),
                        "失衡度%": round(b["depth_imbalance"] * 100.0, 1),
                    }
                    for b in recent_books
                ],
                hide_index=True,
                width="stretch",
            )
        else:
            st.caption("暂无整点盘口快照记录。")


if __name__ == "__main__":
    main()
