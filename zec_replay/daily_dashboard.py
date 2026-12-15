import csv
from datetime import UTC, date, datetime, timedelta
from io import StringIO

import plotly.graph_objects as go
import streamlit as st

from .config import DISPLAY_ZONE
from .daily_market import DAILY_MARKET_PATH
from .klines_2026 import INTERVAL_MS, KLINES_DB_PATH, query_klines

BUY_COLOR = "#47CEB1"
SELL_COLOR = "#F47F82"
OI_COLOR = "#FFC66E"


def _parse_selected_x(event) -> list[str]:
    if not event or not getattr(event, "selection", None):
        return []
    points = event.selection.get("points") if isinstance(event.selection, dict) else getattr(event.selection, "points", None)
    if not points:
        return []
    values = []
    for point in points:
        x_val = point.get("x") if isinstance(point, dict) else getattr(point, "x", None)
        if x_val is not None:
            values.append(str(x_val))
    return values


def _selected_day_from_event(event, valid_days: set[str]) -> date | None:
    for raw in reversed(_parse_selected_x(event)):
        day_str = raw[:10]
        if day_str in valid_days:
            try:
                return date.fromisoformat(day_str)
            except ValueError:
                continue
    return None


def _selected_hour_from_event(event, valid_hours_ms: set[int]) -> int | None:
    hour_ms = INTERVAL_MS["1h"]
    for raw in reversed(_parse_selected_x(event)):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            ms = int(dt.timestamp() * 1000) // hour_ms * hour_ms
            if ms in valid_hours_ms:
                return ms
        except ValueError:
            continue
    return None


def daily_figure(rows: list[dict[str, str]]) -> go.Figure:
    days = [row["date_utc"] for row in rows]
    figure = go.Figure()
    figure.add_trace(go.Candlestick(
        x=days, open=[float(row["open"]) for row in rows], high=[float(row["high"]) for row in rows],
        low=[float(row["low"]) for row in rows], close=[float(row["close"]) for row in rows],
        increasing_line_color=BUY_COLOR, decreasing_line_color=SELL_COLOR, showlegend=False,
        name="日 K", hovertext=[
            f"{row['date_utc']} UTC<br>开 {float(row['open']):,.2f}　高 {float(row['high']):,.2f}<br>"
            f"低 {float(row['low']):,.2f}　收 {float(row['close']):,.2f} USDT" for row in rows
        ], hoverinfo="text",
    ))
    for field, label, color in (("taker_buy_eth", "主动买入", BUY_COLOR), ("taker_sell_eth", "主动卖出", SELL_COLOR)):
        figure.add_trace(go.Bar(
            x=days, y=[float(row[field]) for row in rows], name=label, marker_color=color,
            yaxis="y2", hovertemplate="%{y:,.3f} ETH",
        ))
    figure.add_trace(go.Scatter(
        x=days, y=[float(row["open_interest_eth"]) if row["open_interest_eth"] else None for row in rows],
        mode="lines", yaxis="y3", name="日末 OI", connectgaps=False, showlegend=False,
        line=dict(color=OI_COLOR, width=2), customdata=[
            [float(row["open_interest_usdt"]) if row["open_interest_usdt"] else None,
             datetime.fromisoformat(row["oi_time_utc"]).strftime("%H:%M") if row["oi_time_utc"] else None]
            for row in rows
        ], hovertemplate="%{y:,.3f} ETH<br>%{customdata[0]:,.2f} USDT<br>快照 %{customdata[1]} UTC<extra></extra>",
    ))
    figure.update_layout(
        height=725, margin=dict(l=10, r=16, t=44, b=28),
        hovermode="x unified", hoversubplots="axis", barmode="stack", bargap=0.26,
        clickmode="event+select",
        hoverlabel=dict(namelength=-1),
        legend=dict(orientation="h", traceorder="normal", x=1, xanchor="right", y=1.075),
        yaxis=dict(domain=[0.52, 1], title="USDT"),
        yaxis2=dict(domain=[0.25, 0.46], title="ETH", rangemode="tozero"),
        yaxis3=dict(domain=[0, 0.19], title="ETH"),
    )
    for label, top in (("价格", 1), ("主动成交量", 0.46), ("未平仓量（OI）", 0.19)):
        figure.add_annotation(xref="paper", yref="paper", x=0, xanchor="left", y=top, yanchor="bottom",
                              yshift=5, text=label, showarrow=False, font_size=14)
    figure.update_xaxes(anchor="y3", type="date", tickformat="%m-%d", hoverformat="%Y-%m-%d", showgrid=False,
                        showspikes=True, spikemode="across", spikesnap="cursor", spikedash="dot",
                        spikecolor="#7890A3", spikethickness=1, rangeslider_visible=False)
    figure.update_yaxes(side="right", tickformat="~s", gridcolor="rgba(132, 163, 188, 0.16)", zeroline=False)
    return figure


