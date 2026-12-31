"""Unit tests for pairs_micro_sim (12-pair real-time orderbook Maker A/B simulator)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from pairs_micro_sim.config import PAIRS, SYMBOLS, PairsSimConfig
from pairs_micro_sim.ledgers import KlineTakerLedger, MakerHedgeLedger
from pairs_micro_sim.storage import (
    init_db,
    load_summary,
    record_equity_snapshot,
    record_maker_attempt,
    record_trade,
    set_state,
)
from pairs_micro_sim.tracker import MultiSymbolTracker


def _seed_pair_tracker(
    sym_a: str = "DOGEUSDT",
    sym_b: str = "1000SHIBUSDT",
    n_bars: int = 150,
    spike_a_pct: float = 0.0,
) -> tuple[MultiSymbolTracker, int]:
    """Create a deterministic tracker where sym_a has ~2x volatility of sym_b."""
    tracker = MultiSymbolTracker(symbols=(sym_a, sym_b), pairs=((sym_a, sym_b, "Meme_A"),))
    t0 = 1_750_000_000_000
    for i in range(n_bars):
        ts = t0 + i * 300_000
        # Small alternating oscillations so vol_a > vol_b and spread has well-defined std
        w_a = 0.004 * math.sin(i * 0.7) + 0.002 * math.cos(i * 1.3)
        w_b = 0.002 * math.sin(i * 0.7)
        pa = 1.0 * math.exp(w_a)
        pb = 1.0 * math.exp(w_b)
        if i == n_bars - 1 and spike_a_pct != 0.0:
            pa *= 1.0 + spike_a_pct
        tracker.on_closed_5m_bar(sym_a, ts, pa)
        tracker.on_closed_5m_bar(sym_b, ts, pb)

    last_ts = t0 + (n_bars - 1) * 300_000 + 300_000
    last_a = tracker.states[sym_a].bars[-1][1]
    last_b = tracker.states[sym_b].bars[-1][1]
    tracker.on_book_ticker(sym_a, last_ts, last_a * 0.9999, last_a * 1.0001)
    tracker.on_book_ticker(sym_b, last_ts, last_b * 0.9999, last_b * 1.0001)
    return tracker, last_ts


def test_universe_has_22_pairs_and_27_symbols() -> None:
    assert len(PAIRS) == 22
    assert len(SYMBOLS) == 27


def test_tracker_vol_parity_signal_and_higher_vol_leg() -> None:
    tracker, ts = _seed_pair_tracker(spike_a_pct=0.04)
    sig = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts, window_bars=144)
    assert sig is not None
    assert sig.common_bars == 144
    assert sig.higher_vol_leg == "A"
    assert sig.beta > 1.0
    assert sig.z_close > 3.5
    assert sig.z_live > 3.5
    assert sig.expected_move_live > 0.006


def test_ledger_a_maker_penetration_400ms_hedge_and_leg_risk() -> None:
    tracker, ts = _seed_pair_tracker(spike_a_pct=0.04)
    cfg = PairsSimConfig(entry_z=3.5, min_expected_move=0.006, hedge_delay_ms=400, hard_stop_pct=0.05)
    ledger = MakerHedgeLedger(cfg)

    sig = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts)
    assert sig is not None

    # 1. Trigger places Post-Only SELL Maker on higher-vol leg A (SHORT spread: Short A, Long B)
    trades, attempts = ledger.on_tick(ts, sig, tracker, is_bar_close=True)
    assert trades == [] and attempts == []
    pk = "DOGEUSDT/1000SHIBUSDT"
    assert pk in ledger.pending_makers
    pm = ledger.pending_makers[pk]
    assert pm.maker_leg == "A" and pm.maker_side == "SELL"
    quote_px = pm.quote_price

    # 2. Best bid below quote_px -> MUST NOT fill (strict penetration)
    tracker.on_book_ticker("DOGEUSDT", ts + 500, quote_px * 0.9995, quote_px * 1.0002)
    sig2 = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts + 500)
    assert sig2 is not None
    ledger.on_tick(ts + 500, sig2, tracker)
    assert pk in ledger.pending_makers

    # 3. Best bid penetrates >= quote_px -> Maker fills, enters PENDING_ENTRY_HEDGE (+400ms)
    ref_b_ask = tracker.states["1000SHIBUSDT"].best_ask
    tracker.on_book_ticker("DOGEUSDT", ts + 1000, quote_px * 1.0001, quote_px * 1.0003)
    sig3 = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts + 1000)
    assert sig3 is not None
    trades, attempts = ledger.on_tick(ts + 1000, sig3, tracker)
    assert len(attempts) == 1 and attempts[0]["outcome"] == "FILLED"
    assert pk not in ledger.pending_makers and pk in ledger.pending_hedges
    assert pk not in ledger.positions

    # 4. At +200ms (before 400ms delay) -> still pending hedge
    tracker.on_book_ticker("1000SHIBUSDT", ts + 1200, ref_b_ask * 1.0008, ref_b_ask * 1.0010)
    sig4 = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts + 1200)
    assert sig4 is not None
    ledger.on_tick(ts + 1200, sig4, tracker)
    assert pk in ledger.pending_hedges and pk not in ledger.positions

    # 5. At +400ms -> Hedge leg B buys at +10bps worse price -> exact negative leg_risk_bps recorded!
    worse_b_ask = ref_b_ask * 1.0010
    tracker.on_book_ticker("1000SHIBUSDT", ts + 1400, worse_b_ask * 0.9998, worse_b_ask)
    sig5 = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts + 1400)
    assert sig5 is not None
    ledger.on_tick(ts + 1400, sig5, tracker)
    assert pk not in ledger.pending_hedges and pk in ledger.positions
    pos = ledger.positions[pk]
    assert pos.entry_mode == "MAKER_A+TAKER"
    assert pos.entry_leg_risk_bps == pytest.approx(-10.0, abs=0.05)

    # 6. Spread reverts back to mean -> TP triggers EXIT Maker -> timeout falls back to Dual-Taker TP
    tracker.on_book_ticker("DOGEUSDT", ts + 60_000, 0.999, 1.000)
    tracker.on_book_ticker("1000SHIBUSDT", ts + 60_000, 1.000, 1.001)
    sig6 = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts + 60_000)
    assert sig6 is not None and sig6.z_live <= 0.0
    ledger.on_tick(ts + 60_000, sig6, tracker)
    assert pk in ledger.pending_makers and ledger.pending_makers[pk].phase == "EXIT"

    # Wait 31s without penetration -> falls back to Taker TP and reconciles cash == initial + net_pnl
    sig7 = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts + 91_000)
    assert sig7 is not None
    trades, attempts = ledger.on_tick(ts + 91_000, sig7, tracker)
    assert len(attempts) == 1 and attempts[0]["outcome"] == "FALLBACK_TAKER"
    assert len(trades) == 1
    tr = trades[0]
    assert tr["reason"] == "TP_TAKER_FALLBACK"
    assert tr["net_pnl"] > 0
    assert ledger.cash == pytest.approx(cfg.initial_capital + tr["net_pnl"], abs=1e-6)


def test_ledger_a_cancels_maker_on_timeout_and_z_decay() -> None:
    tracker, ts = _seed_pair_tracker(spike_a_pct=0.04)
    cfg = PairsSimConfig(entry_z=3.5, min_expected_move=0.006, maker_timeout_sec=30.0)
    ledger = MakerHedgeLedger(cfg)

    sig = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts)
    assert sig is not None
    ledger.on_tick(ts, sig, tracker, is_bar_close=True)
    assert "DOGEUSDT/1000SHIBUSDT" in ledger.pending_makers

    # 31s later with no penetration -> CANCEL_TIMEOUT
    sig2 = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts + 31_000)
    assert sig2 is not None
    _, attempts = ledger.on_tick(ts + 31_000, sig2, tracker)
    assert len(attempts) == 1 and attempts[0]["outcome"] == "CANCEL_TIMEOUT"
    assert ledger.pending_makers == {}


def test_ledger_b_kline_taker_entry_hard_stop_and_cooldown() -> None:
    tracker, ts = _seed_pair_tracker(spike_a_pct=0.04)
    cfg = PairsSimConfig(entry_z=3.5, min_expected_move=0.006, hard_stop_pct=0.020, cooldown_sec=1800.0)
    ledger_b = KlineTakerLedger(cfg)

    sig = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts)
    assert sig is not None

    # Non-bar-close tick MUST NOT enter on Ledger B
    ledger_b.on_tick(ts, sig, tracker, is_bar_close=False)
    assert ledger_b.positions == {}

    # Bar-close tick enters immediately via Dual-Taker
    ledger_b.on_tick(ts, sig, tracker, is_bar_close=True)
    pk = "DOGEUSDT/1000SHIBUSDT"
    assert pk in ledger_b.positions
    assert ledger_b.positions[pk].entry_mode == "DUAL_TAKER"

    # Adverse spike of +8% on Short leg A triggers intrabar Hard SL (-2%) + 30m cooldown
    cur_a = tracker.states["DOGEUSDT"].best_ask
    tracker.on_book_ticker("DOGEUSDT", ts + 10_000, cur_a * 1.079, cur_a * 1.080)
    sig_sl = tracker.compute_pair_signal("DOGEUSDT", "1000SHIBUSDT", "Meme_A", ts + 10_000)
    assert sig_sl is not None
    trades = ledger_b.on_tick(ts + 10_000, sig_sl, tracker, is_bar_close=False)
    assert len(trades) == 1
    assert trades[0]["reason"] == "PNL_STOP"
    assert trades[0]["net_pnl"] < -20.0
    assert ledger_b.cash == pytest.approx(cfg.initial_capital + trades[0]["net_pnl"], abs=1e-6)
    assert ledger_b.cooldown_until_ms[pk] == ts + 10_000 + 1_800_000


def test_default_optimized_risk_params() -> None:
    cfg = PairsSimConfig()
    assert cfg.max_concurrent_pairs == 6
    assert cfg.hard_stop_pct == 0.012
    assert cfg.max_hold_sec == 28800.0
    assert cfg.cooldown_sec == 7200.0


def test_storage_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "pairs_test.sqlite3"
    init_db(db_path)

    record_maker_attempt(
        {
            "ts_ms": 1_750_000_000_000,
            "ledger": "ledger_a_maker_hedge",
            "pair": "DOGEUSDT/1000SHIBUSDT",
            "phase": "ENTRY",
            "maker_symbol": "1000SHIBUSDT",
            "side": "SELL",
            "quote_price": 0.015,
            "outcome": "FILLED",
            "wait_sec": 4.2,
            "z_at_place": 3.8,
            "z_at_end": 3.7,
        },
        db_path,
    )
    record_trade(
        {
            "entry_ts_ms": 1_750_000_000_000,
            "exit_ts_ms": 1_750_003_600_000,
            "ledger": "ledger_a_maker_hedge",
            "pair": "DOGEUSDT/1000SHIBUSDT",
            "sector": "Meme_A",
            "direction": -1,
            "beta": 1.05,
            "entry_z": 3.8,
            "exit_z": -0.1,
            "hold_sec": 3600.0,
            "notional_a": 487.8,
            "notional_b": 512.2,
            "entry_pa": 0.20,
            "entry_pb": 0.015,
            "exit_pa": 0.197,
            "exit_pb": 0.0151,
            "price_pnl": 10.7,
            "funding_pnl": 0.1,
            "fees": 0.7,
            "net_pnl": 10.1,
            "leg_risk_bps": -1.5,
            "entry_mode": "MAKER_B+TAKER",
            "exit_mode": "MAKER_B+TAKER",
            "reason": "TP",
        },
        db_path,
    )
    record_equity_snapshot(
        {
            "ts_ms": 1_750_003_600_000,
            "ledger": "ledger_a_maker_hedge",
            "cash_balance": 2010.1,
            "unrealized_pnl": 0.0,
            "equity": 2010.1,
            "max_dd_pct": 0.1,
            "open_pairs": 0,
            "pending_makers": 0,
            "trades_count": 1,
            "total_fees": 0.7,
            "total_funding": 0.1,
            "maker_fills": 2,
            "maker_attempts": 3,
            "avg_leg_risk_bps": -1.5,
        },
        db_path,
    )
    set_state("live_status", {"ready_symbols": 19, "total_symbols": 19, "total_pairs": 12, "book_msgs": 500, "kline_closes": 19, "entry_z": 3.5, "min_expected_move_pct": 0.6, "top_z_pairs": []}, db_path)

    summary = load_summary(db_path, recent_limit=5)
    assert summary["exists"] is True
    assert summary["ledgers"]["ledger_a_maker_hedge"]["equity"] == pytest.approx(2010.1)
    assert summary["maker_stats"]["ENTRY:FILLED"] == 1
    assert len(summary["recent_trades"]) == 1
