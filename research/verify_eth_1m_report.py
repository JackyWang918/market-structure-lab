"""交互式研究报告验证看板：核验 eth_1m_anomaly_research_2026-12-15.md 的 647 笔交易与 1h/1m K 线走势。

启动方式：
    uv run streamlit run research/verify_eth_1m_report.py
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from zec_replay.backtest import INITIAL_EQUITY, Trade, run_backtest
from zec_replay.config import CACHE_PATH, DISPLAY_ZONE
from zec_replay.data import Candle, read_csv
from zec_replay.deepseek import Position
from zec_replay.klines_2026 import KLINES_DB_PATH, open_klines_db, query_klines

REPORT_PATH = Path(__file__).resolve().parent / "eth_1m_anomaly_research_2026-12-15.md"
PULSE_THRESHOLD = 0.005  # 信号当小时最大 1m 实体变动 >= 0.5%

UP_COLOR = "#47CEB1"
DOWN_COLOR = "#F47F82"
PULSE_COLOR = "#FFC66E"
INVALIDATION_COLOR = "#B388FF"
SIGNAL_FILL = "rgba(179, 136, 255, 0.14)"
HOLD_WIN_FILL = "rgba(71, 206, 177, 0.10)"
HOLD_LOSS_FILL = "rgba(244, 127, 130, 0.10)"


@dataclass(frozen=True)
class EnrichedTrade:
    idx: int
    trade: Trade
    signal_hour_start: datetime
    max_1m_body_pct: float
    max_1m_range_pct: float
    pulse_count: int
    has_pulse: bool
    half: str  # "上半年 (1-6月)" | "下半年 (7-12月)"
    hold_hours: int
    mfe_usdt: float
    mae_usdt: float
    post_6h_price: float | None
    post_24h_price: float | None
    post_6h_missed_usdt: float | None
    post_24h_missed_usdt: float | None


def to_local(dt: datetime) -> datetime:
    return dt.astimezone(DISPLAY_ZONE).replace(tzinfo=None)


def fmt_local(dt: datetime) -> str:
    return to_local(dt).strftime("%Y-%m-%d %H:%M")


def fmt_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


@st.cache_data(show_spinner="正在加载 2026 全年 1h/1m 数据并复现 647 笔回测交易…")
def load_dataset() -> tuple[tuple[Candle, ...], list[EnrichedTrade], float, float]:
    """合并 2025-12 预热 1h 数据与 2026 SQLite 1h 数据，100% 复现研究报告 647 笔交易。"""
    by_open: dict[datetime, Candle] = {}
    if CACHE_PATH.is_file():
        for c in read_csv(CACHE_PATH):
            by_open[c.open_time] = c

    with closing(open_klines_db(KLINES_DB_PATH, read_only=True)) as db:
        rows_1h = db.execute(
            "SELECT open_time_ms, close_time_ms, open, high, low, close, volume_eth "
            "FROM klines_1h ORDER BY open_time_ms"
        ).fetchall()
        for r in rows_1h:
            ot = datetime.fromtimestamp(r["open_time_ms"] / 1000, tz=UTC)
            ct = datetime.fromtimestamp((r["close_time_ms"] + 1) / 1000, tz=UTC)
            by_open[ot] = Candle(
                open_time=ot,
                close_time=ct,
                open=r["open"],
                high=r["high"],
                low=r["low"],
                close=r["close"],
                volume=r["volume_eth"],
            )

        candles = tuple(by_open[k] for k in sorted(by_open))
        result = run_backtest(
            candles,
            datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
            candles[-1].close_time,
        )

        # 建立 1h 索引方便计算持仓期 MFE/MAE 与平仓后走势
        open_times = [c.open_time for c in candles]
        enriched: list[EnrichedTrade] = []

        for idx, trade in enumerate(result.trades, start=1):
            sig_start = trade.entry.opened - timedelta(hours=1)
            sig_start_ms = int(sig_start.timestamp() * 1000)
            sig_end_ms = int(trade.entry.opened.timestamp() * 1000)
            m1_row = db.execute(
                """
                SELECT
                    MAX(ABS(close - open) / open) AS max_body,
                    MAX((high - low) / open) AS max_range,
                    SUM(CASE WHEN ABS(close - open) / open >= ? THEN 1 ELSE 0 END) AS pulse_cnt
                FROM klines_1m
                WHERE open_time_ms >= ? AND open_time_ms < ?
                """,
                (PULSE_THRESHOLD, sig_start_ms, sig_end_ms),
            ).fetchone()
            max_body = float(m1_row["max_body"] or 0.0)
            max_range = float(m1_row["max_range"] or 0.0)
            pulse_cnt = int(m1_row["pulse_cnt"] or 0)

            i_open = bisect_left(open_times, trade.entry.opened)
            i_close = bisect_left(open_times, trade.closed)
            hold_bars = candles[i_open:i_close]
            side = 1 if trade.entry.setup.position == Position.LONG else -1
            qty = trade.entry.setup.quantity
            entry_px = trade.entry.price

            if hold_bars:
                if side == 1:
                    mfe = (max(b.high for b in hold_bars) - entry_px) * qty
                    mae = (min(b.low for b in hold_bars) - entry_px) * qty
                else:
                    mfe = (entry_px - min(b.low for b in hold_bars)) * qty
                    mae = (entry_px - max(b.high for b in hold_bars)) * qty
            else:
                mfe = mae = 0.0

            def _future_close(hours_after: int) -> tuple[float | None, float | None]:
                target_idx = i_close + hours_after - 1
                if 0 <= target_idx < len(candles):
                    px = candles[target_idx].close
                    # 如果没平仓继续持有到该时刻，相对平仓价额外多赚/多亏多少 USDT
                    delta = side * (px - trade.exit_price) * qty
                    return px, delta
                return None, None

            p6, d6 = _future_close(6)
            p24, d24 = _future_close(24)

            half = "上半年 (1-6月)" if trade.entry.opened.month <= 6 else "下半年 (7-12月)"
            hold_h = max(1, int((trade.closed - trade.entry.opened).total_seconds() // 3600))

            enriched.append(
                EnrichedTrade(
                    idx=idx,
                    trade=trade,
                    signal_hour_start=sig_start,
                    max_1m_body_pct=max_body * 100.0,
                    max_1m_range_pct=max_range * 100.0,
                    pulse_count=pulse_cnt,
                    has_pulse=max_body >= PULSE_THRESHOLD,
                    half=half,
                    hold_hours=hold_h,
                    mfe_usdt=mfe,
                    mae_usdt=mae,
                    post_6h_price=p6,
                    post_24h_price=p24,
                    post_6h_missed_usdt=d6,
                    post_24h_missed_usdt=d24,
                )
            )

    return candles, enriched, result.fees, result.drawdown_pct


def summarize_group(items: list[EnrichedTrade]) -> str:
    if not items:
        return "0 / — / 0.00 / —"
    n = len(items)
    wins = sum(it.trade.net > 0 for it in items)
    pnl = sum(it.trade.net for it in items)
    gp = sum(it.trade.net for it in items if it.trade.net > 0)
    gl = -sum(it.trade.net for it in items if it.trade.net < 0)
    pf = f"{gp / gl:.2f}" if gl > 0 else "∞"
    return f"{n} 笔 / {wins / n * 100:.1f}% / {pnl:+.2f} / PF {pf}"


def build_report_summary_rows(trades: list[EnrichedTrade]) -> list[dict]:
    rows = []
    groups = [
        ("全部形态", None),
        ("横盘收破下沿 (空)", "横盘收破下沿"),
        ("两根强反弹 (多)", "两根强反弹"),
        ("急跌后急反抽 (多)", "急跌后急反抽"),
        ("突破后回撤守位 (多)", "突破后回撤守位"),
        ("破位后反抽受阻 (空)", "破位后反抽受阻"),
    ]
    for label, reason in groups:
        for has_pulse, pulse_label in ((True, "有脉冲 (≥0.5%)"), (False, "无脉冲 (<0.5%)")):
            sub = [
                it
                for it in trades
                if (reason is None or it.trade.entry.setup.reason == reason)
                and it.has_pulse == has_pulse
            ]
            h1 = [it for it in sub if it.half.startswith("上半年")]
            h2 = [it for it in sub if it.half.startswith("下半年")]
            rows.append(
                {
                    "入场形态": label,
                    "信号当小时 1m 脉冲": pulse_label,
                    "全年 (N / 胜率 / 盈亏 / PF)": summarize_group(sub),
                    "上半年 1–6 月": summarize_group(h1),
                    "下半年 7–12 月": summarize_group(h2),
                }
            )
    return rows


def build_1h_trade_chart(
    candles: tuple[Candle, ...],
    item: EnrichedTrade,
    before_hours: int,
    after_hours: int,
) -> go.Figure:
    trade = item.trade
    open_times = [c.open_time for c in candles]
    start_dt = trade.entry.opened - timedelta(hours=before_hours)
    end_dt = trade.closed + timedelta(hours=after_hours)
    i0 = max(0, bisect_left(open_times, start_dt))
    i1 = min(len(candles), bisect_right(open_times, end_dt))
    view = candles[i0:i1]

    side = 1 if trade.entry.setup.position == Position.LONG else -1
    qty = trade.entry.setup.quantity
    xs = [to_local(c.open_time) for c in view]

    hovertext = []
    for k, c in enumerate(view):
        prev_c = candles[i0 + k - 1].close if (i0 + k) > 0 else c.open
        chg = (c.close - prev_c) / prev_c * 100 if prev_c else 0.0
        amp = (c.high - c.low) / prev_c * 100 if prev_c else 0.0
        rel_pnl = side * (c.close - trade.entry.price) * qty
        hovertext.append(
            f"<b>{fmt_local(c.open_time)}</b> (UTC {fmt_utc(c.open_time)})<br>"
            f"开 {c.open:,.2f} ｜ 高 {c.high:,.2f}<br>"
            f"低 {c.low:,.2f} ｜ 收 {c.close:,.2f}<br>"
            f"涨跌 {chg:+.2f}% ｜ 振幅 {amp:.2f}%<br>"
            f"相对开仓浮盈亏: {rel_pnl:+.2f} USDT"
        )

    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.04,
        row_heights=[0.78, 0.22],
    )

    fig.add_trace(
        go.Candlestick(
            x=xs,
            open=[c.open for c in view],
            high=[c.high for c in view],
            low=[c.low for c in view],
            close=[c.close for c in view],
            increasing_line_color=UP_COLOR,
            decreasing_line_color=DOWN_COLOR,
            hovertext=hovertext,
            hoverinfo="text",
            name="1h K 线",
            showlegend=False,
        ),
        row=1,
        col=1,
    )

    vol_colors = [UP_COLOR if c.close >= c.open else DOWN_COLOR for c in view]
    fig.add_trace(
        go.Bar(
            x=xs,
            y=[c.volume for c in view],
            marker_color=vol_colors,
            opacity=0.65,
            name="成交量 (ETH)",
            hovertemplate="%{x}<br>成交量 %{y:,.1f} ETH<extra></extra>",
            showlegend=False,
        ),
        row=2,
        col=1,
    )

    sig_x0 = to_local(item.signal_hour_start)
    entry_x = to_local(trade.entry.opened)
    exit_x = to_local(trade.closed)

    # 信号当小时高亮区（开仓前 1 小时）
    fig.add_vrect(
        x0=sig_x0,
        x1=entry_x,
        fillcolor=SIGNAL_FILL,
        line_width=0,
        annotation_text="信号小时",
        annotation_position="top left",
        annotation_font=dict(size=11, color=INVALIDATION_COLOR),
        row=1,
        col=1,
    )

    # 持仓区间背景色
    fig.add_vrect(
        x0=entry_x,
        x1=exit_x,
        fillcolor=HOLD_WIN_FILL if trade.net >= 0 else HOLD_LOSS_FILL,
        line_width=0,
        row=1,
        col=1,
    )

    # 入场失效位水平线
    fig.add_hline(
        y=trade.entry.setup.invalidation,
        line_dash="dash",
        line_color=INVALIDATION_COLOR,
        line_width=1.4,
        annotation_text=f"失效位 {trade.entry.setup.invalidation:,.2f}",
        annotation_position="top right",
        annotation_font=dict(color=INVALIDATION_COLOR, size=11),
        row=1,
        col=1,
    )

    # 连接开仓价与平仓价的虚线
    fig.add_trace(
        go.Scatter(
            x=[entry_x, exit_x],
            y=[trade.entry.price, trade.exit_price],
            mode="lines",
            line=dict(color=UP_COLOR if trade.net >= 0 else DOWN_COLOR, width=1.8, dash="dot"),
            name="持仓连线",
            hoverinfo="skip",
            showlegend=False,
        ),
        row=1,
        col=1,
    )

    # 开仓点标记
    is_long = trade.entry.setup.position == Position.LONG
    entry_symbol = "triangle-up" if is_long else "triangle-down"
    entry_color = UP_COLOR if is_long else DOWN_COLOR
    entry_label = f"{'开多' if is_long else '开空'} {trade.entry.price:,.2f}"
    fig.add_trace(
        go.Scatter(
            x=[entry_x],
            y=[trade.entry.price],
            mode="markers+text",
            marker=dict(symbol=entry_symbol, size=15, color=entry_color, line=dict(width=1.5, color="#FFFFFF")),
            text=[entry_label],
            textposition="bottom center" if is_long else "top center",
            textfont=dict(size=12, color=entry_color),
            name="开仓点",
            hovertemplate=(
                f"<b>{entry_label}</b><br>"
                f"时间: {fmt_local(trade.entry.opened)}<br>"
                f"依据: {trade.entry.setup.reason}<br>"
                f"数量: {qty:.4g} ETH<extra></extra>"
            ),
        ),
        row=1,
        col=1,
    )

    # 平仓点标记
    exit_color = "#FFC66E" if is_long else "#79BCFF"
    exit_label = f"{'平多' if is_long else '平空'} {trade.exit_price:,.2f} ({trade.net:+.2f}U)"
    fig.add_trace(
        go.Scatter(
            x=[exit_x],
            y=[trade.exit_price],
            mode="markers+text",
            marker=dict(symbol="x", size=14, color=exit_color, line=dict(width=2, color=exit_color)),
            text=[exit_label],
            textposition="top center" if trade.net >= 0 else "bottom center",
            textfont=dict(size=12, color=exit_color),
            name="平仓点",
            hovertemplate=(
                f"<b>{exit_label}</b><br>"
                f"时间: {fmt_local(trade.closed)}<br>"
                f"依据: {trade.reason}<br>"
                f"净盈亏: {trade.net:+.2f} USDT<extra></extra>"
            ),
        ),
        row=1,
        col=1,
    )

    fig.update_layout(
        height=560,
        margin=dict(l=12, r=20, t=36, b=28),
        hovermode="x unified",
        xaxis_rangeslider_visible=False,
        xaxis2_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0),
    )
    fig.update_yaxes(side="right", title_text="价格 (USDT)", row=1, col=1)
    fig.update_yaxes(side="right", title_text="量 (ETH)", row=2, col=1)
    fig.update_xaxes(
        showspikes=True,
        spikemode="across",
        spikesnap="cursor",
        spikedash="dash",
        spikethickness=1,
    )
    return fig


def build_1m_drilldown_chart(
    item: EnrichedTrade,
    start_dt: datetime,
    end_dt: datetime,
    title: str,
) -> tuple[go.Figure | None, list[dict]]:
    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = int(end_dt.timestamp() * 1000)
    rows = query_klines("1m", start_ms, end_ms, KLINES_DB_PATH)
    if not rows:
        return None, []

    trade = item.trade
    xs = [to_local(datetime.fromtimestamp(r["open_time_ms"] / 1000, tz=UTC)) for r in rows]
    opens = [r["open"] for r in rows]
    highs = [r["high"] for r in rows]
    lows = [r["low"] for r in rows]
    closes = [r["close"] for r in rows]

    pulse_xs = []
    pulse_ys = []
    pulse_texts = []
    pulse_records = []
    hovertext = []

    for r, x in zip(rows, xs):
        body_pct = (r["close"] - r["open"]) / r["open"] * 100.0 if r["open"] else 0.0
        amp_pct = (r["high"] - r["low"]) / r["open"] * 100.0 if r["open"] else 0.0
        vol_m = r["volume_usdt"] / 1e6
        buy_m = r["taker_buy_usdt"] / 1e6
        sell_m = r["taker_sell_usdt"] / 1e6
        is_pulse = abs(body_pct) >= PULSE_THRESHOLD * 100.0
        hovertext.append(
            f"<b>{x.strftime('%Y-%m-%d %H:%M')}</b>{' ⚡1m脉冲' if is_pulse else ''}<br>"
            f"开 {r['open']:,.2f} ｜ 高 {r['high']:,.2f} ｜ 低 {r['low']:,.2f} ｜ 收 {r['close']:,.2f}<br>"
            f"实体 {body_pct:+.3f}% ｜ 振幅 {amp_pct:.3f}%<br>"
            f"成交额 {vol_m:.2f}M (主买 {buy_m:.2f}M / 主卖 {sell_m:.2f}M)"
        )
        if is_pulse:
            pulse_xs.append(x)
            pulse_ys.append(r["high"] if body_pct > 0 else r["low"])
            pulse_texts.append(f"{body_pct:+.2f}%")
            pulse_records.append(
                {
                    "时间 (北京)": x.strftime("%Y-%m-%d %H:%M"),
                    "开盘": r["open"],
                    "收盘": r["close"],
                    "1m 实体%": round(body_pct, 3),
                    "1m 振幅%": round(amp_pct, 3),
                    "成交额 (M USDT)": round(vol_m, 2),
                    "主动买 (M)": round(buy_m, 2),
                    "主动卖 (M)": round(sell_m, 2),
                }
            )

    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.05,
        row_heights=[0.74, 0.26],
    )

    fig.add_trace(
        go.Candlestick(
            x=xs,
            open=opens,
            high=highs,
            low=lows,
            close=closes,
            increasing_line_color=UP_COLOR,
            decreasing_line_color=DOWN_COLOR,
            hovertext=hovertext,
            hoverinfo="text",
            name="1m K 线",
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
                marker=dict(symbol="star", size=11, color=PULSE_COLOR, line=dict(width=1, color="#222")),
                text=pulse_texts,
                textposition="top center",
                textfont=dict(size=10, color=PULSE_COLOR),
                name="1m 脉冲 (|实体|≥0.5%)",
                hoverinfo="skip",
            ),
            row=1,
            col=1,
        )

    # 主动买 / 主动卖 成交额 (M USDT)
    fig.add_trace(
        go.Bar(
            x=xs,
            y=[r["taker_buy_usdt"] / 1e6 for r in rows],
            marker_color=UP_COLOR,
            name="主动买 (M USDT)",
            hovertemplate="%{x}<br>主动买 %{y:.2f}M<extra></extra>",
        ),
        row=2,
        col=1,
    )
    fig.add_trace(
        go.Bar(
            x=xs,
            y=[-r["taker_sell_usdt"] / 1e6 for r in rows],
            marker_color=DOWN_COLOR,
            name="主动卖 (M USDT)",
            hovertemplate="%{x}<br>主动卖 %{y:.2f}M<extra></extra>",
        ),
        row=2,
        col=1,
    )

    # 标注信号小时与开/平仓时间线
    sig_x0 = to_local(item.signal_hour_start)
    entry_x = to_local(trade.entry.opened)
    exit_x = to_local(trade.closed)

    if start_dt <= item.signal_hour_start and trade.entry.opened <= end_dt:
        fig.add_vrect(
            x0=sig_x0,
            x1=entry_x,
            fillcolor=SIGNAL_FILL,
            line_width=0,
            annotation_text="信号当小时 (判定 1m 脉冲窗口)",
            annotation_position="top left",
            annotation_font=dict(size=11, color=INVALIDATION_COLOR),
            row=1,
            col=1,
        )

    if start_dt <= trade.entry.opened <= end_dt:
        fig.add_vline(x=entry_x, line_dash="dash", line_color=UP_COLOR, line_width=1.5)
        fig.add_trace(
            go.Scatter(
                x=[entry_x],
                y=[trade.entry.price],
                mode="markers",
                marker=dict(symbol="diamond", size=11, color=UP_COLOR, line=dict(width=1.5, color="#FFF")),
                name=f"开仓 {trade.entry.price:,.2f}",
            ),
            row=1,
            col=1,
        )

    if start_dt <= trade.closed <= end_dt:
        fig.add_vline(x=exit_x, line_dash="dash", line_color=PULSE_COLOR, line_width=1.5)
        fig.add_trace(
            go.Scatter(
                x=[exit_x],
                y=[trade.exit_price],
                mode="markers",
                marker=dict(symbol="x", size=12, color=PULSE_COLOR, line=dict(width=2, color=PULSE_COLOR)),
                name=f"平仓 {trade.exit_price:,.2f}",
            ),
            row=1,
            col=1,
        )

    fig.update_layout(
        height=460,
        barmode="relative",
        margin=dict(l=12, r=20, t=40, b=28),
        hovermode="x unified",
        xaxis_rangeslider_visible=False,
        xaxis2_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
    )
    fig.update_yaxes(side="right", title_text="价格 (USDT)", row=1, col=1)
    fig.update_yaxes(side="right", title_text="主买/主卖 (M)", row=2, col=1)
    return fig, pulse_records


def trade_label(it: EnrichedTrade) -> str:
    t = it.trade
    pulse_tag = f"⚡{it.max_1m_body_pct:.2f}%" if it.has_pulse else f"无脉冲({it.max_1m_body_pct:.2f}%)"
    return (
        f"#{it.idx:03d} | {fmt_local(t.entry.opened)} | "
        f"{t.entry.setup.position.value} {t.entry.setup.reason} | "
        f"{pulse_tag} | 净盈亏 {t.net:+.2f} U | 平仓: {t.reason}"
    )


def main() -> None:
    st.set_page_config(page_title="ETH 1m 异常研究报告 · 交易与K线验证", layout="wide")
    st.title("ETH 1m 异常研究报告 · 交易记录与 K 线复盘验证")
    st.caption(
        f"对照报告：`{REPORT_PATH.name}` ｜ 数据源：`ETHUSDT_2026_klines.sqlite3`（1h + 1m）"
        " ｜ 图表时间均为北京时间 (UTC+8)"
    )

    candles, all_trades, total_fees, max_dd_pct = load_dataset()
    realized_net = sum(it.trade.net for it in all_trades)
    win_rate = sum(it.trade.net > 0 for it in all_trades) / len(all_trades) * 100

    # 1. 顶部核心指标核验
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("全年已平仓笔数", f"{len(all_trades)} 笔", "报告: 647 笔", delta_color="off")
    m2.metric("全年已平仓净盈亏", f"{realized_net:+.2f} USDT", "报告: -91.37", delta_color="off")
    m3.metric("全年胜率", f"{win_rate:.1f}%", "报告: 39.1%", delta_color="off")
    m4.metric("累计手续费", f"{total_fees:.2f} USDT", "报告: 634.70", delta_color="off")
    m5.metric("有 1m 脉冲占比", f"{sum(it.has_pulse for it in all_trades)} / {len(all_trades)}", "≥0.5% 实体", delta_color="off")

    with st.expander("📊 展开核对：研究报告第五节《与小时级规则系统的联动检验》实时复现表", expanded=False):
        st.dataframe(build_report_summary_rows(all_trades), hide_index=True, width="stretch")

    st.divider()

    # 2. 筛选条件 + 快捷定位报告典型案例
    st.subheader("1. 筛选交易记录")
    f1, f2, f3, f4, f5 = st.columns([1.4, 1.1, 1.1, 1.1, 1.3])
    reasons = ["全部", "横盘收破下沿", "两根强反弹", "急跌后急反抽", "突破后回撤守位", "破位后反抽受阻"]
    sel_reason = f1.selectbox("入场形态", reasons)
    sel_pulse = f2.selectbox("信号小时 1m 脉冲", ["全部", "有脉冲 (≥0.5%)", "无脉冲 (<0.5%)"])
    sel_half = f3.selectbox("时间段", ["全年", "上半年 (1-6月)", "下半年 (7-12月)"])
    sel_outcome = f4.selectbox("盈亏结果", ["全部", "仅盈利", "仅亏损"])
    sel_sort = f5.selectbox(
        "排序方式",
        ["净盈亏：从高到低", "净盈亏：从低到高", "时间：最新在前", "时间：最早在前", "信号 1m 脉冲：从大到小"],
    )

    filtered = list(all_trades)
    if sel_reason != "全部":
        filtered = [it for it in filtered if it.trade.entry.setup.reason == sel_reason]
    if sel_pulse == "有脉冲 (≥0.5%)":
        filtered = [it for it in filtered if it.has_pulse]
    elif sel_pulse == "无脉冲 (<0.5%)":
        filtered = [it for it in filtered if not it.has_pulse]
    if sel_half != "全年":
        filtered = [it for it in filtered if it.half == sel_half]
    if sel_outcome == "仅盈利":
        filtered = [it for it in filtered if it.trade.net > 0]
    elif sel_outcome == "仅亏损":
        filtered = [it for it in filtered if it.trade.net <= 0]

    if sel_sort == "净盈亏：从高到低":
        filtered.sort(key=lambda it: it.trade.net, reverse=True)
    elif sel_sort == "净盈亏：从低到高":
        filtered.sort(key=lambda it: it.trade.net)
    elif sel_sort == "时间：最新在前":
        filtered.sort(key=lambda it: it.trade.entry.opened, reverse=True)
    elif sel_sort == "时间：最早在前":
        filtered.sort(key=lambda it: it.trade.entry.opened)
    elif sel_sort == "信号 1m 脉冲：从大到小":
        filtered.sort(key=lambda it: it.max_1m_body_pct, reverse=True)

    # 快捷跳转报告点名的关键交易
    st.caption("快捷核验报告中点名的典型单（点击直接选中并在下方看图）：")
    q_cols = st.columns(5)

    def _find_by_date_pnl(date_prefix_utc: str, reason: str) -> int | None:
        for it in all_trades:
            if it.trade.entry.opened.strftime("%Y-%m-%d") == date_prefix_utc and it.trade.entry.setup.reason == reason:
                return it.idx
        return None

    top_short_1 = _find_by_date_pnl("2026-01-31", "横盘收破下沿")
    top_short_2 = _find_by_date_pnl("2026-02-05", "横盘收破下沿")
    top_short_3 = _find_by_date_pnl("2026-06-02", "横盘收破下沿")
    h2_pulse_losses = sorted(
        [it for it in all_trades if it.has_pulse and it.half.startswith("下半年")],
        key=lambda x: x.trade.net,
    )
    worst_h2_pulse = h2_pulse_losses[0].idx if h2_pulse_losses else None
    worst_no_pulse = sorted([it for it in all_trades if not it.has_pulse], key=lambda x: x.trade.net)[0].idx

    quick_targets = [
        ("🏆 报告 #1: 01-31 空单 (+221.91)", top_short_1),
        ("🏆 报告 #2: 02-05 空单 (+88.01)", top_short_2),
        ("🏆 报告 #3: 06-02 空单 (+66.08)", top_short_3),
        ("💥 下半年最大脉冲亏损单", worst_h2_pulse),
        ("📉 全年最大无脉冲亏损单", worst_no_pulse),
    ]
    for col, (btn_label, target_idx) in zip(q_cols, quick_targets):
        if target_idx is not None and col.button(btn_label, width="stretch"):
            st.session_state["selected_trade_idx"] = target_idx

    if not filtered:
        st.warning("当前筛选条件下没有交易记录。")
        return

    # 当前筛选统计
    st.info(f"当前筛选结果：**{summarize_group(filtered)}**")

    # 交易明细表（支持直接点击某一行选中）
    table_rows = [
        {
            "序号": it.idx,
            "开仓时间(北京)": fmt_local(it.trade.entry.opened),
            "平仓时间(北京)": fmt_local(it.trade.closed),
            "方向": it.trade.entry.setup.position.value,
            "数量": round(it.trade.setup.quantity if hasattr(it.trade, "setup") else it.trade.entry.setup.quantity, 3),
            "入场形态": it.trade.entry.setup.reason,
            "1m脉冲": "⚡有" if it.has_pulse else "无",
            "信号最大1m实体%": round(it.max_1m_body_pct, 2),
            "开仓价": round(it.trade.entry.price, 2),
            "平仓价": round(it.trade.exit_price, 2),
            "失效位": round(it.trade.entry.setup.invalidation, 2),
            "持仓(h)": it.hold_hours,
            "平仓原因": it.trade.reason,
            "净盈亏(U)": round(it.trade.net, 2),
            "最大浮盈MFE(U)": round(it.mfe_usdt, 2),
            "最大浮亏MAE(U)": round(it.mae_usdt, 2),
            "平仓后6h错失/躲过(U)": round(it.post_6h_missed_usdt, 2) if it.post_6h_missed_usdt is not None else None,
            "平仓后24h错失/躲过(U)": round(it.post_24h_missed_usdt, 2) if it.post_24h_missed_usdt is not None else None,
        }
        for it in filtered
    ]

    st.caption("💡 提示：在表格最左侧勾选任意一行，或使用下方下拉框/按钮，即可联动查看该笔交易的 1h 与 1m K 线图。")
    table_event = st.dataframe(
        table_rows,
        hide_index=True,
        width="stretch",
        height=300,
        on_select="rerun",
        selection_mode="single-row",
        key="trade_table",
    )

    if table_event and table_event.selection and table_event.selection.rows:
        picked_pos = table_event.selection.rows[0]
        if 0 <= picked_pos < len(filtered):
            st.session_state["selected_trade_idx"] = filtered[picked_pos].idx

    # 确保选中的 trade_idx 有效
    by_idx = {it.idx: it for it in all_trades}
    filtered_indices = [it.idx for it in filtered]
    current_idx = st.session_state.get("selected_trade_idx")
    if current_idx not in by_idx:
        current_idx = filtered_indices[0]
        st.session_state["selected_trade_idx"] = current_idx

    # 如果用户通过快捷按钮选中了不在当前筛选列表中的交易，也允许直接查看
    options_indices = filtered_indices if current_idx in filtered_indices else [current_idx] + filtered_indices
    pos_in_options = options_indices.index(current_idx)

    st.divider()
    st.subheader("2. 单笔交易 K 线复盘（买卖点 + 后续走势）")

    nav_prev, nav_sel, nav_next = st.columns([1, 6, 1], vertical_alignment="bottom")
    if nav_prev.button("⬅ 上一笔", disabled=pos_in_options <= 0, width="stretch"):
        st.session_state["selected_trade_idx"] = options_indices[pos_in_options - 1]
        st.rerun()
    selected_idx = nav_sel.selectbox(
        "选择要复盘的交易",
        options=options_indices,
        index=pos_in_options,
        format_func=lambda idx: trade_label(by_idx[idx]),
    )
    if selected_idx != current_idx:
        st.session_state["selected_trade_idx"] = selected_idx
        current_idx = selected_idx
    if nav_next.button("下一笔 ➡", disabled=pos_in_options >= len(options_indices) - 1, width="stretch"):
        st.session_state["selected_trade_idx"] = options_indices[pos_in_options + 1]
        st.rerun()

    item = by_idx[current_idx]
    t = item.trade

    # 单笔详情卡片
    c1, c2, c3, c4, c5, c6 = st.columns([1.0, 1.35, 1.1, 1.15, 1.1, 1.0])
    c1.metric("方向 / 数量", f"{t.entry.setup.position.value} · {t.entry.setup.quantity:.3g} ETH", t.entry.setup.reason, delta_color="off")
    c2.metric("开仓价 → 平仓价", f"{t.entry.price:.2f} → {t.exit_price:.2f}", f"失效位 {t.entry.setup.invalidation:,.2f}", delta_color="off")
    c3.metric("扣费净盈亏", f"{t.net:+.2f} USDT", f"手续费 {t.entry.entry_fee + t.exit_fee:.2f} U", delta_color="off")
    c4.metric("持仓期 MFE / MAE", f"{item.mfe_usdt:+.1f} / {item.mae_usdt:+.1f} U", f"持仓 {item.hold_hours} 小时", delta_color="off")
    c5.metric(
        "信号小时 1m 脉冲",
        f"{'⚡ 有' if item.has_pulse else '无'} ({item.max_1m_body_pct:.2f}%)",
        f"最大振幅 {item.max_1m_range_pct:.2f}% · {item.pulse_count}根≥0.5%",
        delta_color="off",
    )
    post_24_text = f"{item.post_24h_missed_usdt:+.1f} U" if item.post_24h_missed_usdt is not None else "—"
    post_6_text = f"6h: {item.post_6h_missed_usdt:+.1f} U" if item.post_6h_missed_usdt is not None else ""
    c6.metric(
        "平仓后24h继续持有差额",
        post_24_text,
        post_6_text,
        delta_color="off",
        help="正数表示平仓后价格继续沿原持仓方向走（卖飞）；负数表示平仓后价格反向走（躲过回撤/止损正确）。",
    )

    st.caption(
        f"**开仓**：北京时间 `{fmt_local(t.entry.opened)}` (UTC `{fmt_utc(t.entry.opened)}`) ｜ "
        f"**平仓**：北京时间 `{fmt_local(t.closed)}` (UTC `{fmt_utc(t.closed)}`) ｜ "
        f"**平仓依据**：`{t.reason}`"
    )

    # 1h 全景图控制项
    ctrl1, ctrl2 = st.columns(2)
    before_h = ctrl1.slider("1h 图：开仓前展示小时数（看箱体/前序结构）", 12, 96, 36, step=6)
    after_h = ctrl2.slider("1h 图：平仓后延续展示小时数（看后续走势）", 6, 120, 48, step=6)

    fig_1h = build_1h_trade_chart(candles, item, before_hours=before_h, after_hours=after_h)
    st.plotly_chart(fig_1h, width="stretch")

    # 3. 1 分钟 K 线微观下钻
    st.subheader("3. 1 分钟 K 线微观下钻（核验 1m 脉冲与进出场瞬间）")
    drill_options = ["信号小时 + 入场前后 (默认 3h)", "平仓前后 (3h)"]
    if item.hold_hours <= 24:
        drill_options.append(f"完整持仓区间 + 前后各 1h ({item.hold_hours + 2}h)")
    drill_mode = st.radio("1m 下钻窗口", drill_options, horizontal=True)

    if drill_mode.startswith("信号小时"):
        m1_start = item.signal_hour_start - timedelta(minutes=30)
        m1_end = t.entry.opened + timedelta(minutes=90)
        m1_title = f"1m 下钻 · 信号小时与入场前后（{fmt_local(m1_start)} ~ {fmt_local(m1_end)} 北京时间）"
    elif drill_mode.startswith("平仓前后"):
        m1_start = t.closed - timedelta(minutes=60)
        m1_end = t.closed + timedelta(minutes=120)
        m1_title = f"1m 下钻 · 平仓前后后续走势（{fmt_local(m1_start)} ~ {fmt_local(m1_end)} 北京时间）"
    else:
        m1_start = item.signal_hour_start
        m1_end = t.closed + timedelta(minutes=60)
        m1_title = f"1m 下钻 · 信号小时至平仓后 1h（{fmt_local(m1_start)} ~ {fmt_local(m1_end)} 北京时间）"

    fig_1m, pulse_records = build_1m_drilldown_chart(item, m1_start, m1_end, m1_title)
    if fig_1m is None:
        st.info("该时间段在本地 1m SQLite 数据库中暂无分钟 K 线数据。")
    else:
        st.caption(m1_title)
        st.plotly_chart(fig_1m, width="stretch")
        if pulse_records:
            with st.expander(f"⚡ 当前 1m 视图内共捕捉到 {len(pulse_records)} 根 |实体| ≥ 0.5% 的脉冲分钟线", expanded=False):
                st.dataframe(pulse_records, hide_index=True, width="stretch")
        else:
            st.caption("当前 1m 视图窗口内无 |实体| ≥ 0.5% 的单分钟脉冲 K 线。")


if __name__ == "__main__":
    main()
