import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from zec_replay import live
from zec_replay.data import Candle
from zec_replay.deepseek import DeepSeekConfig
from zec_replay.live_structure import assess_close, previous_range_comparison


@pytest.fixture
def reclaim_candles():
    start = datetime(2026, 12, 10, 23, tzinfo=UTC)
    hour = timedelta(hours=1)
    ohlc = [(1448, 1465.87, 1435.28, 1448)] * 8 + [
        (1448.18, 1451.79, 1428.20, 1433.25),
        (1433.25, 1440, 1432, 1438.07),
    ]
    return tuple(Candle(start + i * hour, start + (i + 1) * hour, *bar, 100) for i, bar in enumerate(ohlc))


@pytest.mark.parametrize(("current_close", "position", "verdict"), [
    (1428.21, "下方", "本轮收盘仍在上轮区间下沿下方"),
    (1435.28, "区间内", "本轮恰好收在上轮区间下沿"),
    (1438.07, "区间内", "本轮收盘收回上轮区间下沿"),
    (1466.00, "上方", "本轮收盘从上轮区间下方转至上方"),
])
def test_previous_range_is_frozen_at_previous_close(reclaim_candles, current_close, position, verdict):
    current = replace(reclaim_candles[-1], close=current_close, low=min(1432, current_close), high=max(1440, current_close))
    result = previous_range_comparison((*reclaim_candles[:-1], current))
    assert result["上轮收盘时间"] == "2026-12-11 16:00"
    assert result["上轮收盘"] == 1433.25
    assert result["上轮位置"] == "下方"
    assert result["上轮区间"]["低"] == 1435.28
    assert result["本轮收盘"] == current_close
    assert result["本轮位置"] == position
    assert result["变化"] == verdict


def test_previous_range_requires_contiguous_hours(reclaim_candles):
    assert previous_range_comparison(reclaim_candles[1:]) is None
    assert previous_range_comparison((*reclaim_candles[:5], *reclaim_candles[4:])) is None


def test_live_analysis_preserves_the_comparison_and_reports_missing_invalidation(reclaim_candles, monkeypatch):
    cutoff = reclaim_candles[-1].close_time
    monkeypatch.setattr(live, "_download_range", lambda *_args, **_kwargs: reclaim_candles)
    position = {"symbol": "ETHUSDT", "side": "SHORT", "quantity": "0.100", "entryPrice": "1444.68",
                "updateTime": 1796976000384}
    sent = {}

    def completion(_config, payload, prompt, _tokens):
        market = json.loads(payload)
        sent.update(market["上轮区间对照"])
        assert sent["变化"] == "本轮收盘收回上轮区间下沿"
        assert "invalidation 是独立字段" in prompt
        return {"positions": [{"side": "SHORT", "action": "继续观察", "reason": "本轮收回上轮区间下沿。",
                               "condition": "观察上轮区间。", "reference": {"time": "2026-12-11 17:00", "field": "收"}}]}

    monkeypatch.setattr(live, "request_completion", completion)
    result = live.analyze_symbol(DeepSeekConfig("test"), "ETHUSDT", [position], cutoff, cutoff)
    assert result["previous_range_comparison"] == sent
    (assessment,) = result["assessments"]
    assert assessment["action"] == "继续观察"
    assert assessment["close_check"]["status"] == "pending"
    assert assessment["close_check"]["registration_issue"] == "missing_field"
    assert assessment["close_check"]["level"] is None


@pytest.mark.parametrize(("candidate", "issue"), [
    (None, "no_candidate"),
    ({"time": "08:00", "field": "未知"}, "invalid_reference"),
    ({"time": "09:00", "field": "高"}, "reference_not_earlier"),
    ({"time": "08:00", "field": "低"}, "wrong_field"),
    ({"time": "08:00", "field": "收"}, "not_on_valid_side"),
])
def test_invalidation_diagnostic_does_not_register_or_enable_execution(candidate, issue):
    prices = {"08:00": {"高": 110, "低": 99, "收": 105}, "09:00": {"高": 111, "低": 101, "收": 105}}
    check = assess_close("SHORT", "继续观察", None, candidate, prices, "09:00", trackable=True)
    assert check["status"] == "pending"
    assert check["registration_issue"] == issue
    assert check["level"] is None
