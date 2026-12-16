"""日 K → 小时 K → 分钟 K 多级下钻回看页面（含成交量、1m 脉冲与对应时段新闻情报）。"""

from __future__ import annotations

import csv
import json
from datetime import UTC, date, datetime, timedelta

import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from zec_replay.daily_market import DAILY_MARKET_PATH
from zec_replay.klines_2026 import KLINES_DB_PATH, query_klines

from .config import DISPLAY_ZONE, PULSE_THRESHOLD, SYMBOL
from .exchange import ExchangeApiError, fetch_klines
from .storage import list_recent_order_books, list_recent_runs, query_ws_klines_1m

UP_COLOR = "#47CEB1"
DOWN_COLOR = "#F47F82"
PULSE_COLOR = "#FFC66E"
HOUR_MS = 3_600_000
DAY_MS = 86_400_000


def _to_bj(dt: datetime) -> datetime:
    return dt.astimezone(DISPLAY_ZONE).replace(tzinfo=None)


def _fmt_bj(iso_or_dt: str | datetime | None) -> str:
    if not iso_or_dt:
        return "—"
    dt = datetime.fromisoformat(iso_or_dt) if isinstance(iso_or_dt, str) else iso_or_dt
    return _to_bj(dt).strftime("%Y-%m-%d %H:%M")


def _extract_selected_x(event) -> list[str]:
    if not event or not getattr(event, "selection", None):
        return []
    points = (
        event.selection.get("points")
        if isinstance(event.selection, dict)
        else getattr(event.selection, "points", None)
    )
    if not points:
        return []
    out = []
    for pt in points:
        x_val = pt.get("x") if isinstance(pt, dict) else getattr(pt, "x", None)
        if x_val is not None:
            out.append(str(x_val))
    return out


@st.cache_data(ttl=300, show_spinner=False)
def load_daily_rows(days: int = 180) -> tuple[list[dict], str]:
    """优先从币安拉取近 N 天日 K（含交易量/主买卖），失败时降级本地 CSV。"""
    now_utc = datetime.now(UTC)
    end_ms = int((now_utc + timedelta(days=1)).timestamp() * 1000)
    start_ms = int((now_utc - timedelta(days=days)).timestamp() * 1000)
    try:
        rows = fetch_klines("1d", start_ms, end_ms, symbol=SYMBOL)
        if rows:
            out = []
            for r in rows:
                d_str = datetime.fromtimestamp(r["open_time_ms"] / 1000, tz=UTC).strftime("%Y-%m-%d")
                out.append(
                    {
                        "date": d_str,
                        "open_time_ms": r["open_time_ms"],
                        "open": r["open"],
                        "high": r["high"],
                        "low": r["low"],
                        "close": r["close"],
                        "volume_eth": r["volume_eth"],
                        "volume_usdt": r["volume_usdt"],
                        "taker_buy_eth": r["taker_buy_eth"],
                        "taker_sell_eth": r["taker_sell_eth"],
                    }
                )
            return out, "币安实时日 K（5分钟缓存）"
    except ExchangeApiError:
        pass

    # 降级读取本地 ETHUSDT_1d_market.csv
    if DAILY_MARKET_PATH.is_file():
        with DAILY_MARKET_PATH.open("r", encoding="utf-8") as f:
            raw_rows = list(csv.DictReader(f))
        out = []
        for r in raw_rows[-days:]:
            d_str = r["date_utc"]
            ot = int(datetime.fromisoformat(f"{d_str}T00:00:00+00:00").timestamp() * 1000)
            buy_e = float(r.get("taker_buy_eth") or 0)
            sell_e = float(r.get("taker_sell_eth") or 0)
            o, c = float(r["open"]), float(r["close"])
            out.append(
                {
                    "date": d_str,
                    "open_time_ms": ot,
                    "open": o,
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": c,
                    "volume_eth": buy_e + sell_e,
                    "volume_usdt": (buy_e + sell_e) * c,
                    "taker_buy_eth": buy_e,
                    "taker_sell_eth": sell_e,
                }
            )
        return out, "本地历史日 K 缓存（REST 暂不可用）"
    return [], "无日 K 数据"


