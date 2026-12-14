import json
import sqlite3
from bisect import bisect_left
from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from time import monotonic, time_ns
from zoneinfo import ZoneInfo

import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

from eth_minute.candles import MINUTE_MS, utc_time
from eth_minute.order_book import MAX_GAP_MS, summarize
from eth_minute.storage import book_range, book_summary_rows, book_window, candle_window, database_path, open_database, second_trades
from eth_minute.trades import SECOND_MS

CHINA = ZoneInfo("Asia/Shanghai")
BUY = "#43cfad"
SELL = "#ff767d"
WINDOW = 60


def local_time(stamp: int) -> datetime:
    return utc_time(stamp).astimezone(CHINA)


def plot_time(stamp: int) -> datetime:
    return local_time(stamp).replace(tzinfo=None)


def display_time(stamp: int, pattern: str = "%H:%M:%S") -> str:
    return local_time(stamp).strftime(pattern)


def price_chart(rows: list[sqlite3.Row], *, live: bool) -> None:
    if not rows:
        st.info("等待第一份 K 线数据。")
        return
    x = [plot_time(row["open_time_ms"]) for row in rows]
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.04, row_heights=[0.7, 0.3])
    fig.add_trace(go.Candlestick(
        x=x, **{field: [float(row[field]) for row in rows] for field in ("open", "high", "low", "close")},
        increasing_line_color=BUY, decreasing_line_color=SELL, name="1 分钟 K 线", showlegend=False,
    ), row=1, col=1)
    for side, label, color in (("buy", "主动买入", BUY), ("sell", "主动卖出", SELL)):
        fig.add_trace(go.Bar(
            x=x, y=[float(row[f"taker_{side}_usdt"]) for row in rows],
            name=label, marker_color=color, width=25_000,
            customdata=[row[f"taker_{side}_eth"] for row in rows],
            hovertemplate="%{x|%m-%d %H:%M}<br>%{y:,.2f} USDT<br>%{customdata} ETH<extra>%{fullData.name}</extra>",
        ), row=2, col=1)
    fig.update_layout(height=430, margin=dict(l=8, r=8, t=15, b=12), legend=dict(orientation="h", y=1.01),
                      barmode="group", hovermode="x unified", uirevision="live" if live else str(rows[-1][0]))
    fig.update_xaxes(rangeslider_visible=False, tickformat="%H:%M")
    fig.update_yaxes(title_text="价格 · USDT", row=1, col=1, side="right")
    fig.update_yaxes(title_text="成交额 · USDT", row=2, col=1, side="right")
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False}, key="market_chart")


def minute_metrics(row: sqlite3.Row | None, book: tuple) -> None:
    price_range = change_pct = amplitude = "—"
    change_usdt = None
    change = Decimal(0)
    if row is not None:
        open_price, high, low, close = (Decimal(row[field]) for field in ("open", "high", "low", "close"))
        price_range = f"{high - low:,.2f} USDT"
        change = close - open_price
        sign = "+" if change > 0 else ""
        change_usdt = f"{sign}{change:,.2f} USDT"
        if open_price > 0:
            change_pct = f"{sign}{change / open_price:.3%}"
            amplitude = f"{(high - low) / open_price:.3%}"

    with st.container(horizontal=True, horizontal_alignment="distribute", gap="small"):
        st.metric("ETH 价格", f"{float(row['close']):,.2f} USDT" if row else "—", width="content")
        for side, label in (("buy", "主动买入"), ("sell", "主动卖出")):
            st.metric(label, f"{float(row[f'taker_{side}_eth']):,.3f} ETH" if row else "—",
                      f"{float(row[f'taker_{side}_usdt']):,.2f} USDT" if row else None,
                      delta_color="off", delta_arrow="off", width="content")
        st.metric("K 线价差", price_range, help="本根 K 线最高价减最低价。", width="content")
        st.metric("K 线涨跌", change_pct, change_usdt, delta_color="normal" if change else "off", delta_arrow="off",
                  help="收盘价减开盘价，涨跌幅以本根 K 线开盘价为基准。实时使用当前价。", width="content")
        st.metric("振幅", amplitude, help="本根 K 线的最高价减最低价，再除以开盘价。", width="content")
        st.metric("盘口覆盖", f"{book[2]:.1%}", f"{book[0]} 个样本", delta_color="off", delta_arrow="off", width="content",
                  help="已覆盖时长占整分钟的比例。采集断线或分钟尚未结束时，比例可能低于 100%。")


