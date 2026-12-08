import argparse
import sqlite3
from bisect import bisect_left
from pathlib import Path

import plotly.graph_objects as go
import streamlit as st

from zec_replay.config import (
    CACHE_PATH, DEMO_PATH, DISPLAY_ZONE, INTERVAL, MARKET_LABEL, RANGE_EDGE_FRACTION, REPLAY_MONTHS, SYMBOL, TITLE,
)
from zec_replay.data import (
    Candle, DataError, completed_daily_window, read_csv, refresh_market_cache, replay_start, replay_window,
)
from zec_replay.deepseek import (
    DeepSeekError, Position, Review, load_review, market_payload, read_config, request_review, review_key, save_review,
)
from zec_replay.evidence import Breakout, check_reference_range
from zec_replay.hourly import hourly_simulation
from zec_replay.price_action import describe_price_action
from zec_replay.simulator import LEDGER_PATH, Run, SimulationError, advance, create_run, list_runs, recent_decisions


def local_time(stamp):
    return stamp.astimezone(DISPLAY_ZONE).replace(tzinfo=None)


def time_label(stamp) -> str:
    return local_time(stamp).strftime("%Y-%m-%d %H:%M")


def price(value: float) -> str:
    return f"{value:,.8f}".rstrip("0").rstrip(".")


def candle_percentages(candle: Candle, previous_close: float | None) -> tuple[str, str]:
    if previous_close is None or previous_close <= 0:
        return "—", "—"
    change_pct = round((candle.close - previous_close) / previous_close * 100, 2)
    change = f"{change_pct:+.2f}%" if change_pct else "0.00%"
    amplitude = f"{(candle.high - candle.low) / previous_close:.2%}"
    return change, amplitude


def make_chart(candles: tuple[Candle, ...], previous_close: float | None = None) -> go.Figure:
    hovertext = []
    for candle in candles:
        change, amplitude = candle_percentages(candle, previous_close)
        hovertext.append(f"成交量 {price(candle.volume)}<br>涨跌幅 {change}<br>振幅 {amplitude}")
        previous_close = candle.close
    chart = go.Figure(go.Candlestick(
        x=[local_time(candle.close_time) for candle in candles],
        open=[candle.open for candle in candles], high=[candle.high for candle in candles],
        low=[candle.low for candle in candles], close=[candle.close for candle in candles],
        hovertext=hovertext,
        name="K 线", increasing_line_color="#47CEB1", decreasing_line_color="#F47F82",
    ))
    chart.add_vline(x=local_time(candles[-1].close_time), line_dash="dot", line_color="#708596")
    chart.update_layout(
        height=495, margin=dict(l=12, r=16, t=40, b=32),
        hovermode="x unified",
        xaxis=dict(
            rangeslider_visible=False, tickformat="%m-%d\n%H:%M", hoverformat="%Y-%m-%d %H:%M",
            showspikes=True, spikemode="across", spikesnap="hovered data",
            spikedash="dash", spikecolor="#A9E7DB", spikethickness=1,
        ),
        yaxis=dict(side="right", title="价格"),
    )
    return chart


def show_ai_review(
    candles: tuple[Candle, ...], breakouts: tuple[Breakout, ...],
    daily: tuple[Candle, ...], position: Position | None,
) -> Review | None:
    config = read_config()
    market = market_payload(candles, breakouts, position=position, daily=daily)
    key = review_key(config.model, market)
    review = load_review(key)
    label = "重新生成 DeepSeek 解读" if review else "生成 DeepSeek 解读"
    if not config.api_key:
        st.button(label, disabled=True)
        st.caption("在项目的 .env 填写 DEEPSEEK_API_KEY 后刷新页面。")
        return review

    if st.button(label, key="deepseek_review"):
        try:
            with st.spinner("DeepSeek 正在解读当前窗口…"):
                review = request_review(config, market)
                save_review(key, review)
        except DeepSeekError as exc:
            st.error(str(exc))
        except OSError:
            st.warning("本次解读已生成，但写入本地缓存失败。")
    return review


