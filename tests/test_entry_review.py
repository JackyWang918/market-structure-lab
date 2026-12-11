import json
import sqlite3
from datetime import UTC, datetime, timedelta

from zec_replay import entry_review as entry, live
from zec_replay.deepseek import DeepSeekConfig
from zec_replay.demo import from_closes


def test_market_evidence_ends_at_last_closed_candles_before_fill(monkeypatch):
    start = datetime(2025, 1, 1, tzinfo=UTC)
    filled = start + timedelta(hours=9, minutes=32, seconds=12)
    end = filled.replace(second=0)
    earlier = [100] * 12 + [90]
    rows = [[0, 100, price + 1, price - 1, price, 1, entry._ms(end - (12 - i) * entry.MINUTE) - 1]
            for i, price in enumerate(earlier)]
    rows.append([0, 1, 999, 1, 999, 1, entry._ms(end + entry.MINUTE) - 1])
    hour_bars = from_closes([100] * 9 + [999])
    calls = []

    def minutes(path, **params):
        calls.append((path, params))
        return rows

    monkeypatch.setattr(entry, "request_json", minutes)
    monkeypatch.setattr(entry, "_download_range", lambda start, end: list(hour_bars))
    minute, hour = entry.market_evidence(filled)
    assert calls[0][0] == "/fapi/v1/klines"
    assert calls[0][1]["endTime"] == entry._ms(end) - 1
    assert (minute["close"], minute["low"], minute["relation"]) == ("90", "99", "below")
    assert minute["cutoff"] == end.isoformat()
    assert (hour["close"], hour["relation"]) == ("100", "inside")
    assert hour["cutoff"] == start.replace(hour=9).isoformat()


def test_only_external_increasing_fills_are_saved_once_and_manual_label_survives(tmp_path, monkeypatch):
    ledger = tmp_path / "live.sqlite3"
    cutoff = datetime(2026, 12, 11, 8, tzinfo=UTC)
    filled = cutoff - timedelta(minutes=28, seconds=2)
    expected = {"order": {"order_id": 20}, "positions": []}
    with sqlite3.connect(ledger) as conn:
        conn.execute("CREATE TABLE checks (hour TEXT PRIMARY KEY, result TEXT)")
        conn.execute("INSERT INTO checks VALUES (?, ?)", (cutoff.isoformat(), json.dumps(expected)))

    def fill(id_, order_id, side="SELL", hedge="SHORT"):
        return {"id": id_, "time": entry._ms(filled), "orderId": order_id, "symbol": "ETHUSDT",
                "side": side, "positionSide": hedge, "price": "1444.68", "qty": "0.100"}

    actual = fill(1, 10)
    fills = [actual, actual.copy(), fill(2, 20), fill(3, 30), fill(4, 40, "BUY"), fill(5, 50, hedge="BOTH")]
    monkeypatch.setattr(entry, "account_trades", lambda *args: fills)
    monkeypatch.setattr(entry, "read_server_time", lambda: (0, cutoff))
    order_checks = []

    def read_order(_credentials, path, _, *, symbol, orderId):
        assert path == "/fapi/v1/order"
        order_checks.append(orderId)
        return {"symbol": symbol, "orderId": int(orderId),
                "clientOrderId": "lab-eth-hour-2026121108" if orderId == "30" else "client-abc"}

    monkeypatch.setattr(entry, "signed_request", read_order)
    evidence_calls = []

    def evidence(stamp):
        evidence_calls.append(stamp)
        return [{"interval": "1m"}]

    monkeypatch.setattr(entry, "market_evidence", evidence)
    model_calls = []
    monkeypatch.setattr(entry, "_model_review", lambda config, record: model_calls.append(record["trade_id"]) or "短线走弱")
    options = (ledger, live.BinanceCredentials("synthetic", "synthetic"), DeepSeekConfig("synthetic"),
               cutoff - timedelta(hours=1), cutoff)
    (record,) = entry.review_external_entries(*options, confirm_manual_order=10)
    assert record["source"] == "manual"
    assert record["review_hour"] == cutoff.isoformat()
    assert record["review"] == "短线走弱"
    entry.review_external_entries(*options)
    assert evidence_calls == [filled]
    assert model_calls == ["1"]
    assert set(order_checks) == {"10", "30"}
    assert entry.recent_entry_reviews(ledger) == [record]
    with sqlite3.connect(ledger) as conn:
        assert conn.execute("SELECT result FROM checks").fetchall() == [(json.dumps(expected),)]