@st.cache_data(ttl=60, show_spinner=False)
def load_day_1h_rows(day_str: str) -> list[dict]:
    """按北京时间日期加载前一天、当天、后一天共 3 天（72 根）1h K 线（合并本地 2026 历史库 + 币安 REST）。"""
    day_bj_start = datetime.fromisoformat(f"{day_str}T00:00:00").replace(tzinfo=DISPLAY_ZONE)
    start_ms = int((day_bj_start - timedelta(days=1)).astimezone(UTC).timestamp() * 1000)
    end_ms = int((day_bj_start + timedelta(days=2)).astimezone(UTC).timestamp() * 1000)
    now_ms = int(datetime.now(UTC).timestamp() * 1000) + HOUR_MS
    effective_end_ms = min(end_ms, now_ms)

    by_ot: dict[int, dict] = {}
    if KLINES_DB_PATH.is_file():
        for r in query_klines("1h", start_ms, effective_end_ms, KLINES_DB_PATH):
            by_ot[int(r["open_time_ms"])] = r

    expected_bars = max(1, (effective_end_ms - start_ms) // HOUR_MS)
    if len(by_ot) < expected_bars:
        try:
            for r in fetch_klines("1h", start_ms, effective_end_ms, symbol=SYMBOL):
                by_ot[int(r["open_time_ms"])] = r
        except ExchangeApiError:
            pass

    return [by_ot[k] for k in sorted(by_ot)]


@st.cache_data(ttl=60, show_spinner=False)
def load_hour_1m_rows(hour_open_ms: int) -> tuple[list[dict], str]:
    """加载选中小时的前1小时 + 当小时 + 后1小时共 3 小时（180 根）1m K 线。"""
    start_ms = hour_open_ms - HOUR_MS
    end_ms = hour_open_ms + 2 * HOUR_MS
    now_ms = int(datetime.now(UTC).timestamp() * 1000) + 60_000
    effective_end_ms = min(end_ms, now_ms)
    expected_bars = max(1, (effective_end_ms - start_ms) // 60_000)

    by_ot: dict[int, dict] = {}
    sources: list[str] = []

    ws_rows = query_ws_klines_1m(start_ms, effective_end_ms)
    if ws_rows:
        for r in ws_rows:
            by_ot[int(r["open_time_ms"])] = r
        sources.append("本地 WS")

    if len(by_ot) < expected_bars - 5 and KLINES_DB_PATH.is_file():
        hist_rows = query_klines("1m", start_ms, effective_end_ms, KLINES_DB_PATH)
        if hist_rows:
            for r in hist_rows:
                by_ot.setdefault(int(r["open_time_ms"]), r)
            sources.append("2026 历史库")

    if len(by_ot) < expected_bars - 5:
        try:
            rest_rows = fetch_klines("1m", start_ms, effective_end_ms, symbol=SYMBOL)
            if rest_rows:
                for r in rest_rows:
                    by_ot.setdefault(int(r["open_time_ms"]), r)
                sources.append("币安 REST")
        except ExchangeApiError:
            pass

    ordered = [by_ot[k] for k in sorted(by_ot)]
    if ordered:
        return ordered, " + ".join(sources) if sources else "本地缓存"
    return [], "暂无该 3 小时窗口 1m 数据"


def _build_daily_figure(rows: list[dict], selected_day: str) -> go.Figure:
    xs = [r["date"] for r in rows]
    hover = [
        f"<b>{r['date']}</b><br>"
        f"开 {r['open']:,.2f} ｜ 高 {r['high']:,.2f}<br>"
        f"低 {r['low']:,.2f} ｜ 收 {r['close']:,.2f}<br>"
        f"涨跌 {(r['close'] - r['open']) / r['open'] * 100:+.2f}% ｜ 振幅 {(r['high'] - r['low']) / r['open'] * 100:.2f}%<br>"
        f"成交量 {r['volume_eth']:,.0f} ETH ({r['volume_usdt']/1e8:.2f} 亿U)"
        for r in rows
    ]
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.04, row_heights=[0.72, 0.28])
    fig.add_trace(
        go.Candlestick(
            x=xs,
            open=[r["open"] for r in rows],
            high=[r["high"] for r in rows],
            low=[r["low"] for r in rows],
            close=[r["close"] for r in rows],
            increasing_line_color=UP_COLOR,
            decreasing_line_color=DOWN_COLOR,
            hovertext=hover,
            hoverinfo="text",
            name="日 K",
            showlegend=False,
        ),
        row=1,
        col=1,
    )
    # 交易量：主动买 vs 主动卖（ETH）
    fig.add_trace(
        go.Bar(
            x=xs,
            y=[r["taker_buy_eth"] for r in rows],
            marker_color=UP_COLOR,
            name="主动买 (ETH)",
            hovertemplate="%{x}<br>主动买 %{y:,.0f} ETH<extra></extra>",
        ),
        row=2,
        col=1,
    )
    fig.add_trace(
        go.Bar(
            x=xs,
            y=[r["taker_sell_eth"] for r in rows],
            marker_color=DOWN_COLOR,
            name="主动卖 (ETH)",
            hovertemplate="%{x}<br>主动卖 %{y:,.0f} ETH<extra></extra>",
        ),
        row=2,
        col=1,
    )
    # 全高度透明点击热区：鼠标点击价格区任意高度（实体/影线/空白）都能 100% 命中该日
    y_min = min(r["low"] for r in rows) * 0.96
    y_max = max(r["high"] for r in rows) * 1.04
    fig.add_trace(
        go.Bar(
            x=xs,
            y=[y_max - y_min] * len(xs),
            base=[y_min] * len(xs),
            marker_color="rgba(255, 198, 110, 0.001)",
            marker_line_width=0,
            hoverinfo="skip",
            showlegend=False,
        ),
        row=1,
        col=1,
    )
    if selected_day in xs:
        fig.add_vline(x=selected_day, line_dash="dash", line_color=PULSE_COLOR, line_width=1.6)

    fig.update_layout(
        height=430,
        barmode="stack",
        clickmode="event+select",
        margin=dict(l=10, r=18, t=34, b=24),
        hovermode="x unified",
        xaxis_rangeslider_visible=False,
        xaxis2_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
    )
    fig.update_xaxes(
        showspikes=True,
        spikemode="across",
        spikesnap="cursor",
        spikedash="dash",
        spikecolor=PULSE_COLOR,
        spikethickness=1.2,
    )
    fig.update_yaxes(side="right", title_text="价格 (USDT)", range=[y_min, y_max], row=1, col=1)
    fig.update_yaxes(side="right", title_text="成交量 (ETH)", row=2, col=1)
    return fig


def _build_1h_drill_figure(rows: list[dict], selected_day: str, selected_hour_ms: int | None) -> go.Figure:
    xs = [_to_bj(datetime.fromtimestamp(r["open_time_ms"] / 1000, tz=UTC)).strftime("%Y-%m-%d %H:%M") for r in rows]
    hover = [
        f"<b>{x} (北京)</b><br>"
        f"开 {r['open']:,.2f} ｜ 高 {r['high']:,.2f} ｜ 低 {r['low']:,.2f} ｜ 收 {r['close']:,.2f}<br>"
        f"涨跌 {(r['close'] - r['open']) / r['open'] * 100:+.2f}% ｜ 振幅 {(r['high'] - r['low']) / r['open'] * 100:.2f}%<br>"
        f"成交额 {r['volume_usdt']/1e6:.1f}M U (买 {r['taker_buy_usdt']/1e6:.1f}M / 卖 {r['taker_sell_usdt']/1e6:.1f}M)"
        for r, x in zip(rows, xs)
    ]
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.05, row_heights=[0.74, 0.26])
    fig.add_trace(
        go.Candlestick(
            x=xs,
            open=[r["open"] for r in rows],
            high=[r["high"] for r in rows],
            low=[r["low"] for r in rows],
            close=[r["close"] for r in rows],
            increasing_line_color=UP_COLOR,
            decreasing_line_color=DOWN_COLOR,
            hovertext=hover,
            hoverinfo="text",
            showlegend=False,
        ),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Bar(x=xs, y=[r["taker_buy_usdt"] / 1e6 for r in rows], marker_color=UP_COLOR, name="主动买 (M U)"),
        row=2,
        col=1,
    )
    fig.add_trace(
        go.Bar(x=xs, y=[-r["taker_sell_usdt"] / 1e6 for r in rows], marker_color=DOWN_COLOR, name="主动卖 (M U)"),
        row=2,
        col=1,
    )
    # 全高度透明点击热区：鼠标点击价格区任意高度都能 100% 命中该小时
    y_min = min(r["low"] for r in rows) * 0.992
    y_max = max(r["high"] for r in rows) * 1.008
    fig.add_trace(
        go.Bar(
            x=xs,
            y=[y_max - y_min] * len(xs),
            base=[y_min] * len(xs),
            marker_color="rgba(255, 198, 110, 0.001)",
            marker_line_width=0,
            hoverinfo="skip",
            showlegend=False,
        ),
        row=1,
        col=1,
    )
    # 高亮选中当天区间
    day_xs = [x for x in xs if x.startswith(selected_day)]
    if day_xs:
        fig.add_vrect(
            x0=day_xs[0],
            x1=day_xs[-1],
            fillcolor="rgba(179, 136, 255, 0.10)",
            line_width=0,
            annotation_text=f"选中日 {selected_day}",
            annotation_position="top left",
            annotation_font=dict(size=11, color="#B388FF"),
            row=1,
            col=1,
        )
    if selected_hour_ms is not None:
        sel_x = _to_bj(datetime.fromtimestamp(selected_hour_ms / 1000, tz=UTC)).strftime("%Y-%m-%d %H:%M")
        if sel_x in xs:
            fig.add_vline(x=sel_x, line_dash="dash", line_color=PULSE_COLOR, line_width=1.6)

    fig.update_layout(
        height=390,
        barmode="relative",
        clickmode="event+select",
        margin=dict(l=10, r=18, t=34, b=24),
        hovermode="x unified",
        xaxis_rangeslider_visible=False,
        xaxis2_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
    )
    fig.update_xaxes(
        showspikes=True,
        spikemode="across",
        spikesnap="cursor",
        spikedash="dash",
        spikecolor=PULSE_COLOR,
        spikethickness=1.2,
    )
    fig.update_yaxes(side="right", title_text="价格 (USDT)", range=[y_min, y_max], row=1, col=1)
    fig.update_yaxes(side="right", title_text="主买/卖 (M U)", row=2, col=1)
    return fig


