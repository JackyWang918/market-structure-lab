import json
import sys
from contextlib import closing
from datetime import timedelta
from html import escape
from threading import Event

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from zec_replay import config, data, deepseek, live, news, news_translation, simulator
from zec_replay.config import BAR_DURATION, CHART_BARS, PROJECT_DIR
from zec_replay.data import read_csv, replay_window, write_csv
from zec_replay.demo import from_closes
from zec_replay.evidence import check_reference_range
from zec_replay.live_structure import live_structure_context
from zec_replay.worker_status import acquire_worker_lock


@pytest.fixture(autouse=True)
def isolate_live_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(live.live_monitor, "ledger", tmp_path / "live_monitor.sqlite3")


def test_description_and_chart_use_the_same_window_ending_at_the_cursor(tmp_path, monkeypatch):
    closes = (300, 20) + (100,) * (CHART_BARS - 12) + tuple(range(101, 113)) + (400,)
    candles = from_closes(closes)
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    assert not page.exception
    assert any(heading.value == "结构描述" for heading in page.subheader)

    index = len(candles) - 2
    page.select_slider(key="cursor").set_value(index - 2).run()
    assert {metric.label: metric.value for metric in page.metric} == {"窗口最高": "301", "窗口最低": "19"}
    assert not any(node.value.startswith("**来回震荡") for node in page.markdown)
    assert {"开盘 **110.35**", "最高 **111**", "最低 **109**", "收盘 **110**", "成交量 **92**",
            "涨跌幅 **+0.92%**", "振幅 **1.83%**"}.issubset(
        node.value for node in page.markdown
    )

    next(button for button in page.button if button.label == "下一根").click().run()
    assert {metric.label: metric.value for metric in page.metric} == {"窗口最高": "112", "窗口最低": "19"}
    next(button for button in page.button if button.label == "下一根").click().run()
    assert not page.exception
    assert not any(node.value.startswith("**整体向上") or "关键价位核对" in node.value for node in page.markdown)
    assert {metric.label: metric.value for metric in page.metric} == {"窗口最高": "113", "窗口最低": "99"}
    spec = json.loads(page.get("plotly_chart")[0].proto.spec)
    (candles_trace,) = spec["data"]
    assert candles_trace["name"] == "K 线"
    assert len(candles_trace["x"]) == CHART_BARS
    assert spec["layout"]["xaxis"]["showspikes"]
    assert spec["layout"]["shapes"][0]["x0"] == candles_trace["x"][-1]
    assert spec["layout"]["hovermode"] == "x unified"
    assert candles_trace["hovertext"][0] == "成交量 104<br>涨跌幅 +400.00%<br>振幅 10.00%"
    assert candles_trace["hovertext"][-1] == "成交量 116<br>涨跌幅 +0.90%<br>振幅 1.80%"

    next(button for button in page.button if button.label == "下一根").click().run()
    assert page.select_slider(key="cursor").value == index + 1
    assert next(metric for metric in page.metric if metric.label == "窗口最高").value == "401"
    assert {"开盘 **400.35**", "最高 **401**", "最低 **399**", "收盘 **400**", "成交量 **128**",
            "涨跌幅 **+257.14%**", "振幅 **1.79%**"}.issubset(
        node.value for node in page.markdown
    )
    next(button for button in page.button if button.label == "上一根").click().run()
    assert page.select_slider(key="cursor").value == index
    assert any(node.value == "收盘 **112**" for node in page.markdown)
    assert {"涨跌幅 **+0.90%**", "振幅 **1.80%**"}.issubset(node.value for node in page.markdown)
    page.select_slider(key="cursor").set_value(1).run()
    assert {"涨跌幅 **-93.33%**", "振幅 **0.67%**"}.issubset(node.value for node in page.markdown)


