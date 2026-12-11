import hmac
import io
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Event
from urllib.parse import urlsplit

import pytest

from zec_replay import live, wecom
from zec_replay.config import PROJECT_DIR
from zec_replay.data import Candle, read_csv
from zec_replay.deepseek import DeepSeekConfig, candle_time
from zec_replay.demo import from_closes
from zec_replay.live_structure import live_structure_context
from zec_replay.news import NewsConfig
from zec_replay.worker_status import worker_lock_path


def position(side="LONG", amount="1"):
    return dict(symbol="ETHUSDT", positionSide=side, positionAmt=amount, entryPrice="100",
                markPrice="103", liquidationPrice="50", unRealizedProfit="3", updateTime=122000)


def test_binance_reads_signed_positions_and_preserves_both_hedge_legs(monkeypatch):
    def open_position_request(request, *, timeout):
        url = urlsplit(request.full_url)
        assert request.get_method() == "GET"
        assert (url.hostname, url.path) == ("fapi.binance.com", "/fapi/v3/positionRisk")
        assert request.get_header("X-mbx-apikey") == "test-key"
        query = "symbol=ETHUSDT&timestamp=123000&recvWindow=5000"
        signature = hmac.digest(b"test-secret", query.encode(), "sha256").hex()
        assert url.query == f"{query}&signature={signature}"
        other_contract = {**position(), "symbol": "BTCUSDT"}
        return io.StringIO(json.dumps([position(), position("SHORT", "-2"), position("BOTH", "0"), other_contract]))

    monkeypatch.setattr(live, "urlopen", open_position_request)
    positions = live.read_positions(live.BinanceCredentials("test-key", "test-secret"), 123000)
    assert [(item["side"], item["quantity"]) for item in positions] == [("LONG", "1"), ("SHORT", "2")]
    assert all(item["updateTime"] == 122000 for item in positions)


def test_live_analysis_sends_only_closed_candles_and_verifies_original_price(monkeypatch):
    candles = from_closes((100, 101, 103, 999))
    cutoff = candles[-2].close_time
    monkeypatch.setattr(live, "_download_range", lambda start, end, *, symbol: candles)

    def completion(config, payload, prompt, max_tokens):
        market = json.loads(payload)
        assert market["标的"] == "BTCUSDT"
        assert market["K线"][-1][0] == candle_time(candles[-2])
        assert not any(row[4] == 999 for row in market["K线"])
        assert "unRealizedProfit" not in market["当前持仓"][0]
        assert "模拟持仓" not in market
        assert market["持仓状态"] == "持仓"
        assert market["可选动作"] == ["继续观察", "全平", "证据不足"]
        assert market["仓位规则"] == {"保证金模式": "逐仓", "杠杆": 10, "固定开仓数量ETH": "0.1",
                                    "同时持仓方向数上限": 1, "退出方式": "全平实际持仓"}
        return {"positions": [{"side": "LONG", "action": "全平", "reason": "原支撑失守。",
                               "condition": "观察关键支撑附近的收盘。", "reference": {
                                   "time": candle_time(candles[-2]), "field": "低", "price": -10,
                               }}]}

    monkeypatch.setattr(live, "request_completion", completion)
    holdings = [{"symbol": "BTCUSDT", "side": "LONG", "unRealizedProfit": "999"}]
    (assessment,) = live.analyze_symbol(DeepSeekConfig("test"), "BTCUSDT", holdings, cutoff, cutoff)["assessments"]
    assert assessment["action"] == "继续观察"
    assert assessment["proposed_action"] == "全平"
    assert assessment["reference"]["price"] == candles[-2].low


def test_completed_hour_is_skipped_on_restart_and_account_failure_can_be_retried(tmp_path, monkeypatch):
    attempts = []

    def check_account(credentials, config, cutoff):
        attempts.append(cutoff)
        if len(attempts) == 1:
            raise live.LiveError("账户未通过认证")
        return {"checked": cutoff.isoformat(), "positions": [], "results": {}}

    monkeypatch.setattr(live, "check_account", check_account)
    ledger = tmp_path / "live.sqlite3"
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    credentials, config = live.BinanceCredentials("test-key", "test-secret"), DeepSeekConfig("test")
    first = live.LiveMonitor(ledger)
    first._tick(cutoff, credentials, config)
    assert first.recent() == [(cutoff.isoformat(), {"error": "账户未通过认证"})]
    restarted = live.LiveMonitor(ledger)
    restarted._tick(cutoff, credentials, config)
    restarted._tick(cutoff, credentials, config)
    assert attempts == [cutoff, cutoff]
    assert restarted.recent() == [(cutoff.isoformat(), {"checked": cutoff.isoformat(), "positions": [], "results": {}})]