def drilldown_figure(
    bars: list[dict],
    highlight_start: datetime,
    highlight_end: datetime,
    highlight_label: str,
    *,
    tickformat: str,
    hoverformat: str,
    height: int = 500,
) -> go.Figure:
    times = [datetime.fromtimestamp(bar["open_time_ms"] / 1000, UTC).replace(tzinfo=None) for bar in bars]
    hovertext = []
    for bar in bars:
        utc_dt = datetime.fromtimestamp(bar["open_time_ms"] / 1000, UTC)
        bjt_dt = utc_dt.astimezone(DISPLAY_ZONE)
        o, h, l, c = bar["open"], bar["high"], bar["low"], bar["close"]
        chg = (c - o) / o * 100 if o else 0.0
        amp = (h - l) / o * 100 if o else 0.0
        hovertext.append(
            f"{utc_dt:%Y-%m-%d %H:%M} UTC ({bjt_dt:%m-%d %H:%M} 北京)<br>"
            f"开 {o:,.2f}　高 {h:,.2f}<br>低 {l:,.2f}　收 {c:,.2f} USDT<br>"
            f"涨跌 {chg:+.2f}%　振幅 {amp:.2f}%"
        )

    figure = go.Figure()
    figure.add_trace(go.Candlestick(
        x=times,
        open=[bar["open"] for bar in bars],
        high=[bar["high"] for bar in bars],
        low=[bar["low"] for bar in bars],
        close=[bar["close"] for bar in bars],
        increasing_line_color=BUY_COLOR,
        decreasing_line_color=SELL_COLOR,
        showlegend=False,
        name="K 线",
        hovertext=hovertext,
        hoverinfo="text",
    ))
    for field, label, color in (("taker_buy_eth", "主动买入", BUY_COLOR), ("taker_sell_eth", "主动卖出", SELL_COLOR)):
        figure.add_trace(go.Bar(
            x=times,
            y=[bar[field] for bar in bars],
            name=label,
            marker_color=color,
            yaxis="y2",
            hovertemplate="%{y:,.3f} ETH",
        ))

    figure.add_vrect(
        x0=highlight_start.replace(tzinfo=None),
        x1=highlight_end.replace(tzinfo=None),
        fillcolor="rgba(109, 146, 178, 0.14)",
        line_width=1,
        line_dash="dot",
        line_color="rgba(120, 144, 163, 0.65)",
        layer="below",
        annotation_text=highlight_label,
        annotation_position="top left",
    )

    figure.update_layout(
        height=height,
        margin=dict(l=10, r=16, t=38, b=28),
        hovermode="x unified",
        hoversubplots="axis",
        barmode="stack",
        bargap=0.22,
        clickmode="event+select",
        hoverlabel=dict(namelength=-1),
        legend=dict(orientation="h", traceorder="normal", x=1, xanchor="right", y=1.08),
        yaxis=dict(domain=[0.36, 1], title="USDT"),
        yaxis2=dict(domain=[0, 0.28], title="ETH", rangemode="tozero"),
    )
    for label, top in (("价格", 1), ("主动成交量", 0.28)):
        figure.add_annotation(xref="paper", yref="paper", x=0, xanchor="left", y=top, yanchor="bottom",
                              yshift=4, text=label, showarrow=False, font_size=13)
    figure.update_xaxes(
        anchor="y2", type="date", tickformat=tickformat, hoverformat=hoverformat, showgrid=False,
        showspikes=True, spikemode="across", spikesnap="cursor", spikedash="dot",
        spikecolor="#7890A3", spikethickness=1, rangeslider_visible=False,
    )
    figure.update_yaxes(side="right", tickformat="~s", gridcolor="rgba(132, 163, 188, 0.16)", zeroline=False)
    return figure


