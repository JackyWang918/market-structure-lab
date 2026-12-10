import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from zec_replay import hourly, simulator
from zec_replay.deepseek import DeepSeekConfig, DeepSeekError, Position, candle_time, parse_review
from zec_replay.demo import from_closes


def shifted_candles(closes):
    candles = from_closes(closes)
    shift = datetime(2026, 10, 14, 14, tzinfo=UTC) - candles[0].close_time
    return tuple(replace(bar, open_time=bar.open_time + shift, close_time=bar.close_time + shift)
                 for bar in candles)


def response(market, action, setup=None):
    if setup is None and ("开空" in action or "开多" in action):
        kind, field = ("向下破位", "高") if "开空" in action else ("急跌后反抽", "低")
        setup = {"kind": kind, "invalidation": {"time": market["回放截止"], "field": field}}
    return parse_review({
        "structure": "价格变化", "downside": "下跌情景", "upside": "上涨情景",
        "assessment": {
            "action": action, "reason": "根据当前结构和已有仓位判断。",
            "references": [{"time": market["回放截止"], "field": "收"}],
            "entry_setup": setup,
        },
    }, market)


def test_simulation_uses_as_of_cases_and_retries_without_double_filling(tmp_path, monkeypatch):
    candles = shifted_candles((100, 97, 95, 102, 105))
    database = tmp_path / "history.sqlite3"
    run = simulator.create_run(tmp_path / "market.csv", candles[0].close_time, path=database)
    config = DeepSeekConfig("test-key")
    replies = iter(("开空", "持有空单", "平空后轻仓开多", None, "平多观望", "空仓观望"))
    submitted = []

    def decide(config, payload):
        market = json.loads(payload)
        submitted.append(market)
        action = next(replies)
        if action is None:
            raise DeepSeekError("temporary model failure")
        return response(market, action)

    monkeypatch.setattr(simulator, "request_review", decide)
    first = simulator.advance(run, candles, config, path=database)
    assert first.after_fill.position == Position.FLAT
    assert first.fill_price is None
    assert submitted[0]["K线"][-1][4] == candles[0].close
    assert len(submitted[0]["K线"]) == 1
    assert all(case["时点"] < submitted[0]["回放截止"]
               for case in submitted[0]["交易模拟"]["用户回放案例"])

    second = simulator.advance(run, candles, config, path=database)
    assert second.holding.position == Position.SHORT
    assert second.holding.entry_price == candles[1].open
    assert submitted[1]["交易模拟"]["开仓时间（北京时间）"] == candle_time(candles[0])
    assert any(case["时点"] == submitted[0]["回放截止"] for case in submitted[1]["交易模拟"]["用户回放案例"])
    simulator.advance(run, candles, config, path=database)

    with pytest.raises(DeepSeekError):
        simulator.advance(run, candles, config, path=database)
    latest = simulator.recent_decisions(run, path=database)[0]
    assert latest.after_fill.position == Position.LONG
    assert latest.after_fill.size == "轻仓"
    assert latest.fill_price == candles[3].open
    assert latest.stamp == candles[2].close_time

    assert simulator.advance(run, candles, config, path=database).holding == latest.after_fill
    assert simulator.advance(run, candles, config, path=database).holding.position == Position.FLAT
    assert simulator.advance(run, candles, config, path=database) is None
    records = simulator.recent_decisions(run, path=database)
    assert len(records) == len(candles)
    assert [entry.fill_price for entry in records if entry.fill_price is not None] == [
        candles[4].open, candles[3].open, candles[1].open,
    ]


def test_hourly_monitor_resumes_the_same_ledger_and_skips_duplicate_closes(tmp_path, monkeypatch):
    candles = shifted_candles((100, 97, 95))
    database = tmp_path / "hourly.sqlite3"
    source = tmp_path / "market.csv"
    worker = hourly.HourlySimulation(source, database)
    stamps = iter((14, 14, 15))

    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2026, 10, 14, next(stamps), 1, tzinfo=tz)

    downloads = []

    def refresh(path):
        assert path == source
        downloads.append(path)
        return candles[:len(downloads)]

    submitted = []

    def decide(config, payload):
        market = json.loads(payload)
        submitted.append(market)
        return response(market, "开空" if len(submitted) == 1 else "持有空单")

    ticks = []

    def wait(seconds):
        ticks.append(seconds)
        if len(ticks) == 3:
            worker.pause()

    monkeypatch.setattr(hourly, "datetime", Clock)
    monkeypatch.setattr(hourly, "read_config", lambda: DeepSeekConfig("test-key"))
    monkeypatch.setattr(hourly, "refresh_market_cache", refresh)
    monkeypatch.setattr(simulator, "request_review", decide)
    monkeypatch.setattr(worker._stop, "wait", wait)
    worker._monitor()

    assert len(downloads) == len(submitted) == 2
    assert [market["模拟持仓"] for market in submitted] == ["空仓", "持空"]
    assert worker.status() == (False, False, None)
    (run,) = simulator.list_runs(source, live=True, path=database)
    assert simulator.create_run(source, candles[-1].close_time, live=True, path=database) == run
    assert simulator.recent_decisions(run, path=database)[0].holding.position == Position.SHORT


def test_rebound_exit_reuses_original_level_after_first_pullback(tmp_path, monkeypatch):
    candles = list(shifted_candles((100, 101, 111, 105, 98, 97)))
    candles[3] = replace(candles[3], open=111, high=111)
    db = tmp_path / "structure.sqlite3"
    run = simulator.create_run(tmp_path / "market.csv", candles[2].close_time, path=db)
    setup = {"kind": "区间两根反弹", "invalidation": {"time": candle_time(candles[0]), "field": "低"}}
    actions = iter(("轻仓开多", "平多观望", "持有多单", "空仓观望"))
    markets = []

    def decide(config, payload):
        market = json.loads(payload)
        markets.append(market)
        action = next(actions)
        return response(market, action, setup if action == "轻仓开多" else None)

    monkeypatch.setattr(simulator, "request_review", decide)
    decisions = [simulator.advance(run, tuple(candles), DeepSeekConfig("test-key"), path=db) for _ in range(4)]
    entry, pullback, invalidated, flat = decisions
    assert pullback.holding.entry_setup == entry.review.assessment.entry_setup
    assert pullback.review.assessment.action == "持有多单"
    assert invalidated.holding.entry_setup == pullback.holding.entry_setup
    assert invalidated.review.assessment.action == "平多观望"
    assert flat.holding.position == Position.FLAT
    assert flat.holding.entry_setup is None
    first_check = markets[1]["交易模拟"]["原入场结构"]
    second_check = markets[2]["交易模拟"]["原入场结构"]
    assert first_check["失效位"] == second_check["失效位"] == {"time": candle_time(candles[0]), "field": "低", "price": 99}
    assert first_check["是否开仓后首根"] and not second_check["是否开仓后首根"]
