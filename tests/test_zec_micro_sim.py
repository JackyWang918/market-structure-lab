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


def test_play1_v2_tighter_spread_and_30s_refresh() -> None:
    tracker = _make_seeded_tracker(base_price=500.0)  # ATR = 0.20%
    sim = CvdMakerSim()  # v2 默认: atr_mult=1.2, min=0.15%, max=0.60%, refresh=30s
    t0 = 1_700_000_000_000 + 30 * 60_000

    tracker.on_book_ticker(t0 + 1000, 499.9, 500.1)
    sim.on_tick(t0 + 1000, tracker)
    assert sim.bid_quote is not None and sim.ask_quote is not None
    # 1.2 * 0.20% = 0.24% -> bid ≈ 498.8, ask ≈ 501.2
    assert sim.bid_quote.price == pytest.approx(500.0 * (1.0 - 0.0024), rel=1e-3)
    first_bid = sim.bid_quote.price

    # 10 秒后价格微移但未到 30 秒刷新周期，挂单应保持原地不动（不再每 5s 追价跑远）
    tracker.on_book_ticker(t0 + 11_000, 500.4, 500.6)
    sim.on_tick(t0 + 11_000, tracker)
    assert sim.bid_quote.price == first_bid

    # 31 秒后触发正常重挂，跟随新中价
    tracker.on_book_ticker(t0 + 32_000, 500.4, 500.6)
    sim.on_tick(t0 + 32_000, tracker)
    assert sim.bid_quote.price > first_bid


def test_play2_v2_trend_filter_and_dynamic_atr_threshold() -> None:
    # 构造 30 根 1m K 线，从 500 单边涨到 512 (+2.4%)，每根振幅 0.40%
    tracker = MicrostructureTracker(max_trade_window_sec=120.0, bar_history=60)
    klines = []
    start_ms = 1_700_000_000_000
    for i in range(30):
        ts = start_ms + i * 60_000
        o = 500.0 + i * 0.4
        c = o + 0.4
        h = c * 1.002
        l = o * 0.998
        klines.append([ts, o, h, l, c, 200.0, ts + 59999, 100_000.0, 100, 0, 50_000.0, 0])
    tracker.seed_from_rest_klines(klines)

    sniper = SpikeSniperSim()  # v2 默认: price_spike_pct=1.2%, atr_mult=3.5, trend_block_pct=1.5%
    t0 = start_ms + 30 * 60_000

    # 在 +2.4% 强上升趋势中出现 +1.8% 爆量拉升 -> 60m 趋势过滤应拦截逆势做空 (保持 IDLE)
    tracker.on_agg_trade(t0 + 1000, 512.0, 10.0, is_buyer_maker=False)
    tracker.on_agg_trade(t0 + 5000, 521.5, 800.0, is_buyer_maker=False)
    tracker.on_book_ticker(t0 + 5000, 521.4, 521.6)
    sniper.on_tick(t0 + 5000, tracker)
    assert sniper.state == "IDLE"

    # 下一分钟出现顺大势的急跌爆量插针 (-2.0%) -> 应该允许 ARMED_LONG
    t1 = t0 + 60_000
    tracker.on_agg_trade(t1 + 1000, 521.5, 10.0, is_buyer_maker=True)
    tracker.on_agg_trade(t1 + 5000, 511.0, 800.0, is_buyer_maker=True)
    tracker.on_book_ticker(t1 + 5000, 510.9, 511.1)
    sniper.on_tick(t1 + 5000, tracker)
    assert sniper.state == "ARMED_LONG"