def show_description(candles: tuple[Candle, ...], daily: tuple[Candle, ...]) -> None:
    st.subheader("结构描述")
    if st.toggle("启用 AI 解读", key="ai_enabled"):
        selected = st.selectbox(
            "回放持仓", [*(item.value for item in Position), "仅看结构"], key="replay_position",
            help="按当前回放时点选择模拟持仓，解读动作仅用于本地回放。",
        )
        position = None if selected == "仅看结构" else Position(selected)
        review = show_ai_review(candles, check_reference_range(candles), daily, position)
        if review:
            st.markdown("**当前结构**")
            st.text(review.structure)
            if review.highlight:
                st.markdown("**值得注意**")
                st.text(review.highlight)
            if review.assessment:
                st.markdown(f"**模拟动作** · {review.assessment.action}")
                st.text(review.assessment.reason)
                st.caption("K 线依据（北京时间）")
                for reference in review.assessment.references:
                    st.caption(f"{reference.time} · {reference.field} {price(reference.price)}")
        st.markdown("**下一根 K 线情景**")
        if review:
            st.markdown("**若继续下跌**")
            st.text(review.downside)
            st.markdown("**若上涨**")
            st.text(review.upside)
        else:
            st.caption("生成 DeepSeek 解读后查看涨跌两种情景。")

    highest = max(candles, key=lambda candle: candle.high)
    lowest = min(candles, key=lambda candle: candle.low)
    high, low = st.columns(2)
    high.metric("窗口最高", price(highest.high))
    high.caption(time_label(highest.close_time))
    low.metric("窗口最低", price(lowest.low))
    low.caption(time_label(lowest.close_time))


def show_daily_context(daily: tuple[Candle, ...], current_close: float) -> None:
    st.subheader("日线背景")
    if not daily:
        st.markdown("**日线结构** · 已收盘日 K 不足")
        st.markdown("**日线位置** · —")
        return

    description = describe_price_action(daily)
    low, high = description.lowest.low, description.highest.high
    edge = (high - low) * RANGE_EDGE_FRACTION
    if current_close > high:
        position = "高于日线区间"
    elif current_close < low:
        position = "低于日线区间"
    elif high == low:
        position = "位于日线区间"
    elif current_close >= high - edge:
        position = "区间上沿附近"
    elif current_close <= low + edge:
        position = "区间下沿附近"
    else:
        position = "区间中部"
    st.markdown(f"**日线结构** · {description.direction or '已收盘日 K 不足'}")
    st.markdown(f"**日线位置** · {position}（{price(low)}–{price(high)}）")
    st.caption(f"近 {len(daily)} 根已收盘日 K · 截至 {time_label(daily[-1].close_time)}")


def set_cursor(index: int) -> None:
    st.session_state["cursor"] = index


def show_simulation_run(run: Run, candles: tuple[Candle, ...], ledger: Path) -> None:
    records = recent_decisions(run, path=ledger)
    if not records:
        st.info("模拟从空仓开始，首根 K 线分析完成后将在这里显示。")
        return

    latest = records[0]
    holding = latest.after_fill
    st.markdown(f"**当前仓位 · {holding.position} {holding.size}**")
    if holding.entry_price is not None:
        st.caption(f"开仓价 {price(holding.entry_price)}")
    if latest.order and latest.fill_time is None:
        st.caption(f"待成交 · {latest.review.assessment.action}，读取下一根 K 线后按其开盘价记账。")
    chart, detail = st.columns([2, 1], gap="large")
    cursor = bisect_left(candles, latest.stamp, key=lambda candle: candle.close_time)
    if cursor < len(candles) and candles[cursor].close_time == latest.stamp:
        chart.plotly_chart(make_chart(replay_window(candles, cursor)), width="stretch")
    with detail:
        st.subheader("最近一次决策")
        st.caption(f"{time_label(latest.stamp)} 北京时间")
        st.markdown(f"**{latest.review.structure} · {latest.review.assessment.action}**")
        st.text(latest.review.assessment.reason)
        for reference in latest.review.assessment.references:
            st.caption(f"{reference.time} · {reference.field} {price(reference.price)}")
    st.subheader("模拟记录")
    st.dataframe([
        {
            "决策时间": time_label(item.stamp),
            "分析前仓位": item.holding.position.value,
            "AI 动作": item.review.assessment.action,
            "成交价": price(item.fill_price) if item.fill_price is not None else ("待成交" if item.order else "—"),
            "成交后仓位": item.after_fill.position.value,
            "场景": item.review.structure,
            "依据": item.review.assessment.reason,
        }
        for item in records
    ], hide_index=True, width="stretch")