def test_replay_and_historical_simulation_include_earliest_cached_bar(tmp_path, monkeypatch):
    # The demo begins on January 1, and January plus February 2025 span 59 days.
    window_bars = timedelta(days=59) // BAR_DURATION
    candles = from_closes((100,) * (window_bars + 5))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    monkeypatch.setattr(simulator, "LEDGER_PATH", tmp_path / "simulation.sqlite3")
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    assert not page.exception
    assert any(f"全部缓存 {len(candles):,} 根" in node.value for node in page.caption)
    assert page.select_slider(key="cursor").value == len(candles) - 1
    assert {"涨跌幅 **0.00%**", "振幅 **2.00%**"}.issubset(node.value for node in page.markdown)

    page.select_slider(key="cursor").set_value(0).run()
    assert not page.exception
    assert {metric.label: metric.value for metric in page.metric} == {"窗口最高": "101", "窗口最低": "99"}
    assert not any("若继续下跌" in node.value or "若上涨" in node.value for node in page.markdown)
    assert {"涨跌幅 **—**", "振幅 **—**"}.issubset(node.value for node in page.markdown)
    spec = json.loads(page.get("plotly_chart")[0].proto.spec)
    assert spec["data"][0]["hovertext"] == ["成交量 80<br>涨跌幅 —<br>振幅 —"]
    assert next(button for button in page.button if button.label == "上一根").disabled

    page.radio[0].set_value("AI 自动模拟").run()
    assert not page.exception
    start = next(node for node in page.selectbox if node.label == "首根决策 K 线（北京时间）")
    assert len(start.options) == len(candles)
    assert start.options[0] == "2025-01-01 09:00"


def test_replay_page_buttons_use_adjacent_non_overlapping_windows(tmp_path, monkeypatch):
    candles = from_closes((100,) * (2 * CHART_BARS + 10))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    slider = page.select_slider(key="cursor")
    labels = [option.replace(" ", "T") + ":00" for option in slider.options]

    def shown():
        assert not page.exception
        return json.loads(page.get("plotly_chart")[0].proto.spec)["data"][0]["x"]

    def click(label):
        next(button for button in page.button if button.label == label).click().run()

    slider.set_value(CHART_BARS - 1).run()
    assert shown() == labels[:CHART_BARS]
    click("下一页")
    assert shown() == labels[CHART_BARS:2 * CHART_BARS]
    click("下一页")
    assert shown() == labels[2 * CHART_BARS:]
    assert next(button for button in page.button if button.label == "下一页").disabled
    click("上一页")
    assert shown() == labels[CHART_BARS:2 * CHART_BARS]

    page.select_slider(key="cursor").set_value(CHART_BARS + 6).run()
    assert shown() == labels[7:CHART_BARS + 7]
    click("上一页")
    assert shown() == labels[:7]
    assert next(button for button in page.button if button.label == "上一页").disabled
    click("下一页")
    assert shown() == labels[7:CHART_BARS + 7]


def test_replay_scores_follow_the_cursor_and_ignore_the_chart_page_length(tmp_path, monkeypatch):
    candles = from_closes(200 + index ** 2 / 100 for index in range(145))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()

    def shown_scores():
        assert not page.exception
        return [node.value for node in page.markdown if node.value.startswith("**看多**")]

    latest_scores = ["**看多** · +4 分（−4 至 +4）", "**看多** · +2 分（−4 至 +4）"]
    assert shown_scores() == latest_scores
    page.select_slider(key="cursor").set_value(143).run()
    next(button for button in page.button if button.label == "下一页").click().run()
    assert json.loads(page.get("plotly_chart")[0].proto.spec)["data"][0]["close"] == [candles[-1].close]
    assert shown_scores() == latest_scores
    page.select_slider(key="cursor").set_value(0).run()
    assert not page.exception
    assert sum(node.value == "**历史不足**" for node in page.markdown) == 2


