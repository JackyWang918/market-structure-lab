import argparse
from bisect import bisect_right
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import plotly.graph_objects as go
import streamlit as st

from zec_replay.config import (
    CACHE_PATH, CHART_BARS, DEMO_PATH, DISPLAY_ZONE, INTERVAL, REPLAY_DAYS, SYMBOL, TITLE,
)
from zec_replay.data import Candle, DataError, read_csv
from zec_replay.deepseek import DeepSeekError, Review, market_payload, read_config, request_review
from zec_replay.evidence import Breakout, check_reference_range
from zec_replay.price_action import Direction, WindowDescription, describe_price_action


def local_time(stamp):
    return stamp.astimezone(DISPLAY_ZONE).replace(tzinfo=None)


def time_label(stamp) -> str:
    return local_time(stamp).strftime("%Y-%m-%d %H:%M")


def price(value: float) -> str:
    return f"{value:,.8f}".rstrip("0").rstrip(".")


def make_chart(candles: tuple[Candle, ...]) -> go.Figure:
    chart = go.Figure(go.Candlestick(
        x=[local_time(candle.close_time) for candle in candles],
        open=[candle.open for candle in candles], high=[candle.high for candle in candles],
        low=[candle.low for candle in candles], close=[candle.close for candle in candles],
        hovertext=[f"成交量 {price(candle.volume)}" for candle in candles],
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


def describe_path(description: WindowDescription) -> str:
    if description.direction is None:
        return "目前只有一根 K 线，需要更多数据才能描述整段走势。"
    if description.direction == Direction.RANGE and description.repeated_range:
        return "价格多次回到相近的高位和低位，在同一片区间里反复拉锯。"

    legs = description.legs
    if not legs:
        if description.direction == Direction.UP:
            return "价格在小幅波动中逐步抬高。"
        if description.direction == Direction.DOWN:
            return "价格在小幅波动中逐步走低。"
        return "窗口前后的价格接近，整体以小幅波动为主。"
    if len(legs) == 1:
        leg = legs[0]
        pace = "快速" if leg.fast else "缓慢"
        text = f"这段主要是{pace}{'上行' if leg.rising else '下行'}。"
    elif len(legs) > 4:
        largest = max(legs, key=lambda leg: leg.distance)
        middle = "上冲" if largest.rising else "下探"
        speed = "快速" if largest.fast else "明显"
        latest = "再度上行" if legs[-1].rising else "再次走低"
        text = f"窗口内有几轮涨跌往返，其中有一段{speed}{middle}，右侧{latest}。"
    else:
        largest = max(legs, key=lambda leg: leg.distance)
        phrases = []
        for index, (connector, leg) in enumerate(zip(("先", "随后", "接着", "最后"), legs)):
            if index == 0:
                move = "冲高" if leg.rising else "下探"
            elif leg.rising:
                move = "反弹"
            else:
                move = "下探" if leg is largest and leg.fast else "回落"
            speed = "快速" if leg is largest and leg.fast else ""
            phrases.append(f"{connector}{speed}{move}")
        text = f"{'，'.join(phrases)}。"
    if description.tail_move:
        text += "右侧略有回升。" if description.tail_move > 0 else "右侧略有回落。"
    return text


def show_ai_review(candles: tuple[Candle, ...], breakouts: tuple[Breakout, ...]) -> Review | None:
    config = read_config()
    if not config.api_key:
        st.button("生成 DeepSeek 解读", disabled=True)
        st.caption("在项目的 .env 填写 DEEPSEEK_API_KEY 后刷新页面。")
        return None

    market = market_payload(candles, breakouts)
    key = config.model, sha256(market.encode("utf-8")).digest()
    reviews = st.session_state.setdefault("deepseek_reviews", {})
    label = "重新生成 DeepSeek 解读" if key in reviews else "生成 DeepSeek 解读"
    if st.button(label, key="deepseek_review"):
        try:
            with st.spinner("DeepSeek 正在解读当前窗口…"):
                reviews[key] = request_review(config, market)
        except DeepSeekError as exc:
            st.error(str(exc))
    return reviews.get(key)


def breakout_text(breakout: Breakout, current: Candle) -> str:
    boundary = "前段最高价" if breakout.upward else "前段最低价"
    cross = "站上" if breakout.upward else "跌破"
    reference = f"{boundary} {price(breakout.level)}"
    if breakout.first_close is None:
        return f"{time_label(breakout.first_intrabar.close_time)} 的 K 线仅在盘中{cross}{reference}。"
    if breakout.latest_close_outside:
        location = "仍在前高上方" if breakout.upward else "仍在前低下方"
    else:
        location = "已回到前高或更低" if breakout.upward else "已回到前低或更高"
    return (f"{time_label(breakout.first_close.close_time)} 收盘首次{cross}{reference}。"
            f"当前收盘 {price(current.close)}，{location}。")


def show_description(candles: tuple[Candle, ...], description: WindowDescription) -> None:
    st.subheader("结构描述")
    breakouts = check_reference_range(candles)
    review = show_ai_review(candles, breakouts)
    if review:
        st.markdown("**当前结构**")
        st.text(review.structure)
        if review.highlight:
            st.markdown("**值得注意**")
            st.text(review.highlight)
    else:
        if description.direction is not None:
            heading = description.direction.value
            if description.direction != Direction.RANGE:
                rising = description.direction == Direction.UP
                fast = any(leg.fast for leg in description.legs if leg.rising == rising)
                heading += f" · {'节奏偏急' if fast else '节奏较缓'}"
            st.markdown(f"**{heading}**")
        st.write(describe_path(description))

    high, low = st.columns(2)
    high.metric("窗口最高", price(description.highest.high))
    high.caption(time_label(description.highest.close_time))
    low.metric("窗口最低", price(description.lowest.low))
    low.caption(time_label(description.lowest.close_time))
    if breakouts:
        st.markdown("**关键价位核对**")
        for breakout in breakouts:
            st.write(breakout_text(breakout, candles[-1]))


def set_cursor(index: int) -> None:
    st.session_state["cursor"] = index


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    default_path = CACHE_PATH if CACHE_PATH.is_file() or not DEMO_PATH.is_file() else DEMO_PATH
    st.set_page_config(page_title=TITLE, layout="wide")
    st.title(TITLE)
    st.caption(f"{SYMBOL} · {INTERVAL.upper()} ｜ 阅读当前图表窗口的整体走势 · 时间均为北京时间")

    with st.expander("本地数据", expanded=not (args.csv or default_path).is_file()):
        path_value = st.text_input("CSV 路径", value=str(args.csv or default_path))
        st.code("uv run -m zec_replay fetch\nuv run -m zec_replay demo", language="powershell")
    path = Path(path_value).expanduser()
    try:
        candles = read_csv(path)
    except DataError as exc:
        st.error(str(exc))
        st.info("下载币安数据或生成演示 CSV 后，刷新页面或填写本地 CSV 路径。")
        return

    if path.resolve() == DEMO_PATH:
        st.warning("当前显示构造的演示数据。")
    replay_warmup = st.toggle("回放更早的缓存", key="replay_warmup")
    range_label = "回放全部缓存" if replay_warmup else f"回放最近 {REPLAY_DAYS} 天"
    st.caption(f"缓存 {len(candles):,} 根 · 截止 {time_label(candles[-1].close_time)} · {range_label}")
    boundary = candles[-1].close_time - timedelta(days=REPLAY_DAYS)
    default_first = bisect_right(candles, boundary, key=lambda candle: candle.close_time)
    first = 0 if replay_warmup else default_first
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

    prefix = candles[:current + 1]
    view_start = max(0, current + 1 - CHART_BARS)
    view = prefix[view_start:]
    chart, details = st.columns([2, 1], gap="large")
    with chart:
        st.subheader(time_label(prefix[-1].close_time))
        st.plotly_chart(make_chart(view), width="stretch")
        st.caption(f"图中显示最近 {len(view)} 根 K 线。悬停可查看收盘时间和行情数据。")
    with details:
        show_description(view, describe_price_action(view))


if __name__ == "__main__":
    main()