def show_historical_simulation(default_path: Path) -> None:
    source = Path(st.text_input("模拟行情 CSV", value=str(default_path), key="simulation_csv")).expanduser()
    try:
        candles = read_csv(source)
        runs = list_runs(source, path=LEDGER_PATH)
    except (DataError, OSError, sqlite3.Error) as exc:
        st.error(str(exc))
        return

    first = replay_start(candles)
    choices = range(first, len(candles))
    example = next((index for index in choices if time_label(candles[index].close_time) == "2026-10-14 22:00"), first)
    with st.expander("新建历史模拟", expanded=not runs):
        initial = st.selectbox(
            "首根决策 K 线（北京时间）", choices, index=example - first,
            format_func=lambda index: time_label(candles[index].close_time),
        )
        if st.button("新建空仓模拟"):
            try:
                run = create_run(source, candles[initial].close_time, path=LEDGER_PATH)
            except (OSError, sqlite3.Error) as exc:
                st.error(str(exc))
                return
            st.session_state["historical_run"] = run.id
            st.rerun()
    if not runs:
        return
    by_id = {run.id: run for run in runs}
    if st.session_state.get("historical_run") not in by_id:
        st.session_state["historical_run"] = runs[0].id
    run = by_id[st.selectbox(
        "模拟账本", list(by_id), key="historical_run",
        format_func=lambda run_id: f"#{run_id} · {time_label(by_id[run_id].start)} 起",
    )]
    once, batch = st.columns(2)
    one_requested = once.button("分析下一根")
    five_requested = batch.button("连续分析 5 根")
    if one_requested or five_requested:
        try:
            config = read_config()
            with st.spinner("DeepSeek 逐根分析，仓位随模拟成交更新…"):
                for _ in range(5 if five_requested else 1):
                    if advance(run, candles, config, path=LEDGER_PATH) is None:
                        st.info("已到数据末尾。")
                        break
        except (SimulationError, DeepSeekError, OSError, sqlite3.Error) as exc:
            st.error(str(exc))
    show_simulation_run(run, candles, LEDGER_PATH)


