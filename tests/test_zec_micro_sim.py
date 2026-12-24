"""单元测试：覆盖微观结构追踪器、玩法 1（CVD 做市）、玩法 2（爆量插针狙击）与 SQLite 存储。"""

from __future__ import annotations

from pathlib import Path

import pytest

from zec_micro_sim.config import CvdMakerConfig, SpikeSniperConfig
from zec_micro_sim.microstructure import MicrostructureTracker
from zec_micro_sim.storage import init_db, load_summary, record_equity_snapshot, record_trade
from zec_micro_sim.strategies import CvdMakerSim, SpikeSniperSim


def _make_seeded_tracker(base_price: float = 500.0, base_vol: float = 100_000.0) -> MicrostructureTracker:
    tracker = MicrostructureTracker(max_trade_window_sec=120.0, bar_history=60)
    klines = []
    start_ms = 1_700_000_000_000
    for i in range(30):
        ts = start_ms + i * 60_000
        # 0.20% range per 1m bar
        o = base_price
        h = base_price * 1.001
        l = base_price * 0.999
        c = base_price
        klines.append([ts, o, h, l, c, base_vol / o, ts + 59999, base_vol, 100, 0, base_vol * 0.5, 0])
    tracker.seed_from_rest_klines(klines)
    return tracker


def test_microstructure_cvd_and_volume_ratio() -> None:
    tracker = _make_seeded_tracker(base_price=500.0, base_vol=100_000.0)
    assert tracker.atr_pct(30) == pytest.approx(0.002, rel=0.05)

    t0 = 1_700_000_000_000 + 30 * 60_000
    # 主动买入 80,000U (m=False), 主动卖出 20,000U (m=True) => FlowRatio = +0.60
    tracker.on_agg_trade(t0 + 1000, 500.0, 160.0, is_buyer_maker=False)
    tracker.on_agg_trade(t0 + 2000, 500.0, 40.0, is_buyer_maker=True)

    assert tracker.flow_ratio(60.0, t0 + 2000) == pytest.approx(0.60, abs=1e-6)
    assert tracker.current_volume_ratio(30) == pytest.approx(1.0, abs=1e-6)


def test_play1_cvd_blocks_counter_trend_quotes() -> None:
    tracker = _make_seeded_tracker(base_price=500.0)
    sim = CvdMakerSim(CvdMakerConfig(cvd_block_threshold=0.30))
    t0 = 1_700_000_000_000 + 30 * 60_000

    # 疯狂扫货 FlowRatio = +1.0 => 应该拦截空单挂单 (ask_quote=None)，保留买单
    tracker.on_book_ticker(t0 + 1000, 499.9, 500.1)
    tracker.on_agg_trade(t0 + 1000, 500.0, 100.0, is_buyer_maker=False)
    sim.on_tick(t0 + 1000, tracker)
    assert sim.bid_quote is not None
    assert sim.ask_quote is None

    # 疯狂砸盘 FlowRatio < -0.30 => 应该拦截买单挂单 (bid_quote=None)，保留卖单
    tracker.on_agg_trade(t0 + 2000, 500.0, 400.0, is_buyer_maker=True)
    sim.on_tick(t0 + 2000, tracker)
    assert sim.bid_quote is None
    assert sim.ask_quote is not None


def test_play1_cost_protection_and_hard_stop() -> None:
    tracker = _make_seeded_tracker(base_price=500.0)
    cfg = CvdMakerConfig(
        order_notional=100.0,
        min_half_spread=0.005,
        atr_mult=2.5,
        protect_max_units=5,
        profit_floor=0.001,
        stop_loss_pct=0.05,
    )
    sim = CvdMakerSim(cfg)
    t0 = 1_700_000_000_000 + 30 * 60_000

    # 首次报价
    tracker.on_book_ticker(t0 + 1000, 499.9, 500.1)
    sim.on_tick(t0 + 1000, tracker)
    assert sim.bid_quote is not None
    bid_px = sim.bid_quote.price

    # 价格跌穿买单价 -> 买单成交 (inv = +1)
    tracker.on_book_ticker(t0 + 2000, bid_px - 0.5, bid_px - 0.1)
    fills = sim.on_tick(t0 + 2000, tracker)
    assert len(fills) == 1
    assert fills[0]["action"] == "OPEN_LONG"
    assert sim.account.inv_units == 1

    # 价格继续下跌 2%，但未触及 5% 硬止损 -> 成本保护应保证卖单不低于 avg_entry * (1 + profit_floor)
    tracker.on_book_ticker(t0 + 10_000, bid_px * 0.98 - 0.1, bid_px * 0.98 + 0.1)
    sim.on_tick(t0 + 10_000, tracker)
    assert sim.ask_quote is not None
    assert sim.ask_quote.price >= sim.account.avg_entry * (1.0 + cfg.profit_floor) - 1e-9

    # 价格暴跌 6% -> 触发 5% 硬止损全平
    tracker.on_book_ticker(t0 + 20_000, bid_px * 0.94, bid_px * 0.94 + 0.2)
    stop_fills = sim.on_tick(t0 + 20_000, tracker)
    assert len(stop_fills) == 1
    assert stop_fills[0]["action"] == "STOP_LONG"
    assert sim.account.inv_units == 0
    assert sim.account.qty == 0.0