def test_live_history_links_decision_and_chart_with_actual_fills_only(monkeypatch):
    candles = from_closes((100, 103, 105, 107))
    original = [{"symbol": "ETHUSDT", "side": "LONG", "quantity": "0.100", "entryPrice": "103",
                 "markPrice": "105", "liquidationPrice": "90", "unRealizedProfit": "0.2"}]
    records = []
    for index, action in enumerate(("开多", "继续观察", "全平"), start=1):
        hour = candles[index].close_time.isoformat()
        status = ("FILLED", "REJECTED", "FILLED")[index - 1]
        records.insert(0, (hour, {
            "checked": hour, "positions": original if index > 1 else [],
            "results": {"ETHUSDT": {"assessments": [{"side": "LONG" if index > 1 else "FLAT", "action": action,
                                                    "reason": f"reason-{index}", "condition": "condition",
                                                    "reference": None}]}},
            "order": {"action": action, "status": status, "executed_quantity": "0.1" if status == "FILLED" else "0",
                      "average_price": str(candles[index].close)},
        }))
        if index == 2:
            decision = records[0][1]["results"]["ETHUSDT"]["assessments"][0]
            decision.update(proposed_action="全平", close_check={
                "side": "LONG", "status": "not_breached", "close": {"time": "2025-01-01 11:00", "price": 105},
                "level": {"registered_at": "2025-01-01 10:00", "reference": {
                    "time": "2025-01-01 09:00", "field": "低", "price": 99,
                }},
            })
            records[0][1]["order"].update(action="全平", status="SKIPPED")
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: records)
    monkeypatch.setattr(live.live_monitor, "status", lambda: (True, False, None))
    monkeypatch.setattr(data, "_download_range", lambda start, end, *, symbol: candles)
    monkeypatch.setattr(news, "read_source", lambda *args, **kwargs: ((), "已取得"))
    monkeypatch.setattr(sys, "argv", ["app.py"])
    page = AppTest.from_file(PROJECT_DIR / "app.py")
    page.query_params["view"] = "live"
    page.run()
    assert not page.exception
    assert not page.selectbox
    table = json.loads(page.get("bidi_component")[0].proto.json)
    action_column = table["columns"].index("决策动作")
    reason_column = table["columns"].index("行情依据")
    execution_column = table["columns"].index("执行核验")
    assert [item["values"][action_column] for item in table["rows"]] == ["全平", "继续观察", "开多"]
    assert table["rows"][1]["values"][reason_column] == "reason-2"
    assert "收盘未越过失效位" in table["rows"][1]["values"][execution_column]
    assert any(node.value == "reason-3" for node in page.text)

    def traces():
        return json.loads(page.get("plotly_chart")[0].proto.spec)["data"]

    assert [(item["name"], item["y"]) for item in traces()[1:]] == [("开多", [103.0]), ("平多", [107.0])]
    page.session_state["live_record_hour"] = records[1][0]
    page.run()
    assert not page.exception
    assert any(node.value == "历史决策" for node in page.subheader)
    assert any("AI 提议全平，未通过结构核验" in node.value for node in page.warning)
    assert any("小时收盘严格低于 99" in node.value for node in page.caption)
    assert any(node.value == "reason-2" for node in page.text)
    assert traces()[0]["close"] == [100, 103, 105]
    assert [item["name"] for item in traces()[1:]] == ["开多"]
    next(button for button in page.button if button.label == "回到最新").click().run()
    assert any(node.value == "reason-3" for node in page.text)


def test_live_chart_links_news_to_the_hour_after_an_exact_open(monkeypatch):
    st.cache_data.clear()
    st.cache_resource.clear()
    candles = from_closes((100, 103, 105))
    stamp = candles[0].close_time
    news_item = news.NewsItem(news.FED, "Policy statement", "https://www.federalreserve.gov/newsevents/pressreleases/test.htm",
                              stamp, stamp, "货币政策", "Published policy summary.")
    translators = news_translation.NewsCardTranslations()
    credentials = deepseek.DeepSeekConfig("fed-translation-test")
    monkeypatch.setattr(news_translation, "NewsCardTranslations", lambda: translators)
    monkeypatch.setattr(deepseek, "read_config", lambda: credentials)
    monkeypatch.setattr(news_translation, "request_completion", lambda *_: {"title": "貨幣政策聲明", "summary": "已發佈政策摘要。"})
    report = {"checked": candles[-1].close_time.isoformat(), "positions": [], "results": {}}
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: [(report["checked"], report)])
    monkeypatch.setattr(data, "_download_range", lambda start, end, *, symbol: candles)
    monkeypatch.setattr(news, "read_source", lambda *args, **kwargs: ((news_item,), "已取得"))
    monkeypatch.setattr(sys, "argv", ["app.py"])
    page = AppTest.from_file(PROJECT_DIR / "app.py")
    page.query_params["view"] = "live"
    page.run()
    translators.get(credentials, news_item.title, news_item.summary).result(timeout=5)
    page.run()
    assert not page.exception
    chart = json.loads(page.get("plotly_chart")[0].proto.spec)
    marker = chart["data"][-1]
    assert marker["name"] == "新闻"
    assert marker["x"] == [chart["data"][0]["x"][1]]
    assert marker["customdata"] == [candles[1].close_time.isoformat()]
    assert {"货币政策声明", "已发布政策摘要。"}.issubset(node.value for node in page.text)
    assert not {news_item.title, news_item.summary}.intersection(node.value for node in page.text)
    assert any("官方历史补充" in node.value for node in page.caption)