def test_play2_v2_pending_entry_cancels_on_flow_reversal() -> None:
    tracker = _make_seeded_tracker(base_price=500.0, base_vol=100_000.0)
    sniper = SpikeSniperSim()
    t0 = 1_700_000_000_000 + 30 * 60_000

    # 1. 震荡市中出现 +1.5% 爆量拉升 -> ARMED_SHORT
    tracker.on_agg_trade(t0 + 1000, 500.0, 10.0, is_buyer_maker=False)
    tracker.on_agg_trade(t0 + 5000, 507.5, 800.0, is_buyer_maker=False)
    tracker.on_book_ticker(t0 + 5000, 507.4, 507.6)
    sniper.on_tick(t0 + 5000, tracker)
    assert sniper.state == "ARMED_SHORT"

    # 2. 22 秒后卖盘反击 (flow20 = -1.0 <= -0.20) -> 挂 Maker 空单 PENDING_ENTRY
    tracker.on_agg_trade(t0 + 27_000, 507.3, 40.0, is_buyer_maker=True)
    tracker.on_book_ticker(t0 + 27_000, 507.2, 507.4)
    sniper.on_tick(t0 + 27_000, tracker)
    assert sniper.state == "PENDING_ENTRY"
    assert sniper.entry_quote is not None and sniper.entry_quote.side == "SELL"

    # 3. 尚未穿透挂单价前，主动买盘反扑把 flow20 翻正 -> 应立即撤单回 IDLE，避免逆向选择
    tracker.on_agg_trade(t0 + 30_000, 507.35, 100.0, is_buyer_maker=False)
    tracker.on_book_ticker(t0 + 30_000, 507.25, 507.38)
    fills = sniper.on_tick(t0 + 30_000, tracker)
    assert fills == []
    assert sniper.state == "IDLE"
    assert sniper.entry_quote is None