def test_monitor_only_starts_one_worker_per_ledger_and_releases_lock(tmp_path, monkeypatch):
    ledger = tmp_path / "live.sqlite3"
    owner = live.LiveMonitor(ledger)
    duplicate = live.LiveMonitor(ledger)
    entered = Event()
    release = Event()
    monkeypatch.setattr(live, "read_credentials", lambda: live.BinanceCredentials("key", "secret"))
    monkeypatch.setattr(live, "read_config", lambda: DeepSeekConfig("test"))
    monkeypatch.setattr(live, "read_news_config", NewsConfig)
    monkeypatch.setattr(duplicate, "_tick", lambda *args, **kwargs: pytest.fail("Duplicate worker ran"))

    def tick(*args, **kwargs):
        entered.set()
        release.wait(timeout=10)
        owner.pause()

    monkeypatch.setattr(owner, "_tick", tick)
    monkeypatch.setattr(live, "hour_open", lambda now: datetime(2026, 1, 1, tzinfo=UTC))
    assert not duplicate.worker_running()
    assert not worker_lock_path(ledger).exists()
    owner.start()
    try:
        assert entered.wait(timeout=5)
        result = subprocess.run(
            [sys.executable, "-c",
             "from pathlib import Path; from zec_replay.live import LiveMonitor; "
             "import sys; print(LiveMonitor(Path(sys.argv[1])).worker_running())", str(ledger)],
            cwd=PROJECT_DIR, check=True, capture_output=True, text=True, timeout=10,
        )
        assert result.stdout.strip() == "True"
        duplicate.start()
        duplicate.wait()
        assert duplicate.status() == (False, False, "已有小时监控在使用此账本。")
    finally:
        owner.pause()
        release.set()
        owner.wait()
    assert not duplicate.worker_running()


def test_live_policy_reads_eth_configuration_and_checks_actual_exposure(monkeypatch):
    def read_configuration(credentials, path, server_ms, **params):
        assert path == "/fapi/v1/symbolConfig" and params == {"symbol": "ETHUSDT"}
        return [{"symbol": "BTCUSDT", "marginType": "CROSSED", "leverage": 20},
                {"symbol": "ETHUSDT", "marginType": "ISOLATED", "leverage": 10}]

    monkeypatch.setattr(live, "signed_rows", read_configuration)
    config = live.read_symbol_configuration(live.BinanceCredentials("test-key", "test-secret"), 123)
    assert live.position_policy_issues(config, [{"side": "SHORT", "quantity": "0.100"}]) == []
    assert len(live.position_policy_issues({"margin_type": "CROSSED", "leverage": 20}, [
        {"side": "SHORT", "quantity": "0.100"}, {"side": "LONG", "quantity": "0.075"},
    ])) == 4


def test_flat_hour_also_calls_ai_with_actual_empty_position(monkeypatch):
    candles = from_closes((100, 101, 106))
    cutoff = candles[-1].close_time
    monkeypatch.setattr(live, "_download_range", lambda start, end, *, symbol: candles)
    monkeypatch.setattr(live, "read_server_time", lambda: (123, cutoff))
    monkeypatch.setattr(live, "read_positions", lambda *args: [])
    monkeypatch.setattr(live, "read_symbol_configuration", lambda *args: {"margin_type": "ISOLATED", "leverage": 10})

    def completion(config, payload, prompt, max_tokens):
        market = json.loads(payload)
        assert market["持仓状态"] == "空仓" and market["当前持仓"] == []
        assert market["可选动作"] == ["空仓观望", "开多", "开空", "证据不足"]
        return {"positions": [{"side": "FLAT", "action": "开多", "reason": "收盘已站上前高。",
                               "condition": "收回区间则重新观察。", "reference": {
                                   "time": candle_time(candles[-2]), "field": "高",
                               }}]}

    monkeypatch.setattr(live, "request_completion", completion)
    report = live.check_account(live.BinanceCredentials("key", "secret"), DeepSeekConfig("test"), cutoff)
    assert report["results"]["ETHUSDT"]["assessments"][0]["action"] == "开多"


