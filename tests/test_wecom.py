import io
import json
import sqlite3
from datetime import UTC, datetime

import pytest

from zec_replay import wecom
from zec_replay.live import LiveMonitor


WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-only"


def report(action, order_id, quantity="0.1", status="FILLED"):
    positions = [] if action != "全平" else [{"side": "SHORT", "quantity": "0.1"}]
    return {"positions": positions, "order": {"action": action, "status": status, "order_id": order_id,
                                             "executed_quantity": quantity, "average_price": "1500"},
            "results": {"ETHUSDT": {"assessments": [{"action": action, "reason": "关键结构已确认。",
                                                    "condition": "关注下一根小时收盘。"}]}}}


def test_quiet_hours_persist_both_messages_and_use_real_fees(tmp_path, monkeypatch):
    monitor = LiveMonitor(tmp_path / "live.sqlite3")
    conn = monitor._connect()
    notices = wecom.TradeNotifications(conn, WEBHOOK)
    with conn:
        conn.execute("UPDATE wecom_config SET activated_at = '2026-01-01T15:00:00+00:00'")
        conn.executemany("INSERT INTO checks VALUES (?, ?)", [
            ("2026-01-01T15:00:00+00:00", json.dumps(report("开空", 101))),
            ("2026-01-01T16:00:00+00:00", json.dumps(report("全平", 102))),
            ("2026-01-01T17:00:00+00:00", json.dumps(report("开多", 103, quantity="0", status="REJECTED"))),
        ])

    def read_fills(order_id, cutoff):
        return [{"symbol": "ETHUSDT", "orderId": order_id, "id": order_id, "qty": "0.1",
                 "realizedPnl": "0" if order_id == 101 else "1.4",
                 "commission": "0.1", "commissionAsset": "USDT",
                 "time": int(cutoff.timestamp() * 1000) + 32000}]

    messages = []
    monkeypatch.setattr(wecom, "send_message", lambda url, text: messages.append(text))
    notices.enqueue(read_fills)
    notices.deliver(lambda: datetime(2026, 1, 1, 23, 59, 59, tzinfo=UTC))
    assert messages == []
    conn.close()

    conn = sqlite3.connect(monitor.ledger)
    restarted = wecom.TradeNotifications(conn, WEBHOOK)
    morning = lambda: datetime(2026, 1, 2, tzinfo=UTC)
    restarted.deliver(morning)
    restarted.enqueue(read_fills)
    restarted.deliver(morning)
    assert len(messages) == 4
    assert "开空 · 已成交" in messages[0] and "AI 判断：开空" in messages[1]
    assert "平空 · 已成交" in messages[2] and "2026-01-02 00:00:32" in messages[2]
    assert "本单扣 USDT 手续费后：+1.3 USDT" in messages[2]
    assert "策略累计已实现净盈亏：+1.2 USDT" in messages[2]
    assert "AI 判断：全平" in messages[3]
    conn.close()


def test_second_message_retry_does_not_repeat_confirmed_first(tmp_path, monkeypatch):
    monitor = LiveMonitor(tmp_path / "live.sqlite3")
    conn = monitor._connect()
    notices = wecom.TradeNotifications(conn, WEBHOOK)
    with conn:
        conn.execute("INSERT INTO wecom_trades VALUES (?, ?, '0', '{}', 'summary', 'evidence', 0)",
                     ("2026-01-02T00:00:00+00:00", "2026-01-02T08:00:00+08:00"))
    delivered = []

    def send(url, message):
        if message == "evidence" and delivered == ["summary"]:
            raise wecom.NotificationError("temporary failure")
        delivered.append(message)

    monkeypatch.setattr(wecom, "send_message", send)
    morning = lambda: datetime(2026, 1, 2, tzinfo=UTC)
    with pytest.raises(wecom.NotificationError):
        notices.deliver(morning)
    monkeypatch.setattr(wecom, "send_message", lambda url, text: delivered.append(text))
    notices.deliver(morning)
    assert delivered == ["summary", "evidence"]
    conn.close()


def test_webhook_sends_utf8_text_without_mentions(monkeypatch):
    def fake_open(request, *, timeout):
        payload = json.loads(request.data)
        assert request.get_method() == "POST"
        assert payload["msgtype"] == "text"
        assert list(payload["text"]) == ["content"]
        assert len(payload["text"]["content"].encode("utf-8")) <= 2048
        return io.StringIO('{"errcode":0}')

    monkeypatch.setattr(wecom, "urlopen", fake_open)
    wecom.send_message(WEBHOOK, "平仓依据" * 300)


def test_second_notice_waits_if_first_is_sent_just_before_midnight(tmp_path, monkeypatch):
    monitor = LiveMonitor(tmp_path / "live.sqlite3")
    conn = monitor._connect()
    notices = wecom.TradeNotifications(conn, WEBHOOK)
    with conn:
        conn.execute("INSERT INTO wecom_trades VALUES (?, ?, '0', '{}', 'summary', 'evidence', 0)",
                     ("2026-01-01T15:00:00+00:00", "2026-01-01T23:00:00+08:00"))
    before_midnight = datetime(2026, 1, 1, 15, 59, 59, tzinfo=UTC)
    midnight = datetime(2026, 1, 1, 16, tzinfo=UTC)
    clock = iter((before_midnight, before_midnight, midnight))
    delivered = []
    monkeypatch.setattr(wecom, "send_message", lambda url, message: delivered.append(message))
    notices.deliver(lambda: next(clock))
    assert delivered == ["summary"]
    notices.deliver(lambda: datetime(2026, 1, 2, tzinfo=UTC))
    assert delivered == ["summary", "evidence"]
    conn.close()