def _build_1m_drill_figure(
    rows: list[dict],
    selected_hour_ms: int,
    selected_min_ms: int | None = None,
) -> tuple[go.Figure, int]:
    xs = [_to_bj(datetime.fromtimestamp(r["open_time_ms"] / 1000, tz=UTC)).strftime("%m-%d %H:%M") for r in rows]
    pxs, pys, ptxt = [], [], []
    hover = []
    for r, x in zip(rows, xs):
        body = (r["close"] - r["open"]) / r["open"] * 100.0 if r["open"] else 0.0
        amp = (r["high"] - r["low"]) / r["open"] * 100.0 if r["open"] else 0.0
        is_p = abs(body) >= PULSE_THRESHOLD * 100.0
        if is_p:
            pxs.append(x)
            pys.append(r["high"] if body > 0 else r["low"])
            ptxt.append(f"{body:+.2f}%")
        hover.append(
            f"<b>{x}</b>{' ⚡1m脉冲' if is_p else ''}<br>"
            f"开 {r['open']:,.2f} ｜ 高 {r['high']:,.2f} ｜ 低 {r['low']:,.2f} ｜ 收 {r['close']:,.2f}<br>"
            f"实体 {body:+.3f}% ｜ 振幅 {amp:.3f}%<br>"
            f"成交额 {r['volume_usdt']/1e6:.2f}M U"
        )
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.05, row_heights=[0.74, 0.26])
    fig.add_trace(
        go.Candlestick(
            x=xs,
            open=[r["open"] for r in rows],
            high=[r["high"] for r in rows],
            low=[r["low"] for r in rows],
            close=[r["close"] for r in rows],
            increasing_line_color=UP_COLOR,
            decreasing_line_color=DOWN_COLOR,
            hovertext=hover,
            hoverinfo="text",
            showlegend=False,
        ),
        row=1,
        col=1,
    )
    if pxs:
        fig.add_trace(
            go.Scatter(
                x=pxs,
                y=pys,
                mode="markers+text",
                marker=dict(symbol="star", size=11, color=PULSE_COLOR),
                text=ptxt,
                textposition="top center",
                textfont=dict(size=10, color=PULSE_COLOR),
                name="1m 脉冲 (|实体|≥0.5%)",
                hoverinfo="skip",
            ),
            row=1,
            col=1,
        )
    fig.add_trace(
        go.Bar(x=xs, y=[r["taker_buy_usdt"] / 1e6 for r in rows], marker_color=UP_COLOR, name="主动买 (M U)"),
        row=2,
        col=1,
    )
    fig.add_trace(
        go.Bar(x=xs, y=[-r["taker_sell_usdt"] / 1e6 for r in rows], marker_color=DOWN_COLOR, name="主动卖 (M U)"),
        row=2,
        col=1,
    )
    # 全高度透明点击热区：鼠标点击价格区任意位置都能 100% 命中该分钟
    y_min = min(r["low"] for r in rows) * 0.9985
    y_max = max(r["high"] for r in rows) * 1.0015
    fig.add_trace(
        go.Bar(
            x=xs,
            y=[y_max - y_min] * len(xs),
            base=[y_min] * len(xs),
            marker_color="rgba(255, 198, 110, 0.001)",
            marker_line_width=0,
            hoverinfo="skip",
            showlegend=False,
        ),
        row=1,
        col=1,
    )
    # 高亮选中当小时区间
    sel_hour_xs = [
        x for r, x in zip(rows, xs)
        if selected_hour_ms <= int(r["open_time_ms"]) < selected_hour_ms + HOUR_MS
    ]
    if sel_hour_xs:
        fig.add_vrect(
            x0=sel_hour_xs[0],
            x1=sel_hour_xs[-1],
            fillcolor="rgba(179, 136, 255, 0.12)",
            line_width=0,
            annotation_text="选中小时",
            annotation_position="top left",
            annotation_font=dict(size=11, color="#B388FF"),
            row=1,
            col=1,
        )
    if selected_min_ms is not None:
        sel_m_x = _to_bj(datetime.fromtimestamp(selected_min_ms / 1000, tz=UTC)).strftime("%m-%d %H:%M")
        if sel_m_x in xs:
            fig.add_vline(x=sel_m_x, line_dash="dash", line_color=PULSE_COLOR, line_width=1.6)
    fig.update_layout(
        height=780,
        barmode="relative",
        clickmode="event+select",
        margin=dict(l=10, r=18, t=34, b=24),
        hovermode="x unified",
        xaxis_rangeslider_visible=False,
        xaxis2_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
    )
    fig.update_xaxes(
        showspikes=True,
        spikemode="across",
        spikesnap="cursor",
        spikedash="dash",
        spikecolor=PULSE_COLOR,
        spikethickness=1.2,
    )
    fig.update_yaxes(side="right", title_text="价格 (USDT)", range=[y_min, y_max], row=1, col=1)
    fig.update_yaxes(side="right", title_text="主买/卖 (M U)", row=2, col=1)
    return fig, len(pxs)


