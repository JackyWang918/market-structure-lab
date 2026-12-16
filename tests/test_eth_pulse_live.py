from datetime import UTC, datetime, timedelta
from decimal import Decimal

from zec_replay.backtest import Setup
from zec_replay.deepseek import Position

from eth_pulse_live.config import LIGHT_QUANTITY, NORMAL_QUANTITY
from eth_pulse_live.storage import (
    get_dry_cash,
    load_active_position,
    save_active_position,
    set_dry_cash,
)
from eth_pulse_live.strategy import (
    ALLOWED_COMBINATIONS,
    ActivePosition,
    compute_pulse_metrics,
    map_quantity,
)


def test_pulse_metrics_detection():
    bars = [
        {"open": 2000.0, "high": 2005.0, "low": 1998.0, "close": 2002.0},  # 0.1%
        {"open": 2000.0, "high": 2015.0, "low": 1999.0, "close": 2012.0},  # 0.6% -> pulse
    ]
    m = compute_pulse_metrics(bars)
    assert m.bar_count == 2
    assert m.has_pulse is True
    assert m.pulse_count == 1
    assert abs(m.max_body_pct - 0.6) < 1e-6


def test_pulse_metrics_below_threshold():
    bars = [
        {"open": 2000.0, "high": 2012.0, "low": 1995.0, "close": 2008.0},  # 0.4% < 0.5%
    ]
    m = compute_pulse_metrics(bars)
    assert m.has_pulse is False
    assert m.pulse_count == 0


def test_whitelist_and_quantity_mapping():
    assert ALLOWED_COMBINATIONS == {
        "横盘收破下沿": True,
        "两根强反弹": True,
        "急跌后急反抽": False,
    }
    assert map_quantity(1.0) == NORMAL_QUANTITY == Decimal("0.3")
    assert map_quantity(1.0 / 3.0) == LIGHT_QUANTITY == Decimal("0.1")


def test_storage_roundtrip(tmp_path):
    db = tmp_path / "test.sqlite3"
    assert get_dry_cash(db) == 1000.0
    set_dry_cash(1050.5, db)
    assert get_dry_cash(db) == 1050.5

    pos = ActivePosition(
        side="SHORT",
        quantity=Decimal("0.3"),
        entry_price=2500.0,
        opened_at=datetime(2026, 12, 16, 2, 0, tzinfo=UTC),
        reason="横盘收破下沿",
        invalidation=2530.0,
        entry_fee=0.375,
    )
    save_active_position("DRY_RUN", pos, db)
    loaded = load_active_position("DRY_RUN", db)
    assert loaded == pos
    save_active_position("DRY_RUN", None, db)
    assert load_active_position("DRY_RUN", db) is None


def test_end_to_end_dry_run_signal_and_execution(tmp_path):
    """使用本地 2026 真实 K 线（2026-01-31 09:00 UTC 大空单）验证完整 DRY_RUN 决策与账本流转。"""
    from pathlib import Path
    from zec_replay.klines_2026 import KLINES_DB_PATH, query_klines
    from research.verify_eth_1m_report import load_dataset
    from eth_pulse_live.config import RuntimeConfig
    from eth_pulse_live.engine import _execute_decision
    from eth_pulse_live.storage import list_recent_orders
    from eth_pulse_live.strategy import evaluate_hour

    if not KLINES_DB_PATH.is_file():
        return

    candles, _, _, _ = load_dataset()
    # 2026-01-31 09:00 UTC 是 08:00-09:00 信号小时收盘点（报告中第一大盈利空单）
    target_cutoff = datetime(2026, 1, 31, 9, 0, tzinfo=UTC)
    idx = next(i for i, c in enumerate(candles) if c.close_time == target_cutoff)
    window_1h = candles[: idx + 1]
    sig_start_ms = int((target_cutoff - timedelta(hours=1)).timestamp() * 1000)
    sig_end_ms = int(target_cutoff.timestamp() * 1000)
    rows_1m = query_klines("1m", sig_start_ms, sig_end_ms, KLINES_DB_PATH)

    decision = evaluate_hour(window_1h, rows_1m, active_position=None)
    assert decision.pulse.has_pulse is True
    assert decision.action == "OPEN_SHORT"
    assert decision.open_reason == "横盘收破下沿"
    assert decision.open_quantity == Decimal("0.3")

    db = tmp_path / "e2e.sqlite3"
    cfg = RuntimeConfig(mode="DRY_RUN")
    pos_after, exec_res = _execute_decision(
        cfg, None, target_cutoff, window_1h[-1].close, None, decision, db_path=db
    )
    assert pos_after is not None
    assert pos_after.side == "SHORT"
    assert pos_after.quantity == Decimal("0.3")
    assert exec_res["opened_order"]["status"] == "SIMULATED"
    assert len(list_recent_orders(path=db)) == 1


def test_order_book_parse_and_storage(tmp_path):
    from eth_pulse_live.order_book import format_order_book_line, parse_order_book
    from eth_pulse_live.storage import list_recent_order_books, save_order_book_snapshot

    raw = {
        "T": 1765857600000,
        "bids": [["2000.00", "500.0"], ["1999.90", "1500.0"]],
        "asks": [["2000.10", "300.0"], ["2000.20", "700.0"]],
    }
    book = parse_order_book(raw)
    assert book["best_bid"] == 2000.0
    assert book["best_ask"] == 2000.1
    assert book["top_bid_wall"]["price"] == 1999.9
    assert book["top_ask_wall"]["price"] == 2000.2
    assert book["depth_imbalance"] > 0
    line = format_order_book_line(book)
    assert line and "最大买墙 1999.90" in line

    db = tmp_path / "ob.sqlite3"
    save_order_book_snapshot(book, cutoff_utc="2026-12-16T04:00:00+00:00", path=db)
    rows = list_recent_order_books(limit=5, path=db)
    assert len(rows) == 1
    assert rows[0]["best_bid"] == 2000.0