@pytest.mark.parametrize("saved_structure", [False, True])
def test_live_page_separates_trend_location_and_historical_action(monkeypatch, saved_structure):
    st.cache_data.clear()
    path = PROJECT_DIR / "tests" / "fixtures" / "ethusdt_2026-12-11_1100.csv"
    candles = read_csv(path)
    hour = candles[-1].close_time.isoformat()
    result = {"assessments": [{
        "side": "FLAT", "action": "空仓观望", "reason": "当时记录的决策理由。",
        "condition": "等待收盘确认。", "reference": None,
    }]}
    if saved_structure:
        result["structure"] = live_structure_context(candles)
    report = {"checked": hour, "positions": [], "results": {"ETHUSDT": result}}
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: [(hour, report)])
    monkeypatch.setattr(news, "read_source", lambda *args, **kwargs: ((), "已取得"))
    monkeypatch.setattr(sys, "argv", ["app.py", "--live-read-only"])

    def download(*args, **kwargs):
        if saved_structure:
            raise data.DataError("测试行情不可用")
        return candles

    monkeypatch.setattr(data, "_download_range", download)
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    assert not page.exception
    assert {"**近24小时趋势** · 整体向下",
            "**前 8 小时区间** · 1,435.28–1,478.95 · 当前收盘在区间内",
            "**空仓 · 空仓观望**"}.issubset(node.value for node in page.markdown)
    assert "当时记录的决策理由。" in {node.value for node in page.text}
    assert any("按该小时行情补算" in node.value for node in page.caption) == (not saved_structure)


def test_read_only_live_page_has_no_monitor_controls(monkeypatch):
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: [])
    monkeypatch.setattr(live.live_monitor, "start", lambda *args, **kwargs: pytest.fail("Read-only page started the monitor"))
    monkeypatch.setattr(sys, "argv", ["app.py", "--live-read-only"])
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    assert not page.exception
    assert not page.button
    assert not page.radio
    assert any("只读查看" in node.value for node in page.caption)


@pytest.mark.parametrize("legacy", [False, True])
def test_live_page_shows_external_monitor_without_a_second_start_button(monkeypatch, legacy):
    if legacy:
        monkeypatch.delattr(live.LiveMonitor, "worker_running")
    monkeypatch.setattr(live.live_monitor, "status", lambda: (False, False, None))
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: [])
    monkeypatch.setattr(sys, "argv", ["app.py"])
    page = AppTest.from_file(PROJECT_DIR / "app.py")
    page.query_params["view"] = "live"
    with closing(acquire_worker_lock(live.live_monitor.ledger, create=True)):
        page.run()

    assert not page.exception
    assert any("后台小时监控正在运行" in caption.value for caption in page.caption)
    assert not any(button.label == "启动实盘监控" for button in page.button)


def test_live_page_disables_start_if_the_loaded_monitor_is_legacy(monkeypatch):
    monkeypatch.delattr(live.LiveMonitor, "worker_running")
    monkeypatch.setattr(live.live_monitor, "status", lambda: (False, False, None))
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: [])
    monkeypatch.setattr(sys, "argv", ["app.py"])
    page = AppTest.from_file(PROJECT_DIR / "app.py")
    page.query_params["view"] = "live"
    page.run()

    assert not page.exception
    assert next(node for node in page.button if node.label == "启动实盘监控").proto.disabled
    assert any("旧版监控组件" in caption.value for caption in page.caption)


def test_live_page_shows_opening_review_separately_from_hourly_decisions(tmp_path, monkeypatch):
    import sqlite3
    from zec_replay.entry_review import SCHEMA

    ledger = tmp_path / "live.sqlite3"
    stamp = from_closes((100,))[0].close_time
    item = {"trade_id": "1", "side": "SHORT", "source": "manual", "price": "100.01", "quantity": "0.100",
            "fill_ms": int(stamp.timestamp() * 1000), "review_hour": stamp.isoformat(),
            "review": "短线走弱，小时线还未确认。", "facts": [
                {"interval": "1m", "cutoff": stamp.isoformat(), "close": "100.01", "low": "100.02", "high": "110",
                 "lookback": 12, "relation": "below"},
            ]}
    with sqlite3.connect(ledger) as db:
        db.execute(SCHEMA)
        db.execute("INSERT INTO entry_reviews VALUES (?, ?, ?, ?)", ("1", item["fill_ms"], stamp.isoformat(), json.dumps(item)))
    monkeypatch.setattr(live.live_monitor, "ledger", ledger)
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: [])
    monkeypatch.setattr(sys, "argv", ["app.py", "--live-read-only"])
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()

    assert not page.exception
    assert any(node.value == "开仓复盘" for node in page.subheader)
    assert any("手动开仓 · 空 0.100 ETH · 100.01 USDT" in node.label for node in page.expander)
    assert any(node.value == item["review"] for node in page.text)
    assert any("低于区间下沿" in node.value for node in page.text)
    assert not page.get("bidi_component")


