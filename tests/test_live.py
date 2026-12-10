import hmac
import io
import json
from datetime import UTC, datetime
from urllib.parse import urlsplit

import pytest

from zec_replay import live
from zec_replay.deepseek import DeepSeekConfig, candle_time
from zec_replay.demo import from_closes


def position(side="LONG", amount="1"):
    return dict(symbol="ETHUSDT", positionSide=side, positionAmt=amount, entryPrice="100",
                markPrice="103", liquidationPrice="50", unRealizedProfit="3")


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
    (assessment,) = live.analyze_symbol(DeepSeekConfig("test"), "BTCUSDT", holdings, cutoff, cutoff)
    assert assessment["action"] == "全平"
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
