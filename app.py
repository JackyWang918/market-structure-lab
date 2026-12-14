import argparse
import sqlite3
from bisect import bisect_left, bisect_right
from datetime import UTC, datetime, timedelta
from html import escape
from itertools import pairwise
from math import isfinite
from pathlib import Path

import plotly.graph_objects as go
import streamlit as st

from zec_replay.backtest import INITIAL_EQUITY, run_backtest
from zec_replay.config import (
    BAR_DURATION, CACHE_PATH, CHART_BARS, DEMO_PATH, DISPLAY_ZONE, INTERVAL, MARKET_LABEL, RANGE_EDGE_FRACTION,
    SYMBOL, TITLE,
)
from zec_replay.daily_dashboard import show_daily_market
from zec_replay.data import (
    Candle, DataError, _download_range, completed_daily_window, normalize, read_csv, refresh_market_cache, replay_window,
)
from zec_replay.deepseek import (
    DeepSeekError, Position, Review, load_review, market_payload, read_config, request_review, review_key,
    save_review,
)
from zec_replay.entry_review import evidence_lines, recent_entry_reviews
from zec_replay.evidence import Breakout, check_reference_range
from zec_replay.hourly import hourly_simulation
from zec_replay.live import (
    CLOSE_DELAY, POSITION_LEVERAGE, POSITION_QUANTITY, hour_open, live_monitor, position_policy_issues,
)
from zec_replay.live_structure import (
    close_check_lines, live_structure_context, previous_range_comparison, registration_issue_line,
)
from zec_replay.live_history_table import live_history_table
from zec_replay.news import FED, FED_RSS, read_source
from zec_replay.news_translation import NewsCardTranslations, localized_news_card, localized_news_text
from zec_replay.price_action import describe_price_action
from zec_replay.scoring import DIRECTION_THRESHOLD, score_replay
from zec_replay.simulator import (
    LEDGER_PATH, Decision, Run, SimulationError, advance, create_run, list_runs, recent_decisions,
)
from zec_replay.worker_status import worker_running

TRADE_MARKERS = {
    "开多": ("triangle-up", "#38BFA8"),
    "开空": ("triangle-down", "#F47F82"),
    "平多": ("x", "#FFC66E"),
    "平空": ("x", "#79BCFF"),
    "反手": ("diamond", "#C79CFF"),
}
LIVE_SIDE_LABELS = {"LONG": "多单", "SHORT": "空单", "FLAT": "空仓"}
LIVE_ORDER_LABELS = {
    "FILLED": "已成交", "NEW": "已受理", "PARTIALLY_FILLED": "部分成交", "SUBMITTING": "正在提交",
    "SKIPPED": "未发送", "UNKNOWN": "状态待核对", "REJECTED": "已拒绝", "CANCELED": "已撤销",
    "NOT_FOUND": "未查到委托", "EXPIRED": "已过期", "EXPIRED_IN_MATCH": "已过期",
}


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


def make_simulation_chart(candles: tuple[Candle, ...], decisions: list[Decision]) -> go.Figure:
    chart = make_chart(candles)
    fills = {label: [] for label in TRADE_MARKERS}
    by_open_time = {candle.open_time: candle for candle in candles}
    for decision in reversed(decisions):
        candle = by_open_time.get(decision.fill_time)
        if candle is None or decision.fill_price is None:
            continue
        before, after = decision.holding.position, decision.after_fill.position
        if before == Position.FLAT:
            label = "开多" if after == Position.LONG else "开空"
        elif after == Position.FLAT:
            label = "平多" if before == Position.LONG else "平空"
        else:
            label = "反手"
        fills[label].append((
            # The chart labels candles by their close, even when a fill occurred at the open.
            local_time(candle.close_time), decision.fill_price,
            [decision.review.assessment.action, price(decision.fill_price), time_label(candle.open_time)],
        ))
    for label, points in fills.items():
        if not points:
            continue
        x, y, details = zip(*points)
        symbol, color = TRADE_MARKERS[label]
        chart.add_trace(go.Scatter(
            x=x, y=y, mode="markers", name=label, customdata=details,
            marker=dict(symbol=symbol, color=color, size=13, line=dict(color="#121C26", width=1)),
            hovertemplate="%{customdata[0]}<br>模拟成交价 %{customdata[1]}"
                          "<br>成交时间 %{customdata[2]}（北京时间）<extra></extra>",
        ))
    if len(chart.data) > 1:
        chart.data[0].showlegend = False
        chart.update_layout(legend=dict(orientation="h", x=0, y=1.02, yanchor="bottom"))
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


def show_replay_scores(candles: tuple[Candle, ...], cursor: int) -> None:
    indicator, structure = score_replay(candles, cursor)
    st.subheader("收盘评分")
    st.caption(f"两项独立评分 · ≥+{DIRECTION_THRESHOLD} 看多 · ≤−{DIRECTION_THRESHOLD} 看空 · 中间为无方向")
    columns = st.columns(2)
    for column, label, score in zip(columns, ("指标评分", "价格结构评分"), (indicator, structure)):
        with column.container(border=True):
            st.markdown(f"#### {label}")
            if score.points is None:
                st.markdown(f"**{score.direction}**")
            else:
                st.markdown(f"**{score.direction}** · {score.points:+d} 分（−{score.max_points} 至 +{score.max_points}）")
            for item in score.items:
                points = f" · {item.points:+d} 分" if item.points is not None else ""
                st.markdown(f"**{item.label}{points}** · {item.reading}")
                st.caption(item.explanation)


