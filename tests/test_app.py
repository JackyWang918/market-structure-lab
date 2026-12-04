import json
import sys
from datetime import timedelta

import pytest
from streamlit.testing.v1 import AppTest

from zec_replay import deepseek
from zec_replay.config import BAR_DURATION, CHART_BARS, PROJECT_DIR, REPLAY_DAYS
from zec_replay.data import write_csv
from zec_replay.demo import from_closes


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
    assert any("来回震荡" in node.value for node in page.markdown)

    next(button for button in page.button if button.label == "下一根").click().run()
    assert {metric.label: metric.value for metric in page.metric} == {"窗口最高": "112", "窗口最低": "19"}
    next(button for button in page.button if button.label == "下一根").click().run()
    assert not page.exception
    assert any("整体向上" in node.value for node in page.markdown)
    assert {metric.label: metric.value for metric in page.metric} == {"窗口最高": "113", "窗口最低": "99"}
    spec = json.loads(page.get("plotly_chart")[0].proto.spec)
    (candles_trace,) = spec["data"]
    assert candles_trace["name"] == "K 线"
    assert len(candles_trace["x"]) == CHART_BARS
    assert spec["layout"]["xaxis"]["showspikes"]
    assert spec["layout"]["shapes"][0]["x0"] == candles_trace["x"][-1]

    next(button for button in page.button if button.label == "下一根").click().run()
    assert page.select_slider(key="cursor").value == index + 1
    assert next(metric for metric in page.metric if metric.label == "窗口最高").value == "401"
    next(button for button in page.button if button.label == "上一根").click().run()
    assert page.select_slider(key="cursor").value == index


def test_earlier_bars_remain_available_in_full_cache_mode(tmp_path, monkeypatch):
    window_bars = timedelta(days=REPLAY_DAYS) // BAR_DURATION
    candles = from_closes((100,) * (window_bars + 5))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    assert not page.exception
    assert not page.toggle(key="replay_warmup").value

    page.toggle(key="replay_warmup").set_value(True).run()
    page.select_slider(key="cursor").set_value(0).run()
    assert not page.exception
    assert any("只有一根 K 线" in node.value for node in page.markdown)

    page.toggle(key="replay_warmup").set_value(False).run()
    assert not page.exception
    assert page.select_slider(key="cursor").value == 5


@pytest.mark.parametrize("highlight", ["收盘站上前段最高价。", ""])
def test_deepseek_review_is_on_demand_and_reused_only_for_the_same_window(tmp_path, monkeypatch, highlight):
    candles = from_closes((100,) * 72 + (102, 105))
    path = tmp_path / "local.csv"
    write_csv(path, candles)
    monkeypatch.setattr(sys, "argv", ["app.py", "--csv", str(path)])
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-credential")
    submitted = []

    def review(config, payload):
        submitted.append(json.loads(payload))
        return deepseek.Review("测试解读", highlight)

    monkeypatch.setattr(deepseek, "request_review", review)
    page = AppTest.from_file(PROJECT_DIR / "app.py").run()
    assert not page.exception
    assert not submitted

    page.button(key="deepseek_review").click().run()
    assert not page.exception
    assert len(submitted) == 1
    assert any(node.value == "测试解读" for node in page.text)
    assert any(node.value == "**当前结构**" for node in page.markdown)
    assert any(node.value == "**值得注意**" for node in page.markdown) == bool(highlight)
    assert len(submitted[0]["K线"]) == CHART_BARS
    assert submitted[0]["回放截止"] == deepseek.candle_time(candles[-1])

    next(button for button in page.button if button.label == "上一根").click().run()
    assert not any(node.value == "测试解读" for node in page.text)
    next(button for button in page.button if button.label == "下一根").click().run()
    assert any(node.value == "测试解读" for node in page.text)
    assert len(submitted) == 1
