import csv
from datetime import datetime
from io import StringIO

import plotly.graph_objects as go
import streamlit as st

from .daily_market import DAILY_MARKET_PATH

BUY_COLOR = "#47CEB1"
SELL_COLOR = "#F47F82"
OI_COLOR = "#FFC66E"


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
    st.caption(f"币安 U 本位合约 · {first['date_utc']} 至 {latest['date_utc']} · {len(rows)} 根已收盘日 K · UTC")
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
    st.plotly_chart(daily_figure(displayed), width="stretch", config={"displaylogo": False, "scrollZoom": True})

    missing = sum(not row["oi_time_utc"] for row in rows)
    early = sum(bool(row["oi_time_utc"]) and not row["oi_time_utc"].endswith("T23:55:00+00:00") for row in rows)
    if missing or early:
        st.caption(f"OI 覆盖 · {missing} 天缺失，{early} 天最后一条快照早于 23:55 UTC。")
    st.caption("柱状图按 ETH 数量显示主动买入和主动卖出。OI 取每个 UTC 日内最后一条有效快照。")