def test_downtrend_inside_local_range_keeps_observation_without_creating_order(tmp_path, monkeypatch):
    path = PROJECT_DIR / "tests" / "fixtures" / "ethusdt_2026-12-11_1100.csv"
    candles = read_csv(path)
    cutoff = candles[-1].close_time
    unfinished = from_closes((999,))[0]
    unfinished = Candle(cutoff, cutoff + timedelta(hours=1), unfinished.open, unfinished.high, unfinished.low,
                        unfinished.close, unfinished.volume)
    monkeypatch.setattr(live, "_download_range", lambda *args, **kwargs: (*candles, unfinished))
    monkeypatch.setattr(live, "read_server_time", lambda: (123, cutoff))
    monkeypatch.setattr(live, "read_positions", lambda *args: [])
    monkeypatch.setattr(live, "read_symbol_configuration", lambda *args: {"margin_type": "ISOLATED", "leverage": 10})
    monkeypatch.setattr(live, "prepare_order", lambda *args: pytest.fail("Trend must not create an order"))
    monkeypatch.setattr(live, "submit_order", lambda *args: pytest.fail("Observation must not submit an order"))
    captured = []

    def completion(_config, payload, prompt, _max_tokens):
        market = json.loads(payload)
        assert "趋势方向和价格净变动只提供背景" in prompt
        assert market["当前K线"]["收"] == 1447.59
        structure = market["趋势与短线位置"]
        captured.append(structure)
        assert structure["趋势"]["方向"] == "整体向下"
        assert structure["趋势"]["首尾收盘差"] == -32.78
        assert structure["前8小时区间"] == market["局部区间候选"][0]
        assert structure["前8小时区间"]["低"] == 1435.28
        assert structure["前8小时区间"]["高"] == 1478.95
        assert structure["前8小时区间"]["当前收盘相对区间"] == "区间内"
        return {"positions": [{"side": "FLAT", "action": "空仓观望",
                               "reason": "近24小时整体向下，当前收盘仍在短线区间内。",
                               "condition": "等待后续收盘确认。",
                               "reference": {"time": "2026-12-11 08:00", "field": "低"}}]}

    monkeypatch.setattr(live, "request_completion", completion)
    monitor = live.LiveMonitor(tmp_path / "live.sqlite3")
    monitor.execute_orders = True
    monitor._tick(cutoff, live.BinanceCredentials("test", "test"), DeepSeekConfig("test"))
    (_, report), = monitor.recent()
    assert "order" not in report
    result = report["results"]["ETHUSDT"]
    assert result["structure"] == captured[0]
    assert result["assessments"][0]["action"] == "空仓观望"
    assert live_structure_context(candles[:-1]) is None


@pytest.mark.parametrize(("action", "positions", "hedge", "side", "position_side", "quantity", "reduce_only"), [
    ("开多", [], False, "BUY", "BOTH", "0.1", None),
    ("开空", [], True, "SELL", "SHORT", "0.1", None),
    ("全平", [{"side": "SHORT", "quantity": "0.075"}], False, "BUY", "BOTH", "0.075", "true"),
    ("全平", [{"side": "LONG", "quantity": "0.125"}], True, "SELL", "LONG", "0.125", None),
])
def test_order_parameters_use_fixed_open_and_full_actual_close(action, positions, hedge, side, position_side, quantity, reduce_only):
    params = live.order_parameters(action, positions, hedge, datetime(2026, 1, 1, tzinfo=UTC))
    assert (params["symbol"], params["type"], params["side"], params["positionSide"]) == ("ETHUSDT", "MARKET", side, position_side)
    assert (params["quantity"], params.get("reduceOnly")) == (quantity, reduce_only)
    assert params["newClientOrderId"] == "lab-eth-hour-2026010100"