def clear_replay_page() -> None:
    st.session_state.pop("replay_page_start", None)


def set_cursor(index: int) -> None:
    clear_replay_page()
    st.session_state["cursor"] = index


def set_replay_page(start: int, end: int) -> None:
    st.session_state["replay_page_start"] = start
    st.session_state["cursor"] = end


def show_simulation_run(run: Run, candles: tuple[Candle, ...], ledger: Path) -> None:
    records = recent_decisions(run, path=ledger, limit=CHART_BARS + 1)
    if not records:
        st.info("模拟从空仓开始，首根 K 线分析完成后将在这里显示。")
        return

    latest = records[0]
    holding = latest.after_fill
    st.markdown(f"**当前仓位 · {holding.position} {holding.size}**")
    if holding.entry_price is not None:
        st.caption(f"开仓价 {price(holding.entry_price)}")
    if holding.entry_setup:
        setup = holding.entry_setup
        st.caption(f"入场结构 · {setup.kind}　收盘失效位 · {price(setup.invalidation.price)}")
    if latest.order and latest.fill_time is None:
        st.caption(f"待成交 · {latest.review.assessment.action}，读取下一根 K 线后按其开盘价记账。")
    chart, detail = st.columns([2, 1], gap="large")
    cursor = bisect_left(candles, latest.stamp, key=lambda candle: candle.close_time)
    if cursor < len(candles) and candles[cursor].close_time == latest.stamp:
        if cursor + 1 < len(candles) and candles[cursor + 1].open_time == latest.fill_time:
            cursor += 1
        chart.plotly_chart(make_simulation_chart(replay_window(candles, cursor), records), width="stretch")
    with detail:
        st.subheader("最近一次决策")
        st.caption(f"{time_label(latest.stamp)} 北京时间")
        st.markdown(f"**{latest.review.structure} · {latest.review.assessment.action}**")
        st.text(latest.review.assessment.reason)
        for reference in latest.review.assessment.references:
            st.caption(f"{reference.time} · {reference.field} {price(reference.price)}")
    st.subheader("模拟记录")
    rows = []
    for item in records[:CHART_BARS]:
        assessment = item.review.assessment
        after_fill = item.after_fill
        action = assessment.action
        if action != assessment.action_with_entry_size:
            action = f"{action}（依据写轻仓）"
        rows.append({
            "决策时间": time_label(item.stamp),
            "分析前仓位": item.holding.position.value,
            "AI 动作": action,
            "成交价": price(item.fill_price) if item.fill_price is not None else ("待成交" if item.order else "—"),
            "成交后仓位": " · ".join(filter(None, (after_fill.position.value, after_fill.size))),
            "场景": item.review.structure,
            "依据": assessment.reason,
        })
    headers = "".join(f'<th scope="col">{escape(header)}</th>' for header in rows[0])
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(value)}</td>" for value in row.values()) + "</tr>"
        for row in rows
    )
    st.html(f"""
        <style>
            .simulation-records {{
                max-height: 32rem;
                overflow: auto;
                border: 1px solid var(--st-border-color, #80808055);
                border-radius: 0.5rem;
            }}
            .simulation-records table {{
                width: 100%;
                min-width: 48rem;
                table-layout: fixed;
                border-spacing: 0;
                font-size: 0.875rem;
                line-height: 1.5;
            }}
            .simulation-records th, .simulation-records td {{
                box-sizing: border-box;
                padding: 0.55rem 0.65rem;
                text-align: left;
                vertical-align: top;
                border-bottom: 1px solid var(--st-border-color, #80808055);
                white-space: normal;
                overflow-wrap: anywhere;
            }}
            .simulation-records th {{
                position: sticky;
                top: 0;
                background: var(--st-secondary-background-color, Canvas);
            }}
            .simulation-records th:first-child {{ width: 14%; }}
            .simulation-records th:nth-child(2),
            .simulation-records th:nth-child(4),
            .simulation-records th:nth-child(5) {{ width: 8%; }}
            .simulation-records th:nth-child(3) {{ width: 10%; }}
            .simulation-records th:nth-child(6) {{ width: 18%; }}
        </style>
        <div class="simulation-records" role="region" aria-label="模拟记录" tabindex="0">
            <table aria-label="模拟记录">
                <thead><tr>{headers}</tr></thead>
                <tbody>{body}</tbody>
            </table>
        </div>
    """)