@pytest.mark.parametrize("hours_due, recorded_offsets, expected_gap, expected_toast", [
    (0, (0,), None, None),
    (2, (0,), "2025-01-01 10:00 至 2025-01-01 11:00", "2025-01-01 11:00（北京时间）暂无实盘记录。"),
    (2, (2, 0), "2025-01-01 10:00", None),
])
def test_live_page_reports_unrecorded_hours_without_adding_decisions(
    monkeypatch, hours_due, recorded_offsets, expected_gap, expected_toast
):
    st.cache_data.clear()
    candles = from_closes((100, 103, 105))
    first = candles[0].close_time
    records = [(candles[offset].close_time.isoformat(), {"pending": True}) for offset in recorded_offsets]
    monkeypatch.setattr(live, "hour_open", lambda now: first + hours_due * BAR_DURATION)
    monkeypatch.setattr(live.live_monitor, "status", lambda: (False, False, None))
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: records)
    monkeypatch.setattr(data, "_download_range", lambda start, end, *, symbol: tuple(c for c in candles if c.close_time <= end))
    monkeypatch.setattr(news, "read_source", lambda *args, **kwargs: ((), "已取得"))
    monkeypatch.setattr(sys, "argv", ["app.py"])

    page = AppTest.from_file(PROJECT_DIR / "app.py")
    page.query_params["view"] = "live"
    page.run()

    assert not page.exception
    assert any("此服务的小时监控未运行" in node.value for node in page.markdown)
    assert not any("暂无实盘记录" in node.value for node in page.warning)
    gap_sections = [node for node in page.expander if node.label == "查看记录缺口"]
    if expected_gap:
        assert len(gap_sections) == 1
        assert not gap_sections[0].proto.expanded
        assert [node.value for node in gap_sections[0].text] == [expected_gap]
    else:
        assert not gap_sections
    assert [node.proto.body for node in page.get("toast")] == ([expected_toast] if expected_toast else [])
    table = json.loads(page.get("bidi_component")[0].proto.json)
    assert [row["hour"] for row in table["rows"]] == [hour for hour, _ in records]
    if expected_toast:
        page.run()
        assert not page.exception
        assert not page.get("toast")


@pytest.mark.parametrize("workspace", ["实盘监控", "AI 自动模拟"])
def test_returning_to_replay_restores_the_selected_csv(tmp_path, monkeypatch, workspace):
    default = tmp_path / "default.csv"
    custom = tmp_path / "custom.csv"
    write_csv(default, from_closes((100, 101)))
    write_csv(custom, from_closes((200, 201, 202)))
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(default)])
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: [])
    monkeypatch.setattr(simulator, "LEDGER_PATH", tmp_path / "simulation.sqlite3")

    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    page.text_input(key="csv_path").set_value(str(custom)).run()
    page.radio[0].set_value(workspace).run()
    assert not page.exception
    assert all(field.key != "csv_path" for field in page.text_input)

    page.radio[0].set_value("行情回放").run()
    assert not page.exception
    assert page.text_input(key="csv_path").value == str(custom)
    assert len(page.select_slider(key="cursor").options) == 3


