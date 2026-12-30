"""multi_mm_sim 单元测试：轻量追踪器、方案 B 策略联动、持久化与重启恢复。"""

from __future__ import annotations

from pathlib import Path

from multi_mm_sim.config import (
    DEFAULT_SYMBOLS,
    build_book_ws_url,
    build_default_maker_config,
    build_kline_ws_url,
)
from multi_mm_sim.runner import _needs_immediate_tick, restore_sim_states, save_sim_states
from multi_mm_sim.storage import (
    init_db,
    load_summary,
    record_equity_snapshots_batch,
    record_trade,
)
from multi_mm_sim.tracker import LightweightKlineTracker
from zec_micro_sim.strategies import CvdMakerSim


def _make_rest_kline(open_ms: int, o: float, h: float, l: float, c: float, qv: float, tbq: float) -> list:
    return [open_ms, str(o), str(h), str(l), str(c), "100", open_ms + 59999, str(qv), 50, "50", str(tbq), "0"]


def test_tracker_seed_atr_trend_and_flow() -> None:
    tr = LightweightKlineTracker("SOLUSDT", bar_history=60)
    base_ms = 1_700_000_000_000
    klines = [
        _make_rest_kline(base_ms + i * 60_000, 100.0, 100.5, 99.5, 100.0, 10_000.0, 8_000.0)
        for i in range(60)
    ]
    assert tr.seed_from_rest_klines(klines) == 60
    assert tr.closed_bars_count == 60
    assert abs(tr.atr_pct(60) - 0.01) < 1e-6
    assert abs(tr.window_return_pct(60) - 0.0) < 1e-6

    # Live unclosed 1m kline 30s into the bar with strong sell flow (tbq=0, qv=10000)
    # Blended with 50% of previous closed bar (tbq=8000, qv=10000):
    # total_q = 15000, buy_q = 4000 => ratio = (8000 - 15000) / 15000 = -0.4667
    cur_open = base_ms + 60 * 60_000
    closed = tr.on_kline_1m(
        cur_open + 30_000,
        {
            "t": cur_open,
            "o": "100.0",
            "h": "100.2",
            "l": "99.4",
            "c": "99.5",
            "q": "10000.0",
            "Q": "0.0",
            "x": False,
        },
    )
    assert closed is False
    flow = tr.flow_ratio(60.0, cur_open + 30_000)
    assert -0.48 < flow < -0.45

    # Closing the bar rolls the 60-bar buffer cleanly without growing beyond maxlen
    closed2 = tr.on_kline_1m(
        cur_open + 60_000,
        {
            "t": cur_open,
            "o": "100.0",
            "h": "100.2",
            "l": "99.4",
            "c": "99.5",
            "q": "20000.0",
            "Q": "10000.0",
            "x": True,
        },
    )
    assert closed2 is True
    assert tr.closed_bars_count == 60
    assert abs(tr.window_return_pct(60) - (-0.005)) < 1e-6


def test_scheme_b_config_and_immediate_tick_fast_path() -> None:
    cfg = build_default_maker_config()
    assert cfg.initial_capital == 500.0
    assert cfg.order_notional == 100.0
    assert cfg.min_half_spread == 0.0050
    assert cfg.stop_loss_pct == 0.12
    assert cfg.stop_cooldown_sec == 86400.0
    assert cfg.daily_loss_limit_usd == 160.0

    book_url = build_book_ws_url(DEFAULT_SYMBOLS)
    kline_url = build_kline_ws_url(DEFAULT_SYMBOLS)
    assert len(DEFAULT_SYMBOLS) == 6
    assert "/public/stream?" in book_url and "hypeusdt@bookTicker" in book_url
    assert "/market/stream?" in kline_url and "solusdt@kline_1m" in kline_url
    assert "aggTrade" not in book_url and "aggTrade" not in kline_url

    tr = LightweightKlineTracker("HYPEUSDT")
    sim = CvdMakerSim(cfg)
    ts = 1_700_000_000_000
    tr.on_book_ticker(ts, 20.0, 20.01)
    fills = sim.on_tick(ts, tr)
    assert fills == []
    assert sim.bid_quote is not None and sim.ask_quote is not None
    assert _needs_immediate_tick(sim, 20.0, 20.01) is False

    # Penetrate bid quote -> fast path must trigger immediately
    assert _needs_immediate_tick(sim, sim.bid_quote.price - 0.02, sim.bid_quote.price - 0.01) is True
    tr.on_book_ticker(ts + 500, sim.bid_quote.price - 0.02, sim.bid_quote.price - 0.01)
    fills2 = sim.on_tick(ts + 500, tr)
    assert len(fills2) == 1
    assert fills2[0]["action"] == "OPEN_LONG"
    assert sim.account.inv_units == 1

    # Drop 12.5% -> triggers hard stop fast path and 24h cooldown
    crash_px = sim.account.avg_entry * 0.875
    assert _needs_immediate_tick(sim, crash_px, crash_px + 0.01) is True
    tr.on_book_ticker(ts + 10_000, crash_px, crash_px + 0.01)
    fills3 = sim.on_tick(ts + 10_000, tr)
    assert len(fills3) == 1
    assert fills3[0]["action"] == "STOP_LONG"
    assert sim.account.inv_units == 0
    assert sim.status_dict(ts + 10_000, tr)["cooldown_remaining_sec"] >= 86399


def test_storage_and_checkpoint_roundtrip(tmp_path: Path) -> None:
    db = tmp_path / "test_multi_mm.sqlite3"
    init_db(db)

    cfg = build_default_maker_config()
    sims = {"HYPEUSDT": CvdMakerSim(cfg), "SOLUSDT": CvdMakerSim(cfg)}
    tr_hype = LightweightKlineTracker("HYPEUSDT")
    tr_sol = LightweightKlineTracker("SOLUSDT")

    ts = 1_700_000_000_000
    tr_hype.on_book_ticker(ts, 20.0, 20.01)
    tr_sol.on_book_ticker(ts, 150.0, 150.05)

    ev = sims["HYPEUSDT"].account.execute_unit_fill(
        ts_ms=ts,
        side="BUY",
        price=20.0,
        unit_notional=50.0,
        fee_rate=0.0002,
        flow_ratio=0.1,
        reason="test_fill",
    )
    record_trade("HYPEUSDT", ev, db)
    record_equity_snapshots_batch(
        [
            ("HYPEUSDT", sims["HYPEUSDT"].status_dict(ts, tr_hype)),
            ("SOLUSDT", sims["SOLUSDT"].status_dict(ts, tr_sol)),
        ],
        db,
    )
    save_sim_states(sims, db)

    summary = load_summary(db, recent_limit=5)
    assert summary["exists"] is True
    assert set(summary["symbols"].keys()) == {"HYPEUSDT", "SOLUSDT"}
    assert summary["symbols"]["HYPEUSDT"]["trades_count"] == 1
    assert len(summary["recent_trades"]) == 1

    # Restore into fresh instances
    fresh = {"HYPEUSDT": CvdMakerSim(cfg), "SOLUSDT": CvdMakerSim(cfg)}
    assert restore_sim_states(fresh, db) == 2
    assert fresh["HYPEUSDT"].account.inv_units == 1
    assert abs(fresh["HYPEUSDT"].account.avg_entry - 20.0) < 1e-9