def test_timeout_reconciles_without_resubmitting_and_persists_order_intent(tmp_path, monkeypatch):
    monitor = live.LiveMonitor(tmp_path / "live.sqlite3")
    monitor.execute_orders = True
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    calls = []
    monkeypatch.setattr(live, "check_account", lambda *args: {
        "checked": cutoff.isoformat(), "positions": [], "results": {"ETHUSDT": {"assessments": [{"action": "开多"}]}},
    })
    monkeypatch.setattr(live, "prepare_order", lambda *args: live.order_parameters("开多", [], False, cutoff))
    monkeypatch.setattr(live, "read_server_time", lambda: (123, cutoff))

    def exchange(credentials, path, timestamp, *, method="GET", **params):
        calls.append(method)
        assert path == "/fapi/v1/order"
        if method == "POST":
            assert monitor.recent(1)[0][1]["order"]["status"] == "SUBMITTING"
            raise live.ExchangeError("timed out", 503, -1007)
        return {"clientOrderId": params["origClientOrderId"], "symbol": "ETHUSDT", "status": "FILLED",
                "orderId": 123, "executedQty": "0.1", "avgPrice": "1000"}

    monkeypatch.setattr(live, "signed_request", exchange)
    credentials = live.BinanceCredentials("key", "secret")
    config = DeepSeekConfig("test")
    monitor._tick(cutoff, credentials, config)
    monitor._tick(cutoff, credentials, config)
    assert calls == ["POST", "GET"]
    order = monitor.recent(1)[0][1]["order"]
    assert (order["status"], order["order_id"], order["executed_quantity"]) == ("FILLED", 123, "0.1")


def test_short_close_uses_previous_hour_level_and_sends_verified_evidence(tmp_path, monkeypatch):
    hour = timedelta(hours=1)
    first = datetime(2026, 12, 10, 14, tzinfo=UTC)  # 22:00 Beijing
    observed = first + 5 * hour  # 03:00 Beijing
    disputed = observed + hour
    candles = tuple(Candle(first + (i - 1) * hour, first + i * hour, *ohlc, 100)
                    for i, ohlc in enumerate([
                        (1473.25, 1494.00, 1457.57, 1469.89), (1469.88, 1482.67, 1460.32, 1462.74),
                        (1462.73, 1465.83, 1445.14, 1456.58), (1456.57, 1476.92, 1455.53, 1471.92),
                        (1471.92, 1476.69, 1467.25, 1468.50), (1468.50, 1473.37, 1459.72, 1463.22),
                        (1463.23, 1478.95, 1461.42, 1471.68),
                        (1471.68, 1501.00, 1470.00, 1494.00),  # touches on the close, exceeds intrabar
                        (1494.00, 1501.00, 1490.00, 1495.00),  # genuinely closes beyond, AI unavailable
                        (1495.00, 1501.00, 1492.00, 1495.50),
                    ]))
    position = {"symbol": "ETHUSDT", "side": "SHORT", "entryPrice": "1480.76", "quantity": "0.100",
                "updateTime": 1796900000000}
    credentials, config = live.BinanceCredentials("key", "secret"), DeepSeekConfig("test")
    cutoff = observed
    calls = []
    ledger = tmp_path / "live.sqlite3"
    monkeypatch.setattr(live, "read_server_time", lambda: (123, cutoff))
    monkeypatch.setattr(live, "read_positions", lambda *_: [position])
    monkeypatch.setattr(live, "read_hedge_mode", lambda *_: False)
    monkeypatch.setattr(live, "read_symbol_configuration", lambda *_: {"margin_type": "ISOLATED", "leverage": 10})
    monkeypatch.setattr(live, "_download_range", lambda *_args, **_opts: candles)

    def completion(_config, payload, *_args):
        market = json.loads(payload)
        levels = market["已登记失效位"]
        ref = {"time": "2026-12-10 22:00", "field": "高", "price": 1}
        if cutoff == observed:
            assert not levels
            return {"positions": [{"side": "SHORT", "action": "继续观察", "reason": "仍在区间内。",
                                    "condition": "小时收盘高于1494确认失效。", "reference": ref, "invalidation": ref}]}
        assert levels["SHORT"]["reference"]["price"] == 1494.0
        if cutoff == disputed + 2 * hour:
            raise live.DeepSeekError("临时不可用")
        return {"positions": [{"side": "SHORT", "action": "全平", "reason": "1471.92 已上破 1482.67。",
                                "condition": "观察1459.72。",
                                "reference": {"time": "2026-12-11 01:00", "field": "收"},
                                "invalidation": {"time": "2026-12-11 03:00", "field": "低"}}]}

    def submit(_credentials, params, *_args):
        calls.append(params)
        return {"order_id": 123, "status": "FILLED", "executed_quantity": "0.100", "average_price": "1495.50"}

    monkeypatch.setattr(live, "request_completion", completion)
    monkeypatch.setattr(live, "submit_order", submit)
    for cutoff in (observed, disputed, disputed + hour, disputed + 2 * hour, disputed + 3 * hour):
        monitor = live.LiveMonitor(ledger)
        monitor.execute_orders = True
        monitor._tick(cutoff, credentials, config)

    confirmed, unavailable, touched, blocked, registered = [report for _, report in monitor.recent()]
    assert registered["close_levels"]["SHORT"]["registered_at"] == "2026-12-11 03:00"
    assert blocked["order"]["status"] == touched["order"]["status"] == "SKIPPED"
    (assessment,) = blocked["results"]["ETHUSDT"]["assessments"]
    assert (assessment["action"], assessment["proposed_action"]) == ("继续观察", "全平")
    assert assessment["close_check"]["close"]["price"] == 1471.68
    assert unavailable["close_levels"] == registered["close_levels"]
    assert "临时不可用" == unavailable["results"]["ETHUSDT"]["error"]
    assert confirmed["order"]["status"] == "FILLED"
    (params,) = calls
    assert (params["side"], params["reduceOnly"], params["quantity"]) == ("BUY", "true", "0.100")
    _, evidence = wecom.trade_messages(confirmed, "2026-12-11 07:00:20", Decimal(0), {}, Decimal(0), {})
    assert "严格高于 1494.0" in evidence and "2026-12-11 07:00 · 1495.5" in evidence
    assert "2026-12-10 22:00 · 高 1494.0" in evidence
    assert "已上破 1482.67" not in evidence and "1459.72" not in evidence


