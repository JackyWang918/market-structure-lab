import json
import sys
from datetime import timedelta

import pytest
from streamlit.testing.v1 import AppTest

from zec_replay import config, data, deepseek, simulator
from zec_replay.config import BAR_DURATION, CHART_BARS, PROJECT_DIR
from zec_replay.data import read_csv, replay_window, write_csv
from zec_replay.demo import from_closes
from zec_replay.evidence import check_reference_range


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


def test_earlier_bars_remain_available_in_full_cache_mode(tmp_path, monkeypatch):
    # The demo begins on January 1, and January plus February 2025 span 59 days.
    window_bars = timedelta(days=59) // BAR_DURATION
    candles = from_closes((100,) * (window_bars + 5))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    assert not page.exception
    assert not page.toggle(key="replay_warmup").value
    assert any("回放最近 2 个月" in node.value for node in page.caption)
    assert {"涨跌幅 **0.00%**", "振幅 **2.00%**"}.issubset(node.value for node in page.markdown)

    page.toggle(key="replay_warmup").set_value(True).run()
    page.select_slider(key="cursor").set_value(0).run()
    assert not page.exception
    assert {metric.label: metric.value for metric in page.metric} == {"窗口最高": "101", "窗口最低": "99"}
    assert not any("若继续下跌" in node.value or "若上涨" in node.value for node in page.markdown)
    assert {"涨跌幅 **—**", "振幅 **—**"}.issubset(node.value for node in page.markdown)
    spec = json.loads(page.get("plotly_chart")[0].proto.spec)
    assert spec["data"][0]["hovertext"] == ["成交量 80<br>涨跌幅 —<br>振幅 —"]

    page.toggle(key="replay_warmup").set_value(False).run()
    assert not page.exception
    assert page.select_slider(key="cursor").value == 5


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
    candles = from_closes((100, 95, 103))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    monkeypatch.setattr(simulator, "LEDGER_PATH", tmp_path / "simulation.sqlite3")
    monkeypatch.setattr(deepseek, "read_config", lambda: deepseek.DeepSeekConfig("test-key"))
    actions = iter(("开空", "平空后轻仓开多", "持有多单"))
    positions = []

    def decide(config, payload):
        market = json.loads(payload)
        positions.append(market["模拟持仓"])
        return deepseek.parse_review({
            "structure": "小时线结构变化", "downside": "跌势延续", "upside": "观察反弹",
            "assessment": {
                "action": next(actions), "reason": "根据已收盘 K 线判断。",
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
    assert positions == ["空仓", "持空", "持多"]
    assert any(node.value == "**当前仓位 · 持多 轻仓**" for node in page.markdown)
    assert page.dataframe[0].value["AI 动作"].tolist() == ["持有多单", "平空后轻仓开多", "开空"]