def _render_selected_1m_detail(rows: list[dict], selected_min_ms: int) -> None:
    idx = next((i for i, r in enumerate(rows) if int(r["open_time_ms"]) == selected_min_ms), None)
    if idx is None:
        return
    r = rows[idx]
    dt_utc = datetime.fromtimestamp(int(r["open_time_ms"]) / 1000, tz=UTC)
    bj_str = _to_bj(dt_utc).strftime("%Y-%m-%d %H:%M")
    utc_str = dt_utc.strftime("%Y-%m-%d %H:%M")

    o, h, l, c = r["open"], r["high"], r["low"], r["close"]
    body_diff = c - o
    body_pct = (body_diff / o * 100.0) if o else 0.0
    amp_diff = h - l
    amp_pct = (amp_diff / o * 100.0) if o else 0.0
    is_pulse = abs(body_pct) >= PULSE_THRESHOLD * 100.0

    vol_u = r["volume_usdt"]
    vol_e = r["volume_eth"]
    buy_u = r["taker_buy_usdt"]
    sell_u = r["taker_sell_usdt"]
    net_u = buy_u - sell_u
    buy_ratio = (buy_u / vol_u * 100.0) if vol_u > 0 else 50.0

    upper_wick = h - max(o, c)
    lower_wick = min(o, c) - l

    with st.container(border=True):
        pulse_badge = "⚡ 触发 1m 脉冲 (|实体| ≥ 0.5%)" if is_pulse else "常态分钟线 (|实体| < 0.5%)"
        st.markdown(f"#### 🔎 选中分 K 详情 · `{bj_str}`（北京） / `{utc_str}` UTC · {pulse_badge}")

        m1, m2, m3, m4, m5, m6 = st.columns(6)
        m1.metric("开盘 → 收盘", f"{o:.2f} → {c:.2f}", f"最高 {h:.2f} / 最低 {l:.2f}", delta_color="off")
        m2.metric("实体涨跌", f"{body_pct:+.3f}%", f"{body_diff:+.2f} USDT", delta_color="off")
        m3.metric("全振幅", f"{amp_pct:.3f}%", f"{amp_diff:.2f} U (上影 {upper_wick:.2f} / 下影 {lower_wick:.2f})", delta_color="off")
        m4.metric("成交额", f"{vol_u / 1e6:.2f}M U", f"{vol_e:,.1f} ETH", delta_color="off")
        m5.metric("主动买 / 主动卖", f"{buy_u / 1e6:.2f}M / {sell_u / 1e6:.2f}M", f"主买占比 {buy_ratio:.1f}%", delta_color="off")
        m6.metric("主动净流入", f"{net_u / 1e6:+.2f}M U", "买盘主导" if net_u >= 0 else "卖盘主导", delta_color="off")

        # 后续 +5m / +15m / +30m / +60m 走势速览
        horizons = []
        for step in (5, 15, 30, 60):
            if idx + step < len(rows):
                fut_c = rows[idx + step]["close"]
                chg = (fut_c - c) / c * 100.0 if c else 0.0
                horizons.append(f"+{step}m: `{fut_c:.2f}` ({chg:+.2f}%)")
        if horizons:
            st.caption("该分钟收盘后后续走势：" + " ｜ ".join(horizons))


