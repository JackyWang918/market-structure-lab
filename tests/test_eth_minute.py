import asyncio
import csv
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from time import time_ns

import pytest
from streamlit.testing.v1 import AppTest

from eth_minute import candles, order_book, trades
from eth_minute.__main__ import export
from eth_minute.storage import open_database
from eth_minute.streams import CollectionCounts


def kline_event(stamp, price="2002", *, closed=True):
    return dict(e="kline", E=stamp + (60_001 if closed else 500), s="ETHUSDT",
                k=dict(t=stamp, T=stamp + 59_999, i="1m", o="2000", h="2003", l="1999", c=price,
                       v="0.300", q="600.00230", n=3, V="0.100", Q="200.00110", x=closed))


def snapshot(stamp):
    event = dict(e="depthUpdate", s="ETHUSDT", T=stamp, u=stamp,
                 b=[(str(2000 - i), "1") for i in range(20)], a=[(str(2001 + i), "2") for i in range(20)])
    return order_book.snapshot_record(event, "test")


def test_kline_stream_keeps_current_out_of_replay_and_splits_volume(monkeypatch, tmp_path):
    async def messages(*_):
        for event in (kline_event(60_000, closed=False), kline_event(60_000), kline_event(120_000, closed=False)):
            yield "feed", event

    monkeypatch.setattr(candles, "messages", messages)
    with closing(open_database(tmp_path / "minute.sqlite3")) as db:
        counts = CollectionCounts()
        asyncio.run(candles.collect(db, counts))
        assert counts.closed_candles == 1
        assert db.execute("SELECT open_time_ms FROM current_candle").fetchone()[0] == 120_000
        assert [tuple(row) for row in db.execute("SELECT * FROM candles")] == [
            (60_000, "2000", "2003", "1999", "2002", "0.300", "600.00230", 3,
             "0.100", "200.00110", "0.200", "400.00120"),
        ]


def test_book_uses_time_weights_and_leaves_reconnects_and_gaps_uncovered():
    rows = [
        (59_500, "a", 100, 80, 1, 0.1),
        (60_500, "a", 200, 80, 2, 0.4),
        (61_500, "a", 300, 80, 3, 0.6),
        (62_500, "b", 400, 80, 4, 0.7),
        (118_500, "b", 500, 80, 5, 0.8),
        (120_100, "b", 999, 80, 9, 0.9),
    ]
    assert order_book.summarize(rows, 60_000) == pytest.approx(
        (4, 3000, 0.05, 1000 / 3, 80, 10 / 3, 0.55, 100, 80, 5),
    )


def test_trade_seconds_split_aggressors_and_drop_incomplete_buckets(monkeypatch, tmp_path):
    async def messages(*_):
        for connection, stamp, trade_id, maker, quantity in (
            ("a", 60_050, 1, False, "0.1"),
            ("a", 61_050, 2, False, "0.2"),
            ("a", 61_150, 3, True, "0.3"),
            ("a", 61_150, 3, True, "0.3"),
            ("a", 64_000, 4, False, "0.1"),
            ("b", 64_500, 5, False, "0.1"),
            ("b", 65_500, 6, False, "0.1"),
            ("b", 66_500, 8, False, "0.1"),
            ("b", 69_500, 9, False, "0.1"),
        ):
            yield connection, dict(e="aggTrade", s="ETHUSDT", T=stamp, a=trade_id, p="2000", q=quantity, m=maker)

    monkeypatch.setattr(trades, "messages", messages)
    with closing(open_database(tmp_path / "minute.sqlite3")) as db:
        asyncio.run(trades.collect(db))
        assert [tuple(row) for row in db.execute("SELECT * FROM trade_seconds")] == [(61_000, "400.0", "600.0")]


def test_export_leaves_missing_book_empty(tmp_path):
    output = tmp_path / "minute.csv"
    db_path = tmp_path / "minute.sqlite3"
    with closing(open_database(db_path)) as db, db:
        db.execute(candles.UPSERT, candles.stream_record(kline_event(60_000))[2])
    with closing(open_database(db_path, read_only=True)) as db:
        assert export(db, output) == (1, 0)
    with output.open(newline="", encoding="utf-8") as file:
        row = next(csv.DictReader(file))
    assert Decimal(row["taker_sell_usdt"]) == Decimal("400.00120")
    assert row["book_coverage_ms"] == "0" and row["book_tw_bid_depth_usdt"] == ""


def test_dashboard_can_switch_to_replay_and_step_to_next_candle(monkeypatch, tmp_path):
    db_path = tmp_path / "minute.sqlite3"
    monkeypatch.setenv("ETH_MINUTE_DB", str(db_path))
    now = time_ns() // 1_000_000
    monkeypatch.setattr("time.time_ns", lambda: now * 1_000_000)
    minute = now // 60_000 * 60_000
    replay_start = minute // 86_400_000 * 86_400_000 - 86_400_000
    with closing(open_database(db_path)) as db, db:
        for stamp, price in ((replay_start, "2001"), (replay_start + 60_000, "1999.50")):
            db.execute(candles.UPSERT, candles.stream_record(kline_event(stamp, price))[2])
            for offset in (500, 1500):
                db.execute("INSERT INTO book_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", snapshot(stamp + offset))
        _, event_time, row = candles.stream_record(kline_event(minute, "2003", closed=False))
        db.execute("INSERT INTO current_candle VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (event_time, *row))

    dashboard = Path(__file__).resolve().parents[1] / "eth_minute/dashboard.py"
    app = AppTest.from_file(dashboard, default_timeout=10).run()
    assert not app.exception
    assert app.metric[0].value == "2,003.00 USDT"
    assert [(metric.label, metric.value) for metric in app.metric[-4:]] == [
        ("K 线价差", "4.00 USDT"), ("K 线涨跌", "+0.150%"), ("振幅", "0.200%"), ("盘口覆盖", "0.0%"),
    ]
    app.get("segmented_control")[0].set_value("回放").run()
    assert not app.exception
    assert app.metric[0].value == "2,001.00 USDT"
    assert app.metric[4].delta == "+1.00 USDT"
    assert len(app.dataframe) == 1
    next(button for button in app.button if button.label == "下一根").click().run()
    assert not app.exception
    assert app.metric[0].value == "1,999.50 USDT"
    assert app.metric[4].value == "-0.025%"
    assert app.metric[4].delta == "-0.50 USDT"
    app.get("segmented_control")[1].set_value("秒级细看").run()
    assert not app.exception
    assert any("暂无秒级主动成交" in caption.value for caption in app.caption)