@pytest.mark.parametrize("translation_ok", [True, False])
def test_live_news_displays_saved_chinese_and_reuses_translation_for_legacy_records(monkeypatch, translation_ok):
    st.cache_data.clear()
    st.cache_resource.clear()
    candles = from_closes((100, 103, 105))
    stamp = candles[0].close_time.isoformat()
    hour = candles[-1].close_time.isoformat()
    article = {"id": "N1", "source": news.BINANCE_SQUARE, "title": "Address moves ETH",
               "category": "ETH 直接事件", "published": stamp, "seen": hour,
               "summary": "An address moved 256.55 ETH.", "url": "https://www.binance.com/en/square/post/123"}
    record = {"checked": hour, "positions": [], "results": {}, "news": {
        "frozen": hour, "items": [article], "sources": {news.BINANCE_SQUARE: "已取得"},
        "review": {"summary": "本轮新闻主要涉及一笔链上转账。", "events": [{
            "title": "地址转移 ETH", "fact": "链上机构报告转移了 256.55 ETH。",
            "status": "媒体转述", "relevance": "直接", "why_eth": "交易涉及以太坊资产。",
            "follow_up": "接收地址是否属于交易平台？", "event_time": None, "source_ids": ["N1"],
        }], "cards": {"N1": {"title": "一個地址轉移 ETH", "summary": "一個地址轉移了 256.55 ETH。"}}},
    }}
    monkeypatch.setattr(live.live_monitor, "recent", lambda limit: [(hour, record)])
    monkeypatch.setattr(data, "_download_range", lambda *args, **kwargs: candles)
    monkeypatch.setattr(news, "read_source", lambda *args, **kwargs: ((), "已取得"))
    monkeypatch.setattr(news_translation, "request_completion", lambda *args: pytest.fail("Page must use saved cards"))
    monkeypatch.setattr(sys, "argv", ["app.py"])
    page = AppTest.from_file(PROJECT_DIR / "app.py")
    page.query_params["view"] = "live"
    page.run()
    assert not page.exception
    assert any(node.value == "地址转移 ETH" for node in page.subheader)
    assert sum(node.value == "一个地址转移 ETH" for node in page.text) == 2
    assert sum(node.value == "一个地址转移了 256.55 ETH。" for node in page.text) == 2
    assert any("接收地址是否属于交易平台" in node.value for node in page.text)
    assert any("来源发布时间" in node.value and "本轮取得时间" in node.value for node in page.caption)
    record["news"]["review"] = {"summary": "旧版解读", "entries": [{
        "id": "N1", "reaction": "反应不明确", "reason": "旧版理由", "reference": None,
    }]}
    calls = []
    allow_translation = Event()
    translators = news_translation.NewsCardTranslations()
    credentials = deepseek.DeepSeekConfig("legacy-translation-test")
    monkeypatch.setattr(news_translation, "NewsCardTranslations", lambda: translators)
    monkeypatch.setattr(deepseek, "read_config", lambda: credentials)

    def complete(_config, payload, prompt, _max_tokens):
        assert allow_translation.wait(timeout=10)
        calls.append(json.loads(payload))
        assert "翻译成简体中文" in prompt
        return ({"title": "地址转出了 ETH", "summary": "转账金额为 256.55 ETH。"} if translation_ok else
                {"title": article["title"], "summary": article["summary"]})

    monkeypatch.setattr(news_translation, "request_completion", complete)
    try:
        page.run()
        assert not page.exception
        assert sum("简体中文译文正在生成" in node.value for node in page.caption) == 2
    finally:
        allow_translation.set()
    future = translators.get(credentials, article["title"], article["summary"])
    if translation_ok:
        future.result(timeout=5)
    else:
        assert isinstance(future.exception(timeout=5), deepseek.DeepSeekError)
    page.run()
    assert not page.exception
    assert any(node.value == "反应不明确 · 旧版理由" for node in page.text)
    assert calls == [{"title": article["title"], "summary": article["summary"]}]
    assert not {article["title"], article["summary"]}.intersection(node.value for node in page.text)
    if translation_ok:
        assert sum(node.value == "地址转出了 ETH" for node in page.text) == 2
        assert sum(node.value == "转账金额为 256.55 ETH。" for node in page.text) == 2
    else:
        assert sum("简体中文译文暂不可用" in node.value for node in page.caption) == 2
    assert [node.proto.url for node in page.get("link_button")].count(article["url"]) == 2


def test_daily_context_tracks_hourly_price_but_waits_for_the_daily_close(tmp_path, monkeypatch):
    bars_per_day = timedelta(days=1) // BAR_DURATION
    history = tuple(close for close in range(100, 120) for _ in range(bars_per_day))
    candles = from_closes(history + (105, 125) + (500,) * (bars_per_day - 2))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    page.select_slider(key="cursor").set_value(len(history)).run()

    assert not page.exception
    assert {"**日线结构** · 整体向上", "**日线位置** · 区间中部（99–120）"}.issubset(
        node.value for node in page.markdown
    )
    assert any("近 20 根已收盘日 K · 截至 2025-01-21 08:00" == node.value for node in page.caption)

    next(button for button in page.button if button.label == "下一根").click().run()
    assert any("**日线位置** · 高于日线区间（99–120）" == node.value for node in page.markdown)
    next(button for button in page.button if button.label == "上一根").click().run()
    assert any("**日线位置** · 区间中部（99–120）" == node.value for node in page.markdown)

    page.select_slider(key="cursor").set_value(len(candles) - 1).run()
    assert any("**日线位置** · 区间上沿附近（100–501）" == node.value for node in page.markdown)
    assert any("近 20 根已收盘日 K · 截至 2025-01-22 08:00" == node.value for node in page.caption)