def test_play2_spike_sniper_full_lifecycle_tp() -> None:
    tracker = _make_seeded_tracker(base_price=500.0, base_vol=100_000.0)
    cfg = SpikeSniperConfig(
        order_notional=300.0,
        vol_spike_mult=3.0,
        price_spike_pct=0.008,
        confirm_window_sec=20.0,
        confirm_flow_flip=0.15,
        tp_pct=0.006,
        sl_pct=0.005,
    )
    sniper = SpikeSniperSim(cfg)
    t0 = 1_700_000_000_000 + 30 * 60_000

    # 1. 出现 1m 爆量砸盘：成交额 350,000U (3.5x)，跌幅 -1.0% (500 -> 495)
    tracker.on_agg_trade(t0 + 1000, 500.0, 10.0, is_buyer_maker=True)
    tracker.on_agg_trade(t0 + 5000, 495.0, 700.0, is_buyer_maker=True)
    tracker.on_book_ticker(t0 + 5000, 494.9, 495.1)
    sniper.on_tick(t0 + 5000, tracker)
    assert sniper.state == "ARMED_LONG"

    # 2. 22 秒后旧砸盘单滑出 20s 窗口，主动买盘反攻 -> 挂出 Maker 买单
    tracker.on_agg_trade(t0 + 27_000, 495.2, 50.0, is_buyer_maker=False)
    tracker.on_book_ticker(t0 + 27_000, 495.1, 495.3)
    sniper.on_tick(t0 + 27_000, tracker)
    assert sniper.state == "PENDING_ENTRY"
    assert sniper.entry_quote is not None
    entry_px = sniper.entry_quote.price

    # 3. 盘口回踩穿透进场买单 -> 成交进入持仓
    tracker.on_book_ticker(t0 + 30_000, entry_px - 0.2, entry_px - 0.05)
    fills = sniper.on_tick(t0 + 30_000, tracker)
    assert len(fills) == 1
    assert fills[0]["action"] == "OPEN_LONG"
    assert sniper.state == "IN_POSITION"

    # 4. 反弹 +0.7% 打穿 Maker 止盈单 -> 落袋归零
    tp_px = sniper.tp_quote.price
    tracker.on_book_ticker(t0 + 45_000, tp_px + 0.1, tp_px + 0.3)
    tp_fills = sniper.on_tick(t0 + 45_000, tracker)
    assert len(tp_fills) == 1
    assert tp_fills[0]["action"] == "CLOSE_LONG"
    assert tp_fills[0]["realized_pnl"] > 0
    assert sniper.state == "IDLE"
    assert sniper.account.inv_units == 0


def test_storage_roundtrip(tmp_path: Path) -> None:
    db = tmp_path / "sim.sqlite3"
    init_db(db)
    record_trade(
        {
            "ts_ms": 1_700_000_000_000,
            "strategy": "play1_cvd_mm",
            "side": "BUY",
            "action": "OPEN_LONG",
            "price": 500.0,
            "qty": 0.2,
            "notional": 100.0,
            "fee": 0.02,
            "realized_pnl": 0.0,
            "inv_units": 1,
            "flow_ratio": 0.12,
            "reason": "test",
        },
        db,
    )
    record_equity_snapshot(
        {
            "ts_ms": 1_700_000_060_000,
            "strategy": "play1_cvd_mm",
            "mark_price": 501.0,
            "cash_balance": 999.98,
            "unrealized_pnl": 0.20,
            "equity": 1000.18,
            "max_dd_pct": 0.01,
            "inv_units": 1,
            "notional": 100.2,
            "flow_ratio_60s": 0.10,
            "atr_pct": 0.002,
            "trades_count": 1,
            "total_fees": 0.02,
        },
        db,
    )
    summary = load_summary(db)
    assert summary["exists"] is True
    assert summary["strategies"]["play1_cvd_mm"]["trades_count"] == 1
    assert summary["strategies"]["play1_cvd_mm"]["equity"] == pytest.approx(1000.18)
    assert len(summary["recent_trades"]) == 1