@pytest.mark.parametrize(("price", "high", "low", "expected"), [
    (99, 101, 98, "passed"), (100, 101, 98, "not_breached"), (101, 102, 98, "not_breached"),
])
def test_long_close_requires_strictly_lower_current_close(price, high, low, expected):
    from zec_replay.live_structure import assess_close

    first, now = "2026-01-01 08:00", "2026-01-01 09:00"
    level = {"registered_at": first, "reference": {"time": first, "field": "低", "price": 100}}
    check = assess_close("LONG", "全平", level, None, {now: {"高": high, "低": low, "收": price}}, now,
                         trackable=True)
    assert check["status"] == expected


def test_changed_position_or_flat_hour_does_not_inherit_old_level():
    from zec_replay.live_structure import unchanged_levels

    position = {"side": "SHORT", "quantity": "0.100", "entryPrice": "1480.76", "updateTime": 123}
    levels = {"SHORT": {"registered_at": "2026-12-11 03:00", "reference": {"price": 1494}}}
    report = {"positions": [position], "close_levels": levels}
    assert unchanged_levels(report, [{**position, "quantity": "0.1", "markPrice": "1470"}]) == levels
    for changed in ({"updateTime": 124}, {"updateTime": None}, {"entryPrice": "1480.75"}, {"quantity": "0.2"}):
        assert unchanged_levels(report, [{**position, **changed}]) == {}
    assert unchanged_levels({**report, "positions": []}, [position]) == {}


@pytest.mark.parametrize(("action", "ref_time", "field", "status"), [
    ("全平", "2026-01-01 08:00", "高", "pending"),
    ("继续观察", "2026-01-01 08:00", "高", "registered"),
    ("继续观察", "2026-01-01 08:00", "低", "pending"),
    ("继续观察", "2026-01-01 09:00", "高", "pending"),
    ("继续观察", "2026-01-01 07:00", "高", "pending"),
])
def test_no_same_hour_close_and_candidate_must_cite_an_earlier_bar(action, ref_time, field, status):
    from zec_replay.live_structure import assess_close

    prices = {"2026-01-01 08:00": {"高": 110, "低": 99, "收": 105},
              "2026-01-01 09:00": {"高": 106, "低": 102, "收": 104}}
    check = assess_close("SHORT", action, None, {"time": ref_time, "field": field, "price": 1}, prices,
                         "2026-01-01 09:00", trackable=True)
    assert check["status"] == status
    if status == "registered":
        assert check["level"]["reference"]["price"] == 110