def show_historical_simulation(default_path: Path) -> None:
    source = Path(st.text_input("模拟行情 CSV", value=str(default_path), key="simulation_csv")).expanduser()
    try:
        candles = read_csv(source)
        runs = list_runs(source, path=LEDGER_PATH)
    except (DataError, OSError, sqlite3.Error) as exc:
        st.error(str(exc))
        return

    choices = range(len(candles))
    example = next((index for index in choices if time_label(candles[index].close_time) == "2026-10-14 22:00"), 0)
    with st.expander("新建历史模拟", expanded=not runs):
        initial = st.selectbox(
            "首根决策 K 线（北京时间）", choices, index=example,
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


@st.cache_data(max_entries=CHART_BARS)
def live_chart_candles(cutoff: datetime) -> tuple[Candle, ...]:
    start = cutoff - CHART_BARS * BAR_DURATION
    candles = normalize(_download_range(start, cutoff, symbol=SYMBOL), cutoff)
    if candles[-1].close_time != cutoff:
        raise DataError("对应的小时收盘行情暂不可用。")
    return candles


def live_fill_price(order: dict) -> float | None:
    try:
        average = float(order.get("average_price"))
        quantity = float(order.get("executed_quantity"))
    except (TypeError, ValueError):
        return None
    return average if isfinite(average) and average > 0 and isfinite(quantity) and quantity > 0 else None


@st.cache_data(ttl=900)
def official_chart_news() -> tuple[dict, ...]:
    items, _ = read_source(FED, FED_RSS, timeout=5)
    return tuple({
        "source": item.source, "title": item.title, "url": item.url, "summary": item.summary,
        "published": item.published.isoformat(), "archive": True,
    } for item in items if item.published is not None)


@st.cache_resource
def news_card_translations() -> NewsCardTranslations:
    return NewsCardTranslations()


def news_review_pending(news: dict) -> bool:
    if not news.get("review_pending"):
        return False
    frozen = datetime.fromisoformat(news["frozen"])
    return datetime.now(frozen.tzinfo) < frozen + timedelta(minutes=2)


def group_chart_news(
    candles: tuple[Candle, ...], records: list[tuple[str, dict]], archive: tuple[dict, ...],
) -> dict[datetime, list[dict]]:
    closes = [candle.close_time for candle in candles]
    articles = {}
    for hour, report in records:
        if datetime.fromisoformat(hour) <= closes[-1]:
            news = report.get("news") or {}
            cards = (news.get("review") or {}).get("cards", {})
            pending = news_review_pending(news)
            for item in news.get("items", ()):
                url = item["url"]
                card = cards.get(item["id"])
                if url not in articles:
                    articles[url] = {**item, "card": card, "review_pending": pending}
                elif card and not articles[url]["card"] and all(
                    item.get(field) == articles[url].get(field) for field in ("title", "summary")
                ):
                    articles[url]["card"] = card
    for item in archive:
        articles.setdefault(item["url"], item)

    groups: dict[datetime, list[dict]] = {}
    for item in articles.values():
        stamp = datetime.fromisoformat(item.get("published") or item["seen"])
        index = bisect_right(closes, stamp)
        if index < len(candles) and candles[index].open_time <= stamp:
            groups.setdefault(closes[index], []).append(item)
    for items in groups.values():
        items.sort(key=lambda item: datetime.fromisoformat(item.get("published") or item["seen"]))
    return groups


def make_live_chart(
    candles: tuple[Candle, ...], records: list[tuple[str, dict]],
    candle_news: dict[datetime, list[dict]] | None = None,
) -> go.Figure:
    chart = make_chart(candles)
    fills = {name: [] for name in TRADE_MARKERS if name != "反手"}
    visible_hours = {candle.close_time for candle in candles}
    for hour, report in reversed(records):
        stamp = datetime.fromisoformat(hour)
        if stamp not in visible_hours:
            continue
        order = report.get("order", {})
        average = live_fill_price(order)
        if average is None:
            continue
        label = order.get("action")
        if label == "全平":
            positions = [item for item in report.get("positions", ()) if item["symbol"] == SYMBOL]
            if len(positions) != 1:
                continue
            label = "平多" if positions[0]["side"] == "LONG" else "平空"
        if label in fills:
            fills[label].append((local_time(stamp), average, [
                price(average), order["executed_quantity"], time_label(stamp),
            ]))
    for label, points in fills.items():
        if not points:
            continue
        x, y, details = zip(*points)
        symbol, color = TRADE_MARKERS[label]
        chart.add_trace(go.Scatter(
            x=x, y=y, mode="markers", name=label, customdata=details,
            marker=dict(symbol=symbol, color=color, size=13, line=dict(color="#121C26", width=1)),
            hovertemplate="币安成交均价 %{customdata[0]}<br>成交量 %{customdata[1]} ETH"
                          "<br>决策时间 %{customdata[2]}（北京时间）<extra>%{fullData.name}</extra>",
        ))
    if candle_news:
        news_bars = [candle for candle in candles if candle.close_time in candle_news]
        gap = (max(candle.high for candle in candles) - min(candle.low for candle in candles)) * 0.035
        labels = [f"{len(items)} 条 · " + "、".join(escape(source) for source in dict.fromkeys(item["source"] for item in items))
                  for candle in news_bars if (items := candle_news[candle.close_time])]
        chart.add_trace(go.Scatter(
            x=[local_time(candle.close_time) for candle in news_bars],
            y=[candle.high + gap for candle in news_bars],
            customdata=[candle.close_time.isoformat() for candle in news_bars],
            text=labels, name="新闻", mode="markers",
            marker=dict(symbol="circle", color="#F5BC6B", size=10, line=dict(color="#121C26", width=1)),
            hovertemplate="%{text}<extra>新闻</extra>",
        ))
    if len(chart.data) > 1:
        chart.data[0].showlegend = False
        chart.update_layout(legend=dict(orientation="h", x=0, y=1.02, yanchor="bottom"))
    return chart


def live_record_row(hour: str, report: dict) -> dict:
    positions = [item for item in report.get("positions", ()) if item["symbol"] == SYMBOL]
    result = report.get("results", {}).get(SYMBOL, {})
    assessments = result.get("assessments", ())
    order = report.get("order", {})
    average = live_fill_price(order)
    error = report.get("error") or result.get("error")
    action = "分析中" if report.get("pending") else "分析失败" if error else " / ".join(item["action"] for item in assessments)
    holding = " / ".join(f"{LIVE_SIDE_LABELS[item['side']]} {item['quantity']} ETH" for item in positions)
    reasons = " / ".join(item["reason"] for item in assessments)
    comparison = result.get("previous_range_comparison")
    if comparison and (comparison["上轮位置"], comparison["本轮位置"]) != ("区间内", "区间内"):
        reasons = f"{live_comparison_line(comparison)}\n{reasons}"
    execution = []
    for item in assessments:
        if check := item.get("close_check"):
            execution.append(close_check_lines(check)[0].removeprefix("结构核验 · "))
            if issue := registration_issue_line(check):
                execution.append(issue)
    return {
        "决策时间（北京时间）": time_label(datetime.fromisoformat(hour)),
        "分析前仓位": holding or ("空仓" if "positions" in report else "—"),
        "决策动作": action or "—",
        "成交均价": price(average) if average is not None else "—",
        "委托结果": LIVE_ORDER_LABELS.get(order.get("status"), "—"),
        "行情依据": error or reasons or "—",
        "执行核验": "\n".join(execution) or "—",
    }


def select_live_record() -> None:
    selected = st.session_state.get("live_records_table", {}).get("hour")
    if isinstance(selected, str):
        st.session_state["live_record_hour"] = selected


def follow_latest_live_record() -> None:
    st.session_state.pop("live_record_hour", None)


def show_news_events(events: list[dict]) -> None:
    for event in events:
        st.subheader(localized_news_text(event["title"]) or "新闻事件")
        st.caption(f"{event['status']} · 与 ETH 的关联程度为{event['relevance']}")
        if fact := localized_news_text(event["fact"]):
            st.text(fact)
        if why_eth := localized_news_text(event["why_eth"]):
            st.text(f"与 ETH 的关系 · {why_eth}")
        if event["event_time"]:
            time_zh = localized_news_text(event.get("event_time_zh")) or localized_news_text(event["event_time"])
            st.caption(f"事件时间 · {time_zh}" if time_zh else "事件时间见来源原文。")
        if follow_up := localized_news_text(event["follow_up"]):
            st.text(f"待核实 · {follow_up}")
        st.caption("引用新闻 · " + "、".join(event["source_ids"]))


def show_news_card(item: dict, card: dict | None = None, *, pending: bool = False) -> None:
    title = item["title"]
    summary = item.get("summary") or ""
    if summary == title:
        summary = ""
    localized = localized_news_card(card or item, has_summary=bool(summary))
    message = "简体中文译文正在生成。"
    if not localized and not pending:
        config = read_config()
        if config.api_key:
            future = news_card_translations().get(config, title, summary)
            if future and future.done():
                try:
                    localized = future.result()
                except DeepSeekError:
                    message = "简体中文译文暂不可用，可查看原文。"
        else:
            message = "简体中文译文暂不可用，可查看原文。"
    if localized:
        st.text(localized["title"])
        if localized["summary"] and localized["summary"] != localized["title"]:
            st.text(localized["summary"])
        return
    if title_zh := localized_news_text(title):
        st.text(title_zh)
    st.caption(message)


def show_live_news(news: dict) -> None:
    with st.expander("新闻分析（仅供复核）", expanded=True):
        st.caption(f"新闻截止于 {time_label(datetime.fromisoformat(news['frozen']))}（北京时间）")
        for source, status in news["sources"].items():
            st.caption(f"{source} · {status}")
        if news.get("pending_fomc"):
            st.info("FOMC 决议已安排发布，结果待确认。")
        if error := news.get("review_error"):
            st.warning(error)
        pending = news_review_pending(news)
        if pending:
            st.caption("新闻正在独立整理，下单判断无需等待。")
        elif news.get("review_pending"):
            st.caption("当时的新闻解读未保存，可查看逐条译文。")
        review = news.get("review") or {}
        if review:
            if summary := localized_news_text(review["summary"]):
                st.text(summary)
            show_news_events(review.get("events", []))
            if "entries" in review:
                st.caption("历史记录沿用当时的新闻与 K 线解读。")
        elif not news["items"] and any(status == "已取得" for status in news["sources"].values()):
            st.caption("已返回的来源没有筛选到相关快讯。")
        entries = {item["id"]: item for item in review.get("entries", ())}
        for item in news["items"]:
            times = []
            for key, label in (("published", "来源发布时间"), ("seen", "本轮取得时间")):
                if stamp := item.get(key):
                    times.append(f"{label} {time_label(datetime.fromisoformat(stamp))}")
            st.caption(" · ".join((item["id"], item["source"], item["category"], *times)))
            show_news_card(item, (review.get("cards") or {}).get(item["id"]), pending=pending)
            st.link_button(f"查看 {item['id']} 原文", item["url"])
            if entry := entries.get(item["id"]):
                legacy_detail = " · ".join(filter(None, map(localized_news_text, (entry["reaction"], entry["reason"]))))
                if legacy_detail:
                    st.text(legacy_detail)
                if reference := entry.get("reference"):
                    st.caption(f"事件后 K 线 · {reference['time']} · {reference['field']} {price(reference['price'])}")


def show_chart_news(hour: datetime, items: list[dict]) -> None:
    with st.expander(f"{time_label(hour)} 收盘 K 线对应新闻（北京时间）", expanded=True):
        for item in items:
            stamp = datetime.fromisoformat(item.get("published") or item["seen"])
            time_kind = "源时间" if item.get("published") else "取得时间"
            origin = " · 官方历史补充" if item.get("archive") else ""
            st.caption(f"{item['source']} · {time_kind} {time_label(stamp)}{origin}")
            show_news_card(item, item.get("card"), pending=bool(item.get("review_pending")))
            st.link_button("查看原文", item["url"])


def show_live_structure(structure: dict) -> None:
    trend = structure["趋势"]
    st.markdown(f"**{trend['周期']}趋势** · {trend['方向']}")
    st.caption(f"{trend['起止'][0]} 至 {trend['起止'][1]} · 首尾收盘差 {trend['首尾收盘差']:+,.2f} USDT")
    short_range = structure["前8小时区间"]
    position = {"区间内": "区间内", "上方": "区间上方", "下方": "区间下方"}[short_range["当前收盘相对区间"]]
    st.markdown(f"**前 8 小时区间** · {price(short_range['低'])}–{price(short_range['高'])} · "
                f"当前收盘在{position}")


def live_comparison_line(comparison: dict) -> str:
    prior = comparison["上轮区间"]
    return (f"{comparison['变化']}（{price(prior['低'])}–{price(prior['高'])}）"
            f" · 上轮 {price(comparison['上轮收盘'])} → 本轮 {price(comparison['本轮收盘'])}")


def show_live_decision(report: dict, *, in_progress: bool, candles: tuple[Candle, ...] = ()) -> None:
    if report.get("pending"):
        st.info("正在获取持仓并生成分析。" if in_progress else "该小时检查未完成。")
        return
    if error := report.get("error"):
        st.error(error)
        if news := report.get("news"):
            show_live_news(news)
        return
    st.caption(f"仓位快照于 {time_label(datetime.fromisoformat(report['checked']))} 获取")
    positions = [item for item in report["positions"] if item["symbol"] == SYMBOL]
    configuration = report.get("configuration")
    if configuration:
        margin = "逐仓" if configuration["margin_type"] == "ISOLATED" else "全仓"
        st.caption(f"币安实际配置 · {margin} · {configuration['leverage']}×")
    elif error := report.get("configuration_error"):
        st.warning(f"保证金模式和杠杆暂不可核对。{error}")
    else:
        st.caption("本条历史记录按当时的退出规则生成。")
    for issue in position_policy_issues(configuration, positions):
        st.warning(issue)
    if positions:
        for item in positions:
            st.caption(f"分析前仓位 · {LIVE_SIDE_LABELS[item['side']]} {item['quantity']} ETH · "
                       f"入场 {price(float(item['entryPrice']))} · 标记价 {price(float(item['markPrice']))}")
            st.caption(f"强平价 {price(float(item['liquidationPrice']))} · 未实现盈亏 {price(float(item['unRealizedProfit']))} USDT")
    else:
        st.caption(f"分析前仓位 · {SYMBOL} 空仓")
    if result := report["results"].get(SYMBOL):
        if error := result.get("error"):
            st.warning(error)
        assessments = result.get("assessments", ())
        if assessments:
            if structure := result.get("structure"):
                show_live_structure(structure)
            elif structure := live_structure_context(candles):
                show_live_structure(structure)
                st.caption("趋势与区间按该小时行情补算，原决策保持不变。")
            saved_comparison = result.get("previous_range_comparison")
            if comparison := saved_comparison or previous_range_comparison(candles):
                st.markdown(f"**上轮区间对照** · {live_comparison_line(comparison)}")
                if not saved_comparison:
                    st.caption("对照按当时已收盘的 K 线补算。")
        for item in assessments:
            st.markdown(f"**{LIVE_SIDE_LABELS[item['side']]} · {item['action']}**")
            st.caption("AI 行情依据")
            st.text(item["reason"])
            if check := item.get("close_check"):
                for line in close_check_lines(check):
                    st.caption(line)
                if proposed := item.get("proposed_action"):
                    st.warning(f"AI 提议{proposed}，未通过结构核验。")
                with st.expander("AI 后续观察条件（仅供参考）"):
                    st.text(item["condition"])
                    if ref := item["reference"]:
                        st.caption(f"模型引用 · {ref['time']} · {ref['field']} {price(ref['price'])}")
            else:
                st.text(item["condition"])
                if ref := item["reference"]:
                    st.caption(f"K 线依据 · {ref['time']} · {ref['field']} {price(ref['price'])}")
    if order := report.get("order"):
        st.markdown(f"**币安委托 · {LIVE_ORDER_LABELS.get(order['status'], order['status'])}**")
        if identifier := order.get("order_id"):
            st.caption(f"订单号 {identifier} · 成交 {order.get('executed_quantity')} ETH · 均价 {order.get('average_price')}")
        if message := order.get("message"):
            st.text(message)
    if news := report.get("news"):
        show_live_news(news)


def show_entry_reviews() -> None:
    try:
        entries = recent_entry_reviews(live_monitor.ledger, limit=20)
    except (OSError, sqlite3.Error) as exc:
        st.warning(f"开仓复盘暂不可读。{exc}")
        return
    if not entries:
        return
    st.subheader("开仓复盘")
    st.caption("时间为币安实际成交时间（北京时间）。这里只看成交时已收盘的行情，不影响实盘决策。")
    for index, item in enumerate(entries):
        stamp = datetime.fromtimestamp(item["fill_ms"] / 1000, UTC).astimezone(DISPLAY_ZONE)
        source = "手动开仓" if item["source"] == "manual" else "外部开仓或加仓"
        side = "多" if item["side"] == "LONG" else "空"
        label = f"{stamp:%Y-%m-%d %H:%M:%S} · {source} · {side} {item['quantity']} ETH · {item['price']} USDT"
        with st.expander(label, expanded=index == 0):
            if item.get("review"):
                st.markdown("**AI 复盘**")
                st.text(item["review"])
            if item.get("data_error"):
                st.warning(item["data_error"])
            for line in evidence_lines(item.get("facts", [])):
                st.text(line)
            st.caption(f"对应小时收盘 · {time_label(datetime.fromisoformat(item['review_hour']))}")
            if item.get("order_id"):
                st.caption(f"币安订单号 {item['order_id']} · 成交编号 {item['trade_id']}")


@st.fragment(run_every=15)
def show_live_monitor(*, read_only: bool = False) -> None:
    st.subheader("币安实盘持仓监控")
    running, pausing, error = live_monitor.status()
    external = False
    status_error = None
    if not running:
        try:
            external = worker_running(live_monitor.ledger)
        except (OSError, sqlite3.Error) as exc:
            status_error = f"暂时无法检查小时监控状态。{exc}"
    mode = ("只读查看" if read_only else "由后台服务管理" if external else
            "AI 自动开仓与全平" if live_monitor.execute_orders else "仅分析")
    st.caption(f"{SYMBOL} 永续合约 · 每小时分析 · {mode}")
    st.markdown(f"**仓位规则** · 逐仓 · {POSITION_LEVERAGE}× · 开仓固定 {POSITION_QUANTITY} ETH · 同时只持一边 · 退出全平")
    if read_only:
        st.caption("此页面读取实盘记录，实盘监控由原服务管理。")
    if external:
        st.caption("后台小时监控正在运行 · 每小时检查一次")
    if status_error:
        st.warning(status_error)
    if not read_only and not external:
        with st.container(horizontal=True, vertical_alignment="center"):
            if running:
                st.markdown("本轮结束后暂停" if pausing else "运行中 · 每小时检查一次", width="content")
                if st.button("暂停实盘监控", disabled=pausing):
                    live_monitor.pause()
                    st.rerun()
            else:
                st.markdown("此服务的小时监控未运行", width="content")
                can_start = not status_error and callable(getattr(live_monitor, "worker_running", None))
                if st.button("启动实盘监控", disabled=not can_start):
                    live_monitor.start()
                    st.rerun()
        if not running and not status_error and not can_start:
            st.caption("页面仍在使用旧版监控组件。重启页面服务后可在此启动监控。")
        with st.expander("密钥配置"):
            st.write("在项目的本地 .env 填写下列配置，已有 DeepSeek Key 可继续使用。")
            st.code("BINANCE_API_KEY=\nBINANCE_API_SECRET=\nDEEPSEEK_API_KEY=", language="dotenv")
            st.caption(f"DeepSeek 接收 {SYMBOL} 的公开 K 线及对应仓位方向、数量、入场价、标记价和强平价。")
    if error:
        st.error(error)
    notices_running, notices_error = live_monitor.notification_status()
    if notices_running:
        st.caption("企业微信成交通知 · 北京时间 00:00–08:00 静默，08:00 后补发")
    if notices_error:
        st.warning(f"企业微信通知暂未完成。{notices_error}")
    try:
        records = live_monitor.recent(limit=CHART_BARS)
    except (OSError, sqlite3.Error) as exc:
        st.error(f"实盘记录暂不可读。{exc}")
        return
    if not records:
        st.info("首轮小时检查完成后，将在这里显示决策和成交记录。")
        show_entry_reviews()
        return

    by_hour = dict(records)
    latest_hour = records[0][0]
    latest_due = hour_open(datetime.now(UTC) - CLOSE_DELAY)
    boundaries = [latest_due + BAR_DURATION, *(datetime.fromisoformat(hour) for hour in by_hour)]
    missing = []
    for newer, older in pairwise(boundaries):
        start, end = older + BAR_DURATION, newer - BAR_DURATION
        if start <= end:
            missing.append(time_label(start) if start == end else f"{time_label(start)} 至 {time_label(end)}")
    due_key = latest_due.isoformat()
    if (datetime.fromisoformat(latest_hour) < latest_due
            and st.session_state.get("live_missing_notice_hour") != due_key):
        st.session_state["live_missing_notice_hour"] = due_key
        st.toast(f"{time_label(latest_due)}（北京时间）暂无实盘记录。", icon="⚠️")
    selected = st.session_state.get("live_record_hour", latest_hour)
    if selected not in by_hour:
        selected = latest_hour
    stamp = datetime.fromisoformat(selected)
    candles = ()
    chart, detail = st.columns([2, 1], gap="large")
    with chart:
        try:
            candles = live_chart_candles(stamp)
        except DataError as exc:
            st.warning(f"K 线暂不可用。{exc}")
        else:
            candle_news = group_chart_news(candles, records, official_chart_news())
            figure = make_live_chart(candles, records, candle_news)
            if candle_news:
                event = st.plotly_chart(figure, width="stretch", key=f"live_chart_{selected}",
                                        on_select="rerun", selection_mode="points")
                news_hours = {hour.isoformat(): hour for hour in candle_news}
                chosen = next((news_hours[point["customdata"]] for point in reversed(event.selection.points)
                               if point.get("curve_number") == len(figure.data) - 1
                               and isinstance(point.get("customdata"), str) and point["customdata"] in news_hours),
                              max(candle_news))
                st.caption("橙点标记该小时内发布或取得的新闻，点击可查看详情。")
                show_chart_news(chosen, candle_news[chosen])
            else:
                st.plotly_chart(figure, width="stretch", key=f"live_chart_{selected}")
                st.caption("当前图表窗口没有可定位的新闻。")
            if any(trace.name in TRADE_MARKERS for trace in figure.data):
                st.caption("成交标记按决策小时定位，价格取币安实际成交均价。")
    with detail:
        st.subheader("最近一次决策" if selected == latest_hour else "历史决策")
        st.caption(f"{time_label(stamp)} 北京时间")
        if "live_record_hour" in st.session_state:
            st.button("回到最新", on_click=follow_latest_live_record)
        show_live_decision(by_hour[selected], in_progress=(running or external) and selected == latest_hour, candles=candles)

    st.subheader("实盘记录")
    st.caption("点击记录，查看当时的 K 线和决策。")
    rows = [(hour, live_record_row(hour, report)) for hour, report in records]
    live_history_table(
        key="live_records_table", on_hour_change=select_live_record,
        data={"columns": list(rows[0][1]), "selected": selected,
              "rows": [{"hour": hour, "values": list(row.values())} for hour, row in rows]},
    )
    if missing:
        with st.expander("查看记录缺口", expanded=False):
            st.caption("以下时段（北京时间）暂无实盘记录。可在「行情回放」同步并查看公开 K 线。")
            for gap in missing:
                st.text(gap)
    show_entry_reviews()


def show_rule_backtest(source: Path) -> None:
    try:
        candles = read_csv(source)
    except DataError as exc:
        st.error(str(exc))
        return

    st.subheader("规则回测")
    st.caption("每根小时 K 线收盘出信号，下一根开盘模拟成交。初始资金 3,000 USDT，1 倍杠杆，普通仓 1 ETH，轻仓 1/3 ETH，单边手续费 0.05%。")
    comparison_start = datetime(2026, 10, 31, 15, tzinfo=DISPLAY_ZONE)
    comparison_end = datetime(2026, 11, 14, 14, tzinfo=DISPLAY_ZONE)
    first, last = candles[0].close_time, candles[-1].close_time
    if first <= comparison_start <= comparison_end <= last:
        start, end = comparison_start, comparison_end
    else:
        start, end = max(first, last - timedelta(days=14) + timedelta(hours=1)), last
    with st.form("rule_backtest_dates"):
        left, right = st.columns(2)
        start_text = left.text_input("开始时间（北京时间）", value=time_label(start), help="格式 YYYY-MM-DD HH:MM")
        end_text = right.text_input("结束时间（北京时间）", value=time_label(end), help="格式 YYYY-MM-DD HH:MM")
        st.form_submit_button("运行规则回测", type="primary")
    try:
        start = datetime.strptime(start_text.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=DISPLAY_ZONE)
        end = datetime.strptime(end_text.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=DISPLAY_ZONE)
    except ValueError:
        st.error("时间格式为 YYYY-MM-DD HH:MM。")
        return
    try:
        result = run_backtest(candles, start, end)
    except ValueError as exc:
        st.error(str(exc))
        return

    stamps, balances = zip(*result.equity)
    st.caption(f"{time_label(stamps[0])} 至 {time_label(stamps[-1])} · {len(stamps):,} 根小时 K 线")
    pnl, fees, drawdown, closed = st.columns(4)
    pnl.metric("扣费净盈亏（USDT）", f"{result.net:+,.2f}", f"{result.net / INITIAL_EQUITY:+.2%}")
    fees.metric("交易手续费（USDT）", f"{result.fees:,.2f}")
    drawdown.metric("最大回撤", f"{result.drawdown_pct:.2f}%")
    wins = sum(trade.net > 0 for trade in result.trades)
    count = len(result.trades)
    closed.metric("平仓笔数", f"{count:,}", f"{wins} 笔盈利" if count else None, delta_color="off")
    if result.holding:
        held = result.holding
        st.caption(f"期末{held.setup.position} {held.setup.quantity:.4g} ETH · 入场价 {price(held.price)} · 浮盈亏 {result.unrealized:+.2f} USDT")
    if result.pending:
        st.caption("最后一根 K 线有待成交信号。")
    if result.insufficient_margin:
        st.caption(f"{result.insufficient_margin} 次开仓因模拟资金不足跳过。")
    curve = go.Figure(go.Scatter(
        x=[local_time(stamp) for stamp in stamps], y=balances, mode="lines",
        line=dict(color="#47CEB1", width=2), hovertemplate="%{x}<br>权益 %{y:,.2f} USDT<extra></extra>",
    ))
    curve.add_hline(y=INITIAL_EQUITY, line_dash="dot", line_color="#708596")
    curve.update_layout(height=300, margin=dict(l=12, r=16, t=15, b=32), yaxis_title="权益（USDT）")
    st.plotly_chart(curve, width="stretch")
    if result.trades:
        st.subheader("交易明细")
        st.dataframe([
            {
                "方向": trade.entry.setup.position.value,
                "数量（ETH）": f"{trade.entry.setup.quantity:.4g}",
                "开仓时间": time_label(trade.entry.opened),
                "开仓价": trade.entry.price,
                "开仓依据": trade.entry.setup.reason,
                "失效位": trade.entry.setup.invalidation,
                "平仓时间": time_label(trade.closed),
                "平仓价": trade.exit_price,
                "平仓依据": trade.reason,
                "扣费盈亏（USDT）": round(trade.net, 2),
            }
            for trade in reversed(result.trades)
        ], hide_index=True, width="stretch")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--live-read-only", action="store_true", help="仅查看实盘记录，不提供监控控制")
    args = parser.parse_args()
    default_path = CACHE_PATH if CACHE_PATH.is_file() or not DEMO_PATH.is_file() else DEMO_PATH
    st.set_page_config(page_title=TITLE, layout="wide")
    st.title(TITLE)
    market_caption = st.empty()
    if args.live_read_only:
        market_caption.caption(f"{SYMBOL} · {MARKET_LABEL} · {INTERVAL.upper()} ｜ 时间均为北京时间")
        show_live_monitor(read_only=True)
        return
    mode_index = {"simulation": 1, "live": 2, "daily": 3}.get(st.query_params.get("view"), 0)
    workspace = st.radio("工作区", ("行情回放", "AI 自动模拟", "实盘监控", "ETH 日线"), index=mode_index, horizontal=True)
    if workspace == "ETH 日线":
        show_daily_market()
        return
    market_caption.caption(f"{SYMBOL} · {MARKET_LABEL} · {INTERVAL.upper()} ｜ 时间均为北京时间")
    if workspace == "实盘监控":
        show_live_monitor()
        return
    if workspace == "AI 自动模拟":
        modes = ("历史模拟", "小时自动模拟", "规则回测")
        selected = st.radio("模拟方式", modes, index=2 if st.query_params.get("mode") == "rules" else 0, horizontal=True)
        if selected == "历史模拟":
            show_historical_simulation(args.csv or default_path)
        elif selected == "小时自动模拟":
            show_hourly_simulation()
        else:
            show_rule_backtest(args.csv or default_path)
        return

    market_source = (SYMBOL, INTERVAL)
    if st.session_state.get("market_source") != market_source:
        st.session_state["market_source"] = market_source
        st.session_state["csv_path"] = str(args.csv or default_path)
    elif "csv_path" not in st.session_state:
        st.session_state["csv_path"] = st.session_state.get("replay_csv_path", str(args.csv or default_path))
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
    # Streamlit clears the input's widget state while another workspace is shown.
    st.session_state["replay_csv_path"] = path_value
    path = Path(path_value).expanduser()
    try:
        candles = read_csv(path)
    except DataError as exc:
        st.error(str(exc))
        st.info("可点击「获取最新 K 线」下载币安数据，或填写本地 CSV 路径。")
        return

    if path.resolve() == DEMO_PATH:
        st.warning("当前显示构造的演示数据。")
    last = len(candles) - 1
    st.caption(f"全部缓存 {len(candles):,} 根 · {time_label(candles[0].close_time)} 至 {time_label(candles[last].close_time)}")
    identity = (path.resolve(), candles[0].open_time, candles[-1].close_time)
    if st.session_state.get("dataset") != identity or "cursor" not in st.session_state:
        st.session_state["dataset"] = identity
        set_cursor(last)

    cursor = st.session_state["cursor"]
    view_start = st.session_state.get("replay_page_start", max(0, cursor + 1 - CHART_BARS))
    previous_page, before, slider, after, next_page = st.columns([1, 1, 7, 1, 1], vertical_alignment="bottom")
    previous_page.button("上一页", disabled=view_start == 0, on_click=set_replay_page,
                         args=(max(0, view_start - CHART_BARS), view_start - 1), width="stretch")
    before.button("上一根", disabled=cursor == 0, on_click=set_cursor, args=(cursor - 1,), width="stretch")
    after.button("下一根", disabled=cursor == last, on_click=set_cursor, args=(cursor + 1,), width="stretch")
    next_page.button("下一页", disabled=cursor == last, on_click=set_replay_page,
                     args=(cursor + 1, min(last, cursor + CHART_BARS)), width="stretch")
    if last == 0:
        current = 0
        slider.write(f"回放收盘时间 · {time_label(candles[0].close_time)}")
    else:
        current = slider.select_slider("回放收盘时间（北京时间）", options=range(len(candles)), key="cursor",
                                       format_func=lambda index: time_label(candles[index].close_time),
                                       on_change=clear_replay_page)

    view = candles[view_start:current + 1]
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
        st.caption(f"本页 {len(view)} 根 K 线 · {time_label(view[0].close_time)} 至 {time_label(candle.close_time)}")
    with details:
        daily = completed_daily_window(candles, current)
        show_daily_context(daily, view[-1].close)
        show_description(view, daily)
    show_replay_scores(candles, current)


if __name__ == "__main__":
    main()