@st.fragment(run_every=15)
def show_hourly_simulation() -> None:
    running, pausing, error = hourly_simulation.status()
    st.caption("启动后，服务在每根小时 K 线收盘后自动分析。关闭页面后由本地服务继续运行。")
    if running:
        st.write("正在暂停…" if pausing else "运行中 · 每根已收盘小时 K 线分析一次")
        if st.button("暂停小时模拟", disabled=pausing):
            hourly_simulation.pause()
            st.rerun()
    elif st.button("启动小时模拟"):
        hourly_simulation.start()
        st.rerun()
    if error:
        st.error(error)
    try:
        runs = list_runs(hourly_simulation.source, live=True, path=hourly_simulation.ledger)
        if runs:
            show_simulation_run(runs[0], read_csv(hourly_simulation.source), hourly_simulation.ledger)
    except (DataError, OSError, sqlite3.Error) as exc:
        st.error(str(exc))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    default_path = CACHE_PATH if CACHE_PATH.is_file() or not DEMO_PATH.is_file() else DEMO_PATH
    st.set_page_config(page_title=TITLE, layout="wide")
    st.title(TITLE)
    st.caption(f"{SYMBOL} · {MARKET_LABEL} · {INTERVAL.upper()} ｜ 时间均为北京时间")
    mode_index = int(st.query_params.get("view") == "simulation")
    if st.radio("工作区", ("行情回放", "AI 自动模拟"), index=mode_index, horizontal=True) == "AI 自动模拟":
        if st.radio("模拟方式", ("历史模拟", "小时自动模拟"), horizontal=True) == "历史模拟":
            show_historical_simulation(args.csv or default_path)
        else:
            show_hourly_simulation()
        return

    market_source = (SYMBOL, INTERVAL)
    if st.session_state.get("market_source") != market_source:
        st.session_state["market_source"] = market_source
        st.session_state["csv_path"] = str(args.csv or default_path)
    if st.button("获取最新 K 线", key="refresh_market", help="更新币安行情缓存并切到最新收盘位置。"):
        try:
            with st.spinner("正在获取币安已收盘的 K 线…"):
                updated = refresh_market_cache(CACHE_PATH)
        except (DataError, OSError) as exc:
            st.error(f"更新行情失败。{exc}")
        else:
            st.session_state["csv_path"] = str(CACHE_PATH)
            set_cursor(len(updated) - 1)
            st.success(f"已同步至 {time_label(updated[-1].close_time)} 收盘（北京时间）。")

    with st.expander("本地数据", expanded=not Path(st.session_state["csv_path"]).expanduser().is_file()):
        path_value = st.text_input("CSV 路径", key="csv_path")
        st.code("uv run -m zec_replay fetch\nuv run -m zec_replay demo", language="powershell")
    path = Path(path_value).expanduser()
    try:
        candles = read_csv(path)
    except DataError as exc:
        st.error(str(exc))
        st.info("可点击「获取最新 K 线」下载币安数据，或填写本地 CSV 路径。")
        return

    if path.resolve() == DEMO_PATH:
        st.warning("当前显示构造的演示数据。")
    replay_warmup = st.toggle("回放更早的缓存", key="replay_warmup")
    range_label = "回放全部缓存" if replay_warmup else f"回放最近 {REPLAY_MONTHS} 个月"
    st.caption(f"缓存 {len(candles):,} 根 · 截止 {time_label(candles[-1].close_time)} · {range_label}")
    first = 0 if replay_warmup else replay_start(candles)
    last = len(candles) - 1
    identity = (path.resolve(), candles[0].open_time, candles[-1].close_time)
    if st.session_state.get("dataset") != identity or "cursor" not in st.session_state:
        st.session_state["dataset"] = identity
        set_cursor(last)
    elif st.session_state["cursor"] < first:
        set_cursor(first)

    before, slider, after = st.columns([1, 8, 1], vertical_alignment="bottom")
    before.button("上一根", disabled=st.session_state["cursor"] == first,
                  on_click=set_cursor, args=(st.session_state["cursor"] - 1,), width="stretch")
    after.button("下一根", disabled=st.session_state["cursor"] == last,
                 on_click=set_cursor, args=(st.session_state["cursor"] + 1,), width="stretch")
    if first == last:
        current = first
        slider.write(f"回放收盘时间 · {time_label(candles[first].close_time)}")
    else:
        current = slider.select_slider("回放收盘时间（北京时间）", options=range(first, last + 1), key="cursor",
                                       format_func=lambda index: time_label(candles[index].close_time))

    view = replay_window(candles, current)
    view_start = current + 1 - len(view)
    chart, details = st.columns([2, 1], gap="large")
    with chart:
        candle = view[-1]
        change, amplitude = candle_percentages(candle, candles[current - 1].close if current else None)
        with st.container(horizontal=True, vertical_alignment="center"):
            st.subheader(time_label(candle.close_time), width="content")
            for label, value in (("开盘", candle.open), ("最高", candle.high), ("最低", candle.low),
                                 ("收盘", candle.close), ("成交量", candle.volume)):
                st.markdown(f"{label} **{price(value)}**", width="content")
            st.markdown(f"涨跌幅 **{change}**", width="content")
            st.markdown(f"振幅 **{amplitude}**", width="content")
        previous_view_close = candles[view_start - 1].close if view_start else None
        st.plotly_chart(make_chart(view, previous_view_close), width="stretch")
        st.caption(f"图中显示最近 {len(view)} 根 K 线。悬停可查看收盘时间和行情数据。")
    with details:
        daily = completed_daily_window(candles, current)
        show_daily_context(daily, view[-1].close)
        show_description(view, daily)


if __name__ == "__main__":
    main()