def test_refresh_switches_to_latest_market_bar_and_keeps_custom_csv(tmp_path, monkeypatch):
    custom = tmp_path / "custom.csv"
    cache = tmp_path / "market.csv"
    original = from_closes((100, 101))
    updated = from_closes((200, 201, 202))
    write_csv(custom, original)
    monkeypatch.setattr(config, "CACHE_PATH", cache)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(custom)])

    def refresh(path):
        assert path == cache
        write_csv(path, updated)
        return updated

    monkeypatch.setattr(data, "refresh_market_cache", refresh)
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    page.select_slider(key="cursor").set_value(0).run()
    page.button(key="refresh_market").click().run()

    assert not page.exception
    assert page.success
    assert page.text_input(key="csv_path").value == str(cache)
    assert page.select_slider(key="cursor").value == len(updated) - 1
    assert next(metric for metric in page.metric if metric.label == "窗口最高").value == "203"
    assert read_csv(custom) == original


def test_prewarmed_ai_scenarios_load_in_a_new_session_at_the_matching_cursor(tmp_path, monkeypatch):
    candles = from_closes((130, 120, 110, 100, 108, 116, 120, 113, 105, 190, 70))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    monkeypatch.setattr(deepseek, "REVIEW_CACHE", tmp_path / "reviews")
    monkeypatch.setattr(deepseek, "read_config", lambda: deepseek.DeepSeekConfig(""))
    window = replay_window(read_csv(path), 8)
    market = deepseek.market_payload(window, check_reference_range(window))
    review = deepseek.Review("回落", "", "若收盘跌破 100，反弹结构受损。", "若收盘站上 120，反弹初步启动。")
    deepseek.save_review(deepseek.review_key(deepseek.DEFAULT_MODEL, market), review)

    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    assert not page.text
    page.select_slider(key="cursor").set_value(8).run()
    assert not page.exception
    assert not page.text
    page.toggle(key="ai_enabled").set_value(True).run()
    page.selectbox(key="replay_position").select("仅看结构").run()
    assert [node.value for node in page.text] == [review.structure, review.downside, review.upside]
    page.select_slider(key="cursor").set_value(9).run()
    assert not page.text


@pytest.mark.parametrize("highlight", ["收盘站上前段最高价。", ""])
def test_deepseek_review_is_on_demand_and_reused_only_for_the_same_window(tmp_path, monkeypatch, highlight):
    candles = from_closes((100,) * 72 + (102, 105))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-credential")
    monkeypatch.setattr(deepseek, "REVIEW_CACHE", tmp_path / "reviews")
    submitted = []

    def review(config, payload):
        submitted.append(json.loads(payload))
        return deepseek.Review("测试解读", highlight, "下跌情景", "上涨情景")

    monkeypatch.setattr(deepseek, "request_review", review)
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    assert not page.exception
    assert not submitted
    assert not page.toggle(key="ai_enabled").value
    assert not any("DeepSeek" in button.label for button in page.button)

    page.toggle(key="ai_enabled").set_value(True).run()
    page.selectbox(key="replay_position").select("仅看结构").run()
    page.button(key="deepseek_review").click().run()
    assert not page.exception
    assert len(submitted) == 1
    assert any(node.value == "测试解读" for node in page.text)
    assert any(node.value == "**当前结构**" for node in page.markdown)
    assert any(node.value == "**值得注意**" for node in page.markdown) == bool(highlight)
    assert any("若继续下跌" in node.value for node in page.markdown)
    assert any("若上涨" in node.value for node in page.markdown)
    assert {"下跌情景", "上涨情景"}.issubset(node.value for node in page.text)
    assert len(submitted[0]["K线"]) == CHART_BARS
    assert submitted[0]["回放截止"] == deepseek.candle_time(candles[-1])

    next(button for button in page.button if button.label == "上一根").click().run()
    assert not any(node.value == "测试解读" for node in page.text)
    next(button for button in page.button if button.label == "下一根").click().run()
    assert any(node.value == "测试解读" for node in page.text)
    page.toggle(key="ai_enabled").set_value(False).run()
    assert not page.text
    assert len(submitted) == 1