@st.dialog("📰 新闻详情")
def _show_news_detail_dialog(entry: dict) -> None:
    st.markdown(f"### {entry['title']}")
    meta = []
    if entry.get("source"):
        meta.append(entry["source"])
    if entry.get("category"):
        meta.append(entry["category"])
    if entry.get("status"):
        meta.append(entry["status"])
    if entry.get("relevance"):
        meta.append(f"ETH关联: {entry['relevance']}")
    if entry.get("time_str"):
        meta.append(entry["time_str"])
    if meta:
        st.caption(" · ".join(meta))

    if entry.get("core"):
        st.info(entry["core"])
    if entry.get("why_eth"):
        st.markdown(f"**与 ETH 关系**：{entry['why_eth']}")
    if entry.get("event_time_zh"):
        st.markdown(f"**事件时间**：{entry['event_time_zh']}")
    if entry.get("follow_up"):
        st.markdown(f"**待核实/后续关注**：{entry['follow_up']}")
    if entry.get("summary") and entry["summary"] != entry.get("core"):
        st.markdown("**新闻摘录**")
        st.write(entry["summary"])
    if entry.get("links"):
        st.markdown("**原始出处**")
        for label, url in entry["links"]:
            st.markdown(f"- [{label}]({url})")


def _collect_news_entries(news: dict) -> list[dict]:
    """统一整理为「标题 + AI 核心描述 + 弹窗详情」列表（优先 AI 事件，其次翻译/原始新闻卡片）。"""
    analysis = news.get("analysis") if isinstance(news.get("analysis"), dict) else {}
    cards_map = analysis.get("cards") if isinstance(analysis.get("cards"), dict) else {}
    items = news.get("items") or []
    by_id = {it.get("id"): it for it in items if isinstance(it, dict)}

    entries: list[dict] = []
    used_ids: set[str] = set()

    for idx, ev in enumerate(analysis.get("events") or []):
        sids = [sid for sid in (ev.get("source_ids") or []) if sid in by_id]
        used_ids.update(sids)
        links = []
        time_str = ""
        source_names = []
        for sid in sids:
            raw = by_id[sid]
            card = cards_map.get(sid) or {}
            links.append((card.get("title") or raw.get("title") or sid, raw.get("url", "")))
            if not time_str:
                time_str = _fmt_bj(raw.get("published") or raw.get("seen"))
            if raw.get("source") and raw["source"] not in source_names:
                source_names.append(raw["source"])
        entries.append(
            {
                "key": f"ev_{idx}",
                "title": ev.get("title") or "未命名事件",
                "core": ev.get("fact") or "",
                "why_eth": ev.get("why_eth") or "",
                "event_time_zh": ev.get("event_time_zh") or "",
                "follow_up": ev.get("follow_up") or "",
                "status": ev.get("status") or "",
                "relevance": ev.get("relevance") or "",
                "source": " / ".join(source_names) or "AI 综合",
                "category": "AI 归纳事件",
                "time_str": time_str,
                "summary": "",
                "links": links,
            }
        )

    for idx, it in enumerate(items):
        iid = it.get("id")
        if iid in used_ids:
            continue
        card = cards_map.get(iid) or {}
        title = card.get("title") or it.get("title") or "未命名新闻"
        summary = card.get("summary") or it.get("summary") or ""
        entries.append(
            {
                "key": f"item_{idx}_{iid}",
                "title": title,
                "core": summary[:110] + ("…" if len(summary) > 110 else "") if summary else "暂无摘录，点击查看来源链接。",
                "why_eth": "",
                "event_time_zh": "",
                "follow_up": "",
                "status": "",
                "relevance": "",
                "source": it.get("source") or "",
                "category": it.get("category") or "",
                "time_str": _fmt_bj(it.get("published") or it.get("seen")),
                "summary": summary,
                "links": [(title, it.get("url", ""))] if it.get("url") else [],
            }
        )
    return entries