def depth_chart(samples: list[sqlite3.Row]) -> None:
    points = []
    previous = None
    for row in samples:
        timestamp = row["timestamp_ms"]
        if previous and (row["session"] != previous["session"] or timestamp - previous["timestamp_ms"] > MAX_GAP_MS):
            points.append((plot_time((timestamp + previous["timestamp_ms"]) // 2), None, None, None))
        points.append((plot_time(timestamp), row["bid_depth_usdt"], row["ask_depth_usdt"], row["spread_bps"]))
        previous = row
    times, bids, asks, spread = zip(*points, strict=True)
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.08, row_heights=[0.68, 0.32])
    for values, label, color in ((bids, "买盘", BUY), (asks, "卖盘", SELL)):
        fig.add_trace(go.Scatter(x=times, y=values, mode="lines+markers", marker_size=3,
                                 line=dict(color=color, shape="hv"), name=label), row=1, col=1)
    fig.add_trace(go.Scatter(x=times, y=spread, mode="lines+markers", marker_size=3,
                             line=dict(color="#e6bd6e", shape="hv"), name="价差", showlegend=False), row=2, col=1)
    fig.update_layout(height=290, margin=dict(l=8, r=8, t=18, b=8), legend=dict(orientation="h", y=1.05),
                      hovermode="x unified")
    fig.update_xaxes(tickformat="%H:%M:%S")
    fig.update_yaxes(title_text="深度 · USDT", row=1, col=1, side="right")
    fig.update_yaxes(title_text="价差 · bp", row=2, col=1, side="right")
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False}, key="depth_chart")


def book_panel(samples: list[sqlite3.Row], summary: tuple, minute: int, *, live: bool) -> None:
    st.subheader("盘口")
    within = [row for row in samples if minute <= row["timestamp_ms"] < minute + MINUTE_MS]
    if not within:
        st.info("这一分钟没有采集到盘口样本。")
        return
    trend, levels = st.columns([1.65, 1])
    with trend:
        if summary[1]:
            st.caption(f"时间加权买盘 {summary[3]:,.0f} USDT　·　卖盘 {summary[4]:,.0f} USDT　·　价差 {summary[5]:.2f} bp")
            st.caption(f"深度不平衡 {summary[6]:+.2f}　·　最低买盘 / 卖盘 {summary[7]:,.0f} / {summary[8]:,.0f} USDT"
                       f"　·　最大价差 {summary[9]:.2f} bp")
        depth_chart(within)
    with levels:
        snapshot = choose_snapshot(within, minute, live=live)
        book_table(snapshot)


def choose_snapshot(samples: list[sqlite3.Row], minute: int, *, live: bool = False) -> sqlite3.Row:
    by_time = {row["timestamp_ms"]: row for row in samples}
    stamps = list(by_time)
    selected = stamps[-1]
    if live or len(stamps) == 1:
        st.caption(f"20 档快照　{display_time(selected, '%H:%M:%S.%f')[:-3]}")
    else:
        selected = st.select_slider("20 档快照时间", stamps, value=selected,
                                    format_func=lambda stamp: display_time(stamp), key=f"depth-{minute}")
    return by_time[selected]


def book_table(snapshot: sqlite3.Row) -> None:
    bids, asks = json.loads(snapshot["levels_json"])
    rows = [{"档位": index, "买价": float(bid[0]), "买量 ETH": float(bid[1]),
             "卖价": float(ask[0]), "卖量 ETH": float(ask[1])}
            for index, (bid, ask) in enumerate(zip(bids, asks, strict=True), start=1)]
    st.dataframe(rows, hide_index=True, height=290, width="stretch",
                 column_config={field: st.column_config.NumberColumn(format=fmt) for field, fmt in
                                (("买价", "%.2f"), ("卖价", "%.2f"), ("买量 ETH", "%.3f"), ("卖量 ETH", "%.3f"))})