def test_play1_stop_cooldown_and_daily_circuit_breaker() -> None:
    tracker = _make_seeded_tracker(base_price=500.0)
    cfg = CvdMakerConfig(
        order_notional=100.0,
        min_half_spread=0.005,
        atr_mult=2.5,
        stop_loss_pct=0.05,
        stop_cooldown_sec=3600.0,
        daily_max_stops=2,
        daily_loss_limit_usd=60.0,
    )
    sim = CvdMakerSim(cfg)
    # 选取一个 UTC 当天 01:00:00 的时间戳，留足当天测试空间
    day0_ms = (1_700_000_000_000 // 86_400_000 + 1) * 86_400_000
    t0 = day0_ms + 3600_000

    # 第 1 次建仓并触发 5% 硬止损
    tracker.on_book_ticker(t0, 499.9, 500.1)
    sim.on_tick(t0, tracker)
    bid1 = sim.bid_quote.price
    tracker.on_book_ticker(t0 + 1000, bid1 - 0.5, bid1 - 0.1)
    sim.on_tick(t0 + 1000, tracker)
    assert sim.account.inv_units == 1

    tracker.on_book_ticker(t0 + 2000, bid1 * 0.94, bid1 * 0.94 + 0.2)
    stop1 = sim.on_tick(t0 + 2000, tracker)
    assert len(stop1) == 1 and stop1[0]["action"] == "STOP_LONG"
    st1 = sim.status_dict(t0 + 2000, tracker)
    assert st1["stops_today"] == 1
    assert st1["daily_halted"] is False
    assert st1["cooldown_remaining_sec"] == 3600

    # 冷却期内（30 分钟后）不应挂出任何新单
    tracker.on_book_ticker(t0 + 1800_000, 470.0, 470.2)
    sim.on_tick(t0 + 1800_000, tracker)
    assert sim.bid_quote is None and sim.ask_quote is None

    # 冷却期结束后（61 分钟后）恢复正常挂单
    t_resume = t0 + 3660_000
    tracker.on_book_ticker(t_resume, 470.0, 470.2)
    sim.on_tick(t_resume, tracker)
    assert sim.bid_quote is not None and sim.ask_quote is not None

    # 第 2 次建仓并再次触发 5% 硬止损 -> 触发单日熔断 (daily_max_stops_2)
    bid2 = sim.bid_quote.price
    tracker.on_book_ticker(t_resume + 1000, bid2 - 0.5, bid2 - 0.1)
    sim.on_tick(t_resume + 1000, tracker)
    assert sim.account.inv_units == 1

    tracker.on_book_ticker(t_resume + 2000, bid2 * 0.94, bid2 * 0.94 + 0.2)
    stop2 = sim.on_tick(t_resume + 2000, tracker)
    assert len(stop2) == 1 and stop2[0]["action"] == "STOP_LONG"
    st2 = sim.status_dict(t_resume + 2000, tracker)
    assert st2["stops_today"] == 2
    assert st2["daily_halted"] is True
    assert st2["daily_halt_reason"] == "daily_max_stops_2"

    # 即使冷却期过去 3 小时（仍在同一 UTC 日），依然保持熔断不挂单
    t_still_halted = t_resume + 3 * 3600_000
    tracker.on_book_ticker(t_still_halted, 440.0, 440.2)
    sim.on_tick(t_still_halted, tracker)
    assert sim.bid_quote is None and sim.ask_quote is None

    # 跨到次日 UTC 00:01 -> 自动解除熔断并恢复挂单
    t_next_day = day0_ms + 86_400_000 + 60_000
    tracker.on_book_ticker(t_next_day, 440.0, 440.2)
    sim.on_tick(t_next_day, tracker)
    st_next = sim.status_dict(t_next_day, tracker)
    assert st_next["daily_halted"] is False
    assert st_next["stops_today"] == 0
    assert sim.bid_quote is not None and sim.ask_quote is not None


def test_play1_daily_loss_limit_circuit_breaker() -> None:
    tracker = _make_seeded_tracker(base_price=500.0)
    cfg = CvdMakerConfig(
        order_notional=100.0,
        min_half_spread=0.005,
        atr_mult=2.5,
        stop_loss_pct=0.05,
        stop_cooldown_sec=60.0,
        daily_max_stops=5,
        daily_loss_limit_usd=5.0,  # 单次 100U 5% 硬止损即超 5U 触发单日亏损熔断
    )
    sim = CvdMakerSim(cfg)
    day0_ms = (1_700_000_000_000 // 86_400_000 + 1) * 86_400_000
    t0 = day0_ms + 3600_000

    tracker.on_book_ticker(t0, 499.9, 500.1)
    sim.on_tick(t0, tracker)
    bid1 = sim.bid_quote.price
    tracker.on_book_ticker(t0 + 1000, bid1 - 0.5, bid1 - 0.1)
    sim.on_tick(t0 + 1000, tracker)

    tracker.on_book_ticker(t0 + 2000, bid1 * 0.94, bid1 * 0.94 + 0.2)
    sim.on_tick(t0 + 2000, tracker)
    st = sim.status_dict(t0 + 2000, tracker)
    assert st["daily_halted"] is True
    assert st["daily_halt_reason"] == "daily_loss_limit_5U"


def test_play1_heavy_inventory_smooth_protection_no_instant_cut() -> None:
    """验证第 5->6 份重仓平滑保护：不再断崖贴盘口 best_bid 瞬间割肉。"""
    tracker = _make_seeded_tracker(base_price=800.0)
    cfg = CvdMakerConfig(
        order_notional=100.0,
        max_units=10,
        protect_max_units=5,
        profit_floor=0.0012,
        heavy_min_edge_ratio=0.5,
        min_half_spread=0.0015,
        atr_mult=1.2,
    )
    sim = CvdMakerSim(cfg)
    t0 = 1_700_000_000_000 + 30 * 60_000

    # 模拟已套牢 6 份空单（均价 803.4），现价涨至 828.7（与实盘镜像复现场景一致）
    sim.account.inv_units = -6
    sim.account.avg_entry = 803.4
    sim.account.qty = -(600.0 / 803.4)

    tracker.on_book_ticker(t0 + 1000, 828.72, 828.74)
    sim.on_tick(t0 + 1000, tracker)
    assert sim.bid_quote is not None
    # 第 6 份刚超 protect_max_units=5，应保留 80% 保护，远低于 best_bid(828.72)，不会瞬间割肉
    assert sim.bid_quote.price < 812.0
    assert sim.bid_quote.price < tracker.best_bid - 10.0

    # 即使满仓 -10 份，平空买单仍须低于 mid * (1 - 0.5*hs)，绝不贴盘口 best_bid
    sim.account.inv_units = -10
    sim.account.qty = -(1000.0 / 803.4)
    sim._last_refresh_ms = 0
    sim.on_tick(t0 + 2000, tracker)
    assert sim.bid_quote is not None
    assert sim.bid_quote.price <= tracker.mid * (1.0 - 0.5 * cfg.min_half_spread) + 1e-6
    assert sim.bid_quote.price < tracker.best_bid


def test_play1_slow_trend_blocks_counter_trend_entry() -> None:
    """验证 60m 单边慢涨（+2.4%）即使短期 CVD < 0.35 也能屏蔽逆势空单，但允许减仓。"""
    tracker = MicrostructureTracker(max_trade_window_sec=120.0, bar_history=60)
    start_ms = 1_700_000_000_000
    klines = []
    for i in range(30):
        ts = start_ms + i * 60_000
        o = 800.0 + i * 0.65
        c = o + 0.65
        klines.append([ts, o, c * 1.001, o * 0.999, c, 100.0, ts + 59999, 80_000.0, 50, 0, 40_000.0, 0])
    tracker.seed_from_rest_klines(klines)
    t0 = start_ms + 30 * 60_000

    # 短期 60s FlowRatio = +0.10（远低于 0.35），但 60m 累计涨幅 > +2%
    tracker.on_agg_trade(t0 + 1000, 819.5, 55.0, is_buyer_maker=False)
    tracker.on_agg_trade(t0 + 1500, 819.5, 45.0, is_buyer_maker=True)
    tracker.on_book_ticker(t0 + 1500, 819.4, 819.6)

    sim = CvdMakerSim(CvdMakerConfig(trend_window_bars=60, trend_block_pct=0.015))
    sim.on_tick(t0 + 1500, tracker)
    # 慢涨期禁止新开空单 (ask_quote=None)，允许顺势买单
    assert sim.ask_quote is None
    assert sim.bid_quote is not None

    # 若已有空仓，慢涨期仍允许挂买单减仓，但禁止继续加空
    sim.account.inv_units = -2
    sim.account.avg_entry = 810.0
    sim.account.qty = -(200.0 / 810.0)
    sim._last_refresh_ms = 0
    sim.on_tick(t0 + 2000, tracker)
    assert sim.ask_quote is None
    assert sim.bid_quote is not None


def test_sim_checkpoint_save_and_restore(tmp_path: Path) -> None:
    """验证模拟盘重启恢复：优先从 sim_checkpoint 恢复，老库无 checkpoint 时从快照兜底恢复。"""
    from zec_micro_sim.runner import restore_sim_state, save_sim_state

    db = tmp_path / "sim_ckpt.sqlite3"
    init_db(db)

    p1 = CvdMakerSim()
    p2 = SpikeSniperSim()
    p1.account.cash = 1018.5
    p1.account.inv_units = -2
    p1.account.avg_entry = 805.0
    p1.account.qty = -(200.0 / 805.0)
    p1.account.trades_count = 42
    p1.account.total_fees = 1.24
    p1.account.peak_equity = 1025.0
    p1.account.max_dd_pct = 1.35
    p1._stops_today = 1
    p1._daily_halted = True
    p1._daily_halt_reason = "daily_loss_limit_60U"
    p2.account.cash = 998.13
    p2.account.trades_count = 2

    save_sim_state(p1, p2, db)

    p1_new = CvdMakerSim()
    p2_new = SpikeSniperSim()
    assert restore_sim_state(p1_new, p2_new, db) is True
    assert p1_new.account.cash == pytest.approx(1018.5)
    assert p1_new.account.inv_units == -2
    assert p1_new.account.avg_entry == pytest.approx(805.0)
    assert p1_new.account.trades_count == 42
    assert p1_new._stops_today == 1
    assert p1_new._daily_halted is True
    assert p2_new.account.cash == pytest.approx(998.13)

    # 验证老库（仅有 equity_snapshots、无 sim_checkpoint）的兜底恢复
    db_legacy = tmp_path / "legacy.sqlite3"
    init_db(db_legacy)
    record_equity_snapshot(
        {
            "ts_ms": 1_700_000_060_000,
            "strategy": "play1_cvd_mm",
            "mark_price": 820.0,
            "cash_balance": 1010.0,
            "unrealized_pnl": -10.0,
            "equity": 1000.0,
            "max_dd_pct": 2.0,
            "inv_units": -2,
            "notional": 205.0,
            "flow_ratio_60s": 0.1,
            "atr_pct": 0.002,
            "trades_count": 30,
            "total_fees": 0.8,
        },
        db_legacy,
    )
    p1_leg = CvdMakerSim()
    p2_leg = SpikeSniperSim()
    assert restore_sim_state(p1_leg, p2_leg, db_legacy) is True
    assert p1_leg.account.cash == pytest.approx(1010.0)
    assert p1_leg.account.inv_units == -2
    assert p1_leg.account.qty == pytest.approx(-(205.0 / 820.0))
    assert p1_leg.account.avg_entry == pytest.approx(820.0 + (-10.0) / (205.0 / 820.0))
    assert p1_leg.account.trades_count == 30