def _render_matched_news(runs: list[dict], day_str: str, hour_open_ms: int | None, books: list[dict]) -> None:
    st.markdown("### 📰 该时段落盘新闻与评估记录")
    day_runs = []
    hour_run = None
    for r in runs:
        try:
            cutoff_dt = datetime.fromisoformat(r["cutoff_utc"])
        except ValueError:
            continue
        sig_dt = cutoff_dt - timedelta(hours=1)
        if _to_bj(sig_dt).strftime("%Y-%m-%d") == day_str or _to_bj(cutoff_dt).strftime("%Y-%m-%d") == day_str:
            day_runs.append(r)
        if hour_open_ms is not None and int(sig_dt.timestamp() * 1000) == hour_open_ms:
            hour_run = r

    target_run = hour_run or (day_runs[0] if day_runs else None)

    # 与左侧 3 天小时 K 线图保持同一高度的滚动容器
    with st.container(height=420, border=True):
        if not target_run:
            st.caption(f"日期 `{day_str}` 暂无本地整点评估与新闻存档（系统从启动后开始逐小时留存新闻与评估记录）。")
            return

        if hour_run:
            st.caption(
                f"命中当前小时 · 动作 `{hour_run['action']}` · 1m最大实体 `{hour_run['max_1m_body_pct']:.2f}%` · {hour_run['filter_note']}"
            )
        else:
            st.caption(f"当日共 {len(day_runs)} 条整点评估，展示 {_fmt_bj(target_run['cutoff_utc'])} 快照：")

        news = target_run.get("news")
        if not news or not news.get("enabled"):
            st.caption("该条记录无新闻数据。")
        else:
            if news.get("pending_fomc"):
                st.warning("⚠️ 当时处于 FOMC 利率决议窗口（待确认）")

            analysis = news.get("analysis")
            if isinstance(analysis, dict) and analysis.get("summary"):
                st.info(f"**AI 总览**：{analysis['summary']}")

            entries = _collect_news_entries(news)
            if not entries:
                st.caption("该小时窗口内无重点新闻条目。")
            else:
                for entry in entries:
                    with st.container(border=True):
                        c_txt, c_btn = st.columns([4.2, 1.0], vertical_alignment="center")
                        tag = f"`{entry['relevance']}` " if entry.get("relevance") else ""
                        c_txt.markdown(f"**{entry['title']}** {tag}")
                        if entry.get("core"):
                            c_txt.caption(entry["core"])
                        if c_btn.button("详情", key=f"news_pop_{target_run['cutoff_utc']}_{entry['key']}", width="stretch"):
                            _show_news_detail_dialog(entry)

        # 若该小时有整点盘口快照，附在滚动框底部
        if hour_open_ms is not None:
            target_cutoff_ms = hour_open_ms + HOUR_MS
            for b in books:
                if not b.get("cutoff_utc"):
                    continue
                try:
                    if int(datetime.fromisoformat(b["cutoff_utc"]).timestamp() * 1000) == target_cutoff_ms:
                        mb = json.loads(b["snapshot_json"])
                        st.caption(
                            f"🧱 该整点盘口：买一/卖一 `{mb['best_bid']:.2f}/{mb['best_ask']:.2f}` · "
                            f"20档买 `{mb['bid_depth_usdt']/1e6:.2f}M` / 卖 `{mb['ask_depth_usdt']/1e6:.2f}M` · "
                            f"失衡 `{mb['depth_imbalance']*100:+.1f}%`"
                        )
                        break
                except ValueError:
                    continue