def test_simulated_position_changes_the_ai_request_and_review_cache(tmp_path, monkeypatch):
    candles = from_closes((100,) * 72 + (97, 95, 101))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    monkeypatch.setattr(deepseek, "REVIEW_CACHE", tmp_path / "reviews")
    monkeypatch.setattr(deepseek, "read_config", lambda: deepseek.DeepSeekConfig("test-key"))
    submitted = []

    def review(config, payload):
        market = json.loads(payload)
        submitted.append(market)
        return deepseek.parse_review({
            "structure": "局部破位", "downside": "跌势延续", "upside": "观察反弹",
            "assessment": {
                "action": "开空", "reason": "收盘跌破整理区间。",
                "references": [{"time": market["回放截止"], "field": "收"}],
            },
        }, market)

    monkeypatch.setattr(deepseek, "request_review", review)
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    page.select_slider(key="cursor").set_value(len(candles) - 2).run()
    page.toggle(key="ai_enabled").set_value(True).run()
    assert not submitted
    page.button(key="deepseek_review").click().run()
    assert not page.exception
    assert len(submitted) == 1
    market = submitted[0]
    assert market["模拟持仓"] == "空仓"
    assert market["K线"][-1][4] == 95
    assert market["已收盘日线背景"]["截至"] < market["回放截止"]
    assert any(item["低"] == 99 and item["当前收盘相对区间"] == "下方" for item in market["局部区间候选"])
    assert any(node.value == "**模拟动作** · 开空" for node in page.markdown)
    assert any(node.value == f'{market["回放截止"]} · 收 95' for node in page.caption)

    page.selectbox(key="replay_position").select(deepseek.Position.SHORT).run()
    assert not any(node.value.startswith("**模拟动作**") for node in page.markdown)
    page.selectbox(key="replay_position").select(deepseek.Position.FLAT).run()
    assert any(node.value == "**模拟动作** · 开空" for node in page.markdown)
    assert len(submitted) == 1


def test_automatic_replay_advances_and_carries_positions_without_a_manual_selector(tmp_path, monkeypatch):
    candles = from_closes((100, 95, 103, 105, 101))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    monkeypatch.setattr(simulator, "LEDGER_PATH", tmp_path / "simulation.sqlite3")
    monkeypatch.setattr(deepseek, "read_config", lambda: deepseek.DeepSeekConfig("test-key"))
    actions = iter(("开空", "平空后轻仓开多", "持有多单", "平多观望", "开多"))
    positions = []
    reasons = []

    def decide(config, payload):
        market = json.loads(payload)
        positions.append(market["模拟持仓"])
        reason = f"{market['回放截止']} 根据已收盘 K 线判断。" + "观察收盘与局部结构的关系。" * 12 + " <观察>"
        if len(positions) == 1:
            reason += "，因此轻仓参与空头延续"
        reasons.append(reason)
        action = next(actions)
        setup = None
        if "开空" in action or "开多" in action:
            kind, field = ("向下破位", "高") if "开空" in action else ("急跌后反抽", "低")
            setup = {"kind": kind, "invalidation": {"time": market["回放截止"], "field": field}}
        return deepseek.parse_review({
            "structure": "小时线结构变化", "downside": "跌势延续", "upside": "观察反弹",
            "assessment": {
                "action": action, "reason": reason, "entry_setup": setup,
                "references": [{"time": market["回放截止"], "field": "收"}],
            },
        }, market)

    monkeypatch.setattr(simulator, "request_review", decide)
    page = AppTest.from_file(PROJECT_DIR / "app.py")
    page.query_params["view"] = "simulation"
    page.run()
    next(button for button in page.button if button.label == "新建空仓模拟").click().run()
    next(button for button in page.button if button.label == "连续分析 5 根").click().run()
    assert not page.exception
    assert not page.error
    assert positions == ["空仓", "持空", "持多", "持多", "空仓"]
    assert any("待成交 · 开多" in node.value for node in page.caption)
    table = page.get("html")[0].proto.body
    rows = table.split("<tbody>", 1)[1].split("</tbody>", 1)[0].split("<tr>")[1:]
    assert len(rows) == 5
    expected_actions = ("开多", "平多观望", "持有多单", "平空后轻仓开多", "轻仓开空")
    for row, action, reason in zip(rows, expected_actions, reversed(reasons)):
        assert f"<td>{action}</td>" in row
        assert f"<td>{escape(reason)}</td>" in row
    assert "<td>持空 · 轻仓</td>" in rows[-1]
    traces = json.loads(page.get("plotly_chart")[0].proto.spec)["data"]
    candles_trace, *markers = traces
    assert {marker["name"] for marker in markers} == {"开空", "反手", "平多"}
    for marker in markers:
        index = {"开空": 1, "反手": 2, "平多": 4}[marker["name"]]
        assert marker["x"] == [candles_trace["x"][index]]
        assert marker["y"] == [candles[index].open]
        assert marker["customdata"][0][2] == candles_trace["x"][index - 1][:16].replace("T", " ")