def _show_hourly_and_minute_drilldown(selected_day: date) -> None:
    st.divider()
    center_start = datetime(selected_day.year, selected_day.month, selected_day.day, tzinfo=UTC)
    center_end = center_start + timedelta(days=1)
    window_start = center_start - timedelta(days=1)
    window_end = center_end + timedelta(days=1)

    st.subheader(f"1 小时 K 线 · {(selected_day - timedelta(days=1)).isoformat()} 至 {(selected_day + timedelta(days=1)).isoformat()}（UTC）")
    if not KLINES_DB_PATH.is_file():
        st.info("本地 2026 1h/1m K 线数据库尚未下载，请先运行 `uv run -m zec_replay.klines_2026`。")
        return

    hour_bars = query_klines("1h", int(window_start.timestamp() * 1000), int(window_end.timestamp() * 1000))
    if not hour_bars:
        st.info(f"{selected_day.isoformat()} 附近暂无本地 1h K 线数据（当前本地缓存覆盖 2025-12-31 UTC 至今）。")
        return

    center_hours = [b for b in hour_bars if int(center_start.timestamp() * 1000) <= b["open_time_ms"] < int(center_end.timestamp() * 1000)]
    st.caption(
        f"共 {len(hour_bars)} 根 1h K 线（中间高亮区为选中日 {selected_day.isoformat()} 的 {len(center_hours)} 根；"
        f"对应北京时间 {center_start.astimezone(DISPLAY_ZONE):%m-%d %H:%M} 至 {center_end.astimezone(DISPLAY_ZONE):%m-%d %H:%M}）。点击任意一根 1h K 线查看前后共 3 小时 1 分钟 K 线。"
    )
    hour_fig = drilldown_figure(
        hour_bars, center_start, center_end, f"选中日 {selected_day.isoformat()} (24h)",
        tickformat="%m-%d\n%H:%M", hoverformat="%Y-%m-%d %H:%M", height=480,
    )
    hour_event = st.plotly_chart(
        hour_fig,
        width="stretch",
        config={"displaylogo": False, "scrollZoom": True},
        key=f"daily_1h_chart_{selected_day.isoformat()}",
        on_select="rerun",
        selection_mode="points",
    )

    valid_hours_ms = {bar["open_time_ms"] for bar in hour_bars}
    selected_hour_ms = _selected_hour_from_event(hour_event, valid_hours_ms)
    if selected_hour_ms is None:
        return

    h_center_start = datetime.fromtimestamp(selected_hour_ms / 1000, UTC)
    h_center_end = h_center_start + timedelta(hours=1)
    h_window_start = h_center_start - timedelta(hours=1)
    h_window_end = h_center_end + timedelta(hours=1)

    st.divider()
    st.subheader(
        f"1 分钟 K 线 · {h_window_start:%Y-%m-%d %H:%M} 至 {h_window_end:%H:%M} UTC"
        f"（北京时间 {h_window_start.astimezone(DISPLAY_ZONE):%m-%d %H:%M}–{h_window_end.astimezone(DISPLAY_ZONE):%H:%M}）"
    )
    minute_bars = query_klines("1m", int(h_window_start.timestamp() * 1000), int(h_window_end.timestamp() * 1000))
    if not minute_bars:
        st.info("该 3 小时窗口暂无本地 1m K 线数据。")
        return

    st.caption(f"共 {len(minute_bars)} 根 1m K 线（中间高亮区为选中小时 {h_center_start:%H:%M}–{h_center_end:%H:%M} UTC）。")
    minute_fig = drilldown_figure(
        minute_bars, h_center_start, h_center_end, f"选中小时 {h_center_start:%H:%M} UTC (60m)",
        tickformat="%H:%M", hoverformat="%Y-%m-%d %H:%M", height=460,
    )
    st.plotly_chart(
        minute_fig,
        width="stretch",
        config={"displaylogo": False, "scrollZoom": True},
        key=f"daily_1m_chart_{selected_hour_ms}",
    )


def show_daily_market() -> None:
    st.subheader("ETHUSDT 永续 · 日线")
    try:
        content = DAILY_MARKET_PATH.read_bytes()
    except OSError:
        st.info("本地日线数据尚未下载。")
        st.code("uv run -m zec_replay.daily_market", language="powershell")
        return

    rows = list(csv.DictReader(StringIO(content.decode("utf-8-sig"))))
    if not rows:
        st.error("日线 CSV 没有数据。")
        return

    first, latest = rows[0], rows[-1]
    st.caption(f"币安 U 本位合约 · {first['date_utc']} 至 {latest['date_utc']} · {len(rows)} 根已收盘日 K · UTC · 点击任意日 K 可下钻 1 小时 / 1 分钟图")
    close = float(latest["close"])
    change = close / float(rows[-2]["close"]) - 1 if len(rows) > 1 else None
    oi = latest["open_interest_eth"]
    with st.container(horizontal=True, horizontal_alignment="distribute", gap="medium"):
        st.metric("收盘价（USDT）", f"{close:,.2f}", f"{change:+.2%}" if change is not None else None, width="content")
        st.metric("主动买入（ETH）", f"{float(latest['taker_buy_eth']):,.0f}", width="content")
        st.metric("主动卖出（ETH）", f"{float(latest['taker_sell_eth']):,.0f}", width="content")
        st.metric("日末 OI（ETH）", f"{float(oi):,.0f}" if oi else "—", width="content")

    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="bottom"):
        ranges = {"30 天": 30, "90 天": 90, "半年": 183, "一年": 365}
        selected = st.segmented_control("图表区间", list(ranges), default="一年", selection_mode="single")
        st.download_button("下载 CSV", data=content, file_name=DAILY_MARKET_PATH.name, mime="text/csv",
                           on_click="ignore")
    displayed = rows[-ranges[selected or "一年"]:]
    daily_event = st.plotly_chart(
        daily_figure(displayed),
        width="stretch",
        config={"displaylogo": False, "scrollZoom": True},
        key="daily_market_chart",
        on_select="rerun",
        selection_mode="points",
    )

    missing = sum(not row["oi_time_utc"] for row in rows)
    early = sum(bool(row["oi_time_utc"]) and not row["oi_time_utc"].endswith("T23:55:00+00:00") for row in rows)
    if missing or early:
        st.caption(f"OI 覆盖 · {missing} 天缺失，{early} 天最后一条快照早于 23:55 UTC。")
    st.caption("柱状图按 ETH 数量显示主动买入和主动卖出。OI 取每个 UTC 日内最后一条有效快照。")

    valid_days = {row["date_utc"] for row in displayed}
    selected_day = _selected_day_from_event(daily_event, valid_days)
    if selected_day is not None:
        _show_hourly_and_minute_drilldown(selected_day)