def show_history_replay() -> None:
    st.subheader("📅 价格与新闻多级回看（点击日 K → 看小时 → 看分钟）")
    daily_rows, daily_source = load_daily_rows(days=180)
    if not daily_rows:
        st.warning("暂无日 K 数据，请检查网络或本地历史数据。")
        return

    valid_days = [r["date"] for r in daily_rows]
    if st.session_state.get("replay_day") not in valid_days:
        st.session_state["replay_day"] = valid_days[-1]

    # 1. 日 K 图（含交易量，纯鼠标点击选择）
    st.caption(
        f"数据源：{daily_source}（近 {len(daily_rows)} 天）｜ 当前选中日：**{st.session_state['replay_day']}** "
        "｜ 直接在下方价格或买卖量区域点击任意一天即可切换"
    )

    day_event = st.plotly_chart(
        _build_daily_figure(daily_rows, st.session_state["replay_day"]),
        width="stretch",
        on_select="rerun",
        selection_mode="points",
        key="daily_kline_chart",
    )
    for raw_x in reversed(_extract_selected_x(day_event)):
        cand = raw_x[:10]
        if cand in valid_days and cand != st.session_state["replay_day"]:
            st.session_state["replay_day"] = cand
            st.session_state.pop("replay_hour_ms", None)
            st.rerun()

    sel_day = st.session_state["replay_day"]
    st.divider()

    # 2. 小时 K 下钻 + 当日新闻
    h_rows = load_day_1h_rows(sel_day)
    if not h_rows:
        st.info(f"`{sel_day}` 暂无 1h K 线数据。")
        return

    valid_hours = [int(r["open_time_ms"]) for r in h_rows]
    # 默认选中「选中当天」的最后一根小时线
    day_hours = [
        ms for ms in valid_hours
        if _to_bj(datetime.fromtimestamp(ms / 1000, tz=UTC)).strftime("%Y-%m-%d") == sel_day
    ]
    if st.session_state.get("replay_hour_ms") not in valid_hours:
        st.session_state["replay_hour_ms"] = day_hours[-1] if day_hours else valid_hours[-1]

    # 2. 左右两列：左=3天小时K，右=与左侧等高的新闻卡片列表（点击弹窗看详情）
    h_col, news_col = st.columns([1.65, 1.0], gap="large")
    with h_col:
        sel_h_label = _to_bj(datetime.fromtimestamp(st.session_state["replay_hour_ms"] / 1000, tz=UTC)).strftime("%Y-%m-%d %H:00")
        st.markdown(f"### ⏱ {sel_day} 前后 3 天小时 K 线（当前选中：`{sel_h_label}`）")
        st.caption("直接在下方价格或买卖量区域点击任意一根小时 K 线，即可下钻前后 3 小时分钟图")

        hour_event = st.plotly_chart(
            _build_1h_drill_figure(h_rows, sel_day, st.session_state["replay_hour_ms"]),
            width="stretch",
            on_select="rerun",
            selection_mode="points",
            key="hourly_drill_chart",
        )
        for raw_x in reversed(_extract_selected_x(hour_event)):
            try:
                dt_bj = datetime.strptime(raw_x[:16], "%Y-%m-%d %H:%M").replace(tzinfo=DISPLAY_ZONE)
                ms = int(dt_bj.astimezone(UTC).timestamp() * 1000) // HOUR_MS * HOUR_MS
                if ms in valid_hours and ms != st.session_state["replay_hour_ms"]:
                    st.session_state["replay_hour_ms"] = ms
                    st.rerun()
            except ValueError:
                continue

    with news_col:
        runs = list_recent_runs(limit=500)
        books = list_recent_order_books(limit=200)
        _render_matched_news(runs, sel_day, st.session_state.get("replay_hour_ms"), books)

    st.divider()

    # 3. 分钟 K 下钻（占满全宽，前后共 3 小时，支持点击单根分 K 看详情）
    sel_h_ms = st.session_state["replay_hour_ms"]
    sel_h_bj = _to_bj(datetime.fromtimestamp(sel_h_ms / 1000, tz=UTC)).strftime("%Y-%m-%d %H:00")
    m1_rows, m1_src = load_hour_1m_rows(sel_h_ms)
    st.markdown(f"### 🔬 {sel_h_bj} 前后 3 小时分钟 K 线（1m 下钻 · {m1_src}）")
    if m1_rows:
        valid_mins = [int(r["open_time_ms"]) for r in m1_rows]
        if st.session_state.get("replay_min_ms") not in valid_mins:
            # 默认选中本窗口内 1m 实体变动最大的一根（最值得关注）
            max_bar = max(m1_rows, key=lambda r: abs(r["close"] - r["open"]) / r["open"] if r["open"] else 0.0)
            st.session_state["replay_min_ms"] = int(max_bar["open_time_ms"])

        fig_1m, pulse_cnt = _build_1m_drill_figure(m1_rows, sel_h_ms, st.session_state["replay_min_ms"])
        st.caption(
            f"共 {len(m1_rows)} 根 1m K 线（前1h / 选中1h / 后1h）｜ 捕捉到 {pulse_cnt} 根 |实体| ≥ 0.5% 的脉冲分钟线 "
            "｜ 点击任意一根分 K 可在下方查看详细数据"
        )
        m1_event = st.plotly_chart(
            fig_1m,
            width="stretch",
            on_select="rerun",
            selection_mode="points",
            key="minute_drill_chart",
        )
        label_to_ms = {
            _to_bj(datetime.fromtimestamp(int(r["open_time_ms"]) / 1000, tz=UTC)).strftime("%m-%d %H:%M"): int(r["open_time_ms"])
            for r in m1_rows
        }
        for raw_x in reversed(_extract_selected_x(m1_event)):
            cand_ms = label_to_ms.get(raw_x.strip())
            if cand_ms is not None and cand_ms != st.session_state["replay_min_ms"]:
                st.session_state["replay_min_ms"] = cand_ms
                st.rerun()

        _render_selected_1m_detail(m1_rows, st.session_state["replay_min_ms"])
    else:
        st.info(f"{sel_h_bj} 暂无 1m K 线数据。")