def minute_books(samples: list[tuple], minutes: range) -> list[tuple]:
    stamps = [row[0] for row in samples]
    return [summarize(samples[bisect_left(stamps, start - MAX_GAP_MS):
                              bisect_left(stamps, start + MINUTE_MS + MAX_GAP_MS)], start) for start in minutes]


def replay_chart(rows: list[sqlite3.Row], minute: int, scale: int, trades: list[sqlite3.Row],
                 samples: list[sqlite3.Row], minutes_book: list[tuple], selected: int | None) -> go.Figure:
    seconds = scale == SECOND_MS
    start = minute if seconds else rows[0]["open_time_ms"]
    end = minute + MINUTE_MS
    stamps = range(start, end, scale)
    x = [plot_time(stamp + scale // 2) for stamp in stamps]
    fig = go.Figure()
    if seconds:
        amounts = {row["bucket_ms"]: row for row in trades}
    else:
        amounts = {row["open_time_ms"]: row for row in rows}
        fig.add_trace(go.Candlestick(
            x=[plot_time(row["open_time_ms"] + MINUTE_MS // 2) for row in rows],
            **{field: [float(row[field]) for row in rows] for field in ("open", "high", "low", "close")},
            increasing_line_color=BUY, decreasing_line_color=SELL, name="1 分钟 K 线", showlegend=False,
        ))
    for side, label, color in (("buy", "主动买入", BUY), ("sell", "主动卖出", SELL)):
        fig.add_trace(go.Bar(x=x, y=[float(amounts[stamp][f"taker_{side}_usdt"]) if stamp in amounts else None
                                    for stamp in stamps], yaxis="y2", name=label, marker_color=color,
                             width=scale * 0.42, hovertemplate="%{y:,.2f} USDT"))

    book_x, bids, asks, spread, times = [], [], [], [], []
    if seconds:
        by_second = {row["timestamp_ms"] // scale * scale: row for row in samples}
        previous = None
        for stamp, point in zip(stamps, x, strict=True):
            row = by_second.get(stamp)
            if row and previous and (row["session"] != previous["session"]
                                     or row["timestamp_ms"] - previous["timestamp_ms"] > MAX_GAP_MS):
                book_x.append(point)
                bids.append(None)
                asks.append(None)
                spread.append(None)
                times.append(None)
            book_x.append(point)
            bids.append(row["bid_depth_usdt"] if row else None)
            asks.append(row["ask_depth_usdt"] if row else None)
            spread.append(row["spread_bps"] if row else None)
            times.append(display_time(row["timestamp_ms"], "%H:%M:%S.%f")[:-3] if row else None)
            previous = row
    else:
        book_x = x
        bids, asks, spread = ([summary[index] for summary in minutes_book] for index in (3, 4, 5))

    for values, label, color, axis, unit in ((bids, "买盘深度", BUY, "y3", "USDT"),
                                             (asks, "卖盘深度", SELL, "y3", "USDT"),
                                             (spread, "价差", "#e6bd6e", "y4", "bp")):
        actual_time = " · 快照 %{customdata}" if seconds else ""
        number = ".4f" if unit == "bp" else ",.2f"
        fig.add_trace(go.Scatter(x=book_x, y=values, yaxis=axis, name=label, customdata=times or None,
                                 mode="lines+markers", marker_size=3, connectgaps=False,
                                 line=dict(color=color), hovertemplate=f"%{{y:{number}}} {unit}{actual_time}"))

    hover_format = "%m-%d %H:%M:%S" if seconds else "%m-%d %H:%M"
    fig.update_layout(
        height=510 if seconds else 670, margin=dict(l=8, r=12, t=36, b=26),
        barmode="group", hovermode="x unified", hoversubplots="axis", dragmode="zoom",
        legend=dict(orientation="h", y=1.02), uirevision=f"{minute}-{scale}",
        xaxis=dict(anchor="y4", range=[plot_time(start), plot_time(end)], rangeslider_visible=False,
                   tickformat="%H:%M:%S" if seconds else "%H:%M", hoverformat=hover_format,
                   showspikes=True, spikemode="across", spikesnap="cursor", spikethickness=1),
        yaxis=dict(domain=[0.65, 1], title="K 线 · USDT", side="right"),
        yaxis2=dict(domain=[0.67, 1] if seconds else [0.43, 0.62], title="主动成交 · USDT", side="right", rangemode="tozero"),
        yaxis3=dict(domain=[0.28, 0.62] if seconds else [0.19, 0.40], title="深度 · USDT", side="right", rangemode="tozero"),
        yaxis4=dict(domain=[0, 0.23] if seconds else [0, 0.16], title="价差 · bp", side="right", rangemode="tozero"),
    )
    if seconds and selected is not None:
        cursor = plot_time(selected // SECOND_MS * SECOND_MS + SECOND_MS // 2)
        fig.add_shape(type="line", x0=cursor, x1=cursor, y0=0, y1=1, xref="x", yref="paper",
                      line=dict(color="#b5c8d9", width=1, dash="dot"))
    if not seconds:
        fig.add_shape(type="rect", x0=plot_time(minute), x1=plot_time(end), y0=0, y1=1, xref="x", yref="paper",
                      fillcolor="#6d92b2", opacity=0.14, line_width=0, layer="below")
    return fig


def market_frame(minute: int, rows: list[sqlite3.Row], samples: list[sqlite3.Row], *, live: bool) -> None:
    st.caption(f"{display_time(minute, '%Y-%m-%d %H:%M')} 北京时间　·　{'实时分钟' if live else '已收盘回放'}")
    summary = summarize(book_summary_rows(samples), minute)
    row = rows[-1] if rows and rows[-1]["open_time_ms"] == minute else None
    minute_metrics(row, summary)
    price_chart(rows, live=live)
    book_panel(samples, summary, minute, live=live)


@st.fragment(run_every=2)
def live_view() -> None:
    now = time_ns() // 1_000_000
    minute = now // MINUTE_MS * MINUTE_MS
    try:
        with closing(open_database(database_path(), read_only=True)) as db:
            db.execute("BEGIN")
            rows = candle_window(db, minute, WINDOW)
            current = db.execute("SELECT * FROM current_candle WHERE open_time_ms = ?", (minute,)).fetchone()
            samples = book_window(db, minute)
            latest_book = db.execute("SELECT timestamp_ms FROM book_samples ORDER BY bucket_ms DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        st.info("等待采集器创建数据库。")
        return
    if current and (not rows or rows[-1]["open_time_ms"] != minute):
        rows.append(current)
    stamp = latest_book[0] if latest_book else None
    if stamp is None:
        st.caption("盘口等待首个样本 · 页面每 2 秒更新")
    else:
        age = max(0, (now - stamp) / 1000)
        state = ":green[盘口接收中]" if age <= 5 else ":orange[盘口更新延迟]"
        st.markdown(f"{state}　上次盘口 {display_time(stamp)}　·　页面每 2 秒更新")
    if current and now - current["event_time_ms"] > 5_000:
        st.caption(f"K 线更新延迟　上次更新 {display_time(current['event_time_ms'])}")
    elif not current and (not rows or rows[-1]["open_time_ms"] != minute):
        st.caption("等待当前分钟 K 线")
    market_frame(minute, rows, samples, live=True)


def select_minute(stamp: int) -> None:
    st.session_state.replay_minute = stamp
    st.session_state.replay_tick = monotonic()


def replay_frames(day: date, playing: bool, interval: float) -> None:
    start = int(datetime.combine(day, time(), CHINA).timestamp() * 1000)
    end = start + int(timedelta(days=1).total_seconds() * 1000)
    with closing(open_database(database_path(), read_only=True)) as db:
        db.execute("BEGIN")
        choices = [row[0] for row in db.execute("""
            SELECT open_time_ms FROM candles WHERE open_time_ms >= ? AND open_time_ms < ? ORDER BY open_time_ms
        """, (start, end))]
        if not choices:
            st.info("这一天还没有采集到已收盘的 K 线。")
            return
        current = st.session_state.get("replay_minute")
        if current not in choices:
            select_minute(choices[0])
        elif playing and monotonic() - st.session_state.get("replay_tick", 0) >= interval:
            select_minute(choices[min(choices.index(current) + 1, len(choices) - 1)])
        index = choices.index(st.session_state.replay_minute)
        previous, following, position = st.columns([1, 1, 3])
        previous.button("上一根", on_click=select_minute, args=(choices[max(0, index - 1)],), disabled=index == 0)
        following.button("下一根", on_click=select_minute, args=(choices[min(len(choices) - 1, index + 1)],),
                         disabled=index == len(choices) - 1)
        position.caption(f"第 {index + 1} / {len(choices)} 根")
        if len(choices) > 1:
            st.select_slider("回放分钟", choices, format_func=lambda stamp: display_time(stamp, "%H:%M"),
                             key="replay_minute", on_change=lambda: st.session_state.update(replay_tick=monotonic()))
        minute = st.session_state.replay_minute
        mode = st.segmented_control("时间粒度", ["分钟联动", "秒级细看"], default="分钟联动", required=True,
                                    key="replay_scale", label_visibility="collapsed")
        scale = SECOND_MS if mode == "秒级细看" else MINUTE_MS
        rows = [row for row in candle_window(db, minute, WINDOW)
                if row["open_time_ms"] >= minute - (WINDOW - 1) * MINUTE_MS]
        samples = book_window(db, minute)
        if scale == SECOND_MS:
            trades = second_trades(db, minute)
            minutes_book = []
        else:
            start = rows[0]["open_time_ms"]
            end = minute + MINUTE_MS
            trades = []
            minutes_book = minute_books(book_range(db, start, end), range(start, end, MINUTE_MS))

    st.caption(f"{display_time(minute, '%Y-%m-%d %H:%M')} 北京时间　·　已收盘回放")
    minute_metrics(rows[-1], summarize(book_summary_rows(samples), minute))
    within = [row for row in samples if minute <= row["timestamp_ms"] < minute + MINUTE_MS]
    if scale == SECOND_MS and not trades:
        st.caption("这分钟暂无秒级主动成交记录，整分钟成交额可在分钟图查看。")
    if scale == MINUTE_MS:
        st.caption("悬停比较同一分钟的各项数据，拖动缩放全部面板。深度和价差为时间加权值，阴影标出当前回放分钟。")
    snapshot = choose_snapshot(within, minute) if scale == SECOND_MS and within else None
    fig = replay_chart(rows, minute, scale, trades, within, minutes_book, snapshot["timestamp_ms"] if snapshot else None)
    st.plotly_chart(fig, width="stretch", key="replay_chart")
    if within:
        if snapshot is None:
            snapshot = choose_snapshot(within, minute)
        book_table(snapshot)


def replay_view() -> None:
    try:
        with closing(open_database(database_path(), read_only=True)) as db:
            bounds = db.execute("SELECT MIN(open_time_ms), MAX(open_time_ms) FROM candles").fetchone()
    except sqlite3.Error:
        bounds = (None, None)
    if bounds[0] is None:
        st.info("采集到第一根已收盘 K 线后即可回放。")
        return
    earliest, latest = (local_time(stamp).date() for stamp in bounds)
    date_col, speed_col, playback_col = st.columns([2, 1, 1])
    day = date_col.date_input("回放日期 · 北京时间", value=latest, min_value=earliest, max_value=latest, key="replay_day")
    speed = speed_col.selectbox("每秒推进", [1, 2], format_func=lambda value: f"{value} 根", key="replay_speed")
    playing = playback_col.toggle("自动播放", key="replay_play")
    interval = 1 / speed
    st.fragment(run_every=interval if playing else None)(replay_frames)(day, playing, interval)


def main() -> None:
    st.set_page_config(page_title="ETHUSDT 分钟行情", layout="wide")
    st.title("ETHUSDT 分钟行情")
    st.caption("币安 USDⓈ-M 永续　·　1 分钟 K 线　·　20 档盘口")
    mode = st.segmented_control("查看模式", ["实时", "回放"], default="实时", selection_mode="single",
                                required=True, label_visibility="collapsed")
    if mode == "实时":
        live_view()
    else:
        replay_view()


if __name__ == "__main__":
    main()
