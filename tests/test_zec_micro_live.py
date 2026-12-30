"""单元测试：覆盖 Play1LiveEngine 实盘执行逻辑（GTX 拒单、部分成交、Algo 硬止损、持久化恢复与币种隔离）。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cs_mom_live.config import DEFAULT_EXCLUDE_SYMBOLS as CS_MOM_EXCLUDES
from h3b_mr_live.config import (
    DEFAULT_EXCLUDE_SYMBOLS as H3B_EXCLUDES,
    DEFAULT_SYMBOLS as H3B_DEFAULTS,
)
from zec_micro_sim.config import LivePlay1Config
from zec_micro_sim.exchange import ExchangeApiError, SymbolFilter
from zec_micro_sim.live_engine import Play1LiveEngine
from zec_micro_sim.microstructure import MicrostructureTracker


class FakeFuturesExchange:
    """内存模拟币安期货客户端，精确记录每次下单/撤单/止损单调用。"""

    def __init__(self, *, reject_next_gtx: bool = False, avail_usdt: float = 500.0) -> None:
        self.margin_settings: list[tuple[str, str, int]] = []
        self.placed_limits: list[dict[str, Any]] = []
        self.canceled_orders: list[str] = []
        self.placed_stops: list[dict[str, Any]] = []
        self.canceled_algos: list[str] = []
        self.market_closes: list[dict[str, Any]] = []
        self.reject_next_gtx = reject_next_gtx
        self.avail_usdt = avail_usdt
        self.pos_qty = 0.0
        self.avg_entry = 0.0
        self._oid = 1000
        self._aid = 9000

    def get_symbol_filter(self, symbol: str) -> SymbolFilter:
        return SymbolFilter(
            step_size=Decimal("0.001"),
            tick_size=Decimal("0.01"),
            min_notional=5.0,
            min_qty=Decimal("0.001"),
        )

    def ensure_symbol_settings(self, symbol: str, margin_type: str, leverage: int) -> None:
        self.margin_settings.append((symbol, margin_type, leverage))

    def get_available_balance(self, asset: str = "USDT") -> float:
        return self.avail_usdt

    def get_position(self, symbol: str) -> dict[str, Any]:
        return {
            "qty": self.pos_qty,
            "avg_entry": self.avg_entry,
            "unrealized_pnl": 0.0,
            "isolated_margin": abs(self.pos_qty) * self.avg_entry / 10.0 if self.avg_entry else 0.0,
            "liq_price": 0.0,
            "active_sides": 1 if abs(self.pos_qty) > 1e-9 else 0,
        }

    def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        return []

    def get_open_algo_orders(self, symbol: str) -> list[dict[str, Any]]:
        return []

    def place_post_only_limit(
        self,
        *,
        symbol: str,
        side: str,
        price: Decimal,
        quantity: Decimal,
        reduce_only: bool,
        position_side: str,
        client_order_id: str,
    ) -> dict[str, Any]:
        if self.reject_next_gtx:
            self.reject_next_gtx = False
            return {
                "rejected_post_only": True,
                "order_id": "",
                "client_order_id": client_order_id,
                "price": float(price),
                "orig_qty": float(quantity),
                "status": "REJECTED_GTX",
            }
        self._oid += 1
        rec = {
            "rejected_post_only": False,
            "order_id": str(self._oid),
            "client_order_id": client_order_id,
            "side": side,
            "price": float(price),
            "orig_qty": float(quantity),
            "reduce_only": reduce_only,
            "position_side": position_side,
            "status": "NEW",
        }
        self.placed_limits.append(rec)
        return rec

    def cancel_order(self, *, symbol: str, order_id: str) -> bool:
        self.canceled_orders.append(order_id)
        return True

    def place_stop_market_algo(
        self,
        *,
        symbol: str,
        close_side: str,
        position_side: str,
        quantity: Decimal,
        trigger_price: Decimal,
        client_algo_id: str,
    ) -> dict[str, Any]:
        self._aid += 1
        rec = {
            "algo_id": str(self._aid),
            "close_side": close_side,
            "position_side": position_side,
            "trigger_price": float(trigger_price),
            "quantity": float(quantity),
            "client_algo_id": client_algo_id,
        }
        self.placed_stops.append(rec)
        return rec

    def cancel_algo_order(self, *, algo_id: str) -> bool:
        self.canceled_algos.append(algo_id)
        return True

    def place_market_close(
        self,
        *,
        symbol: str,
        side: str,
        position_side: str,
        quantity: Decimal,
        client_order_id: str,
    ) -> dict[str, Any]:
        self.market_closes.append(
            {
                "side": side,
                "position_side": position_side,
                "quantity": float(quantity),
                "client_order_id": client_order_id,
            }
        )
        self.pos_qty = 0.0
        self.avg_entry = 0.0
        return {"order_id": "99999", "avg_price": 700.0, "executed_qty": float(quantity)}


def _seeded_tracker(price: float = 775.0) -> MicrostructureTracker:
    tracker = MicrostructureTracker(max_trade_window_sec=120.0, bar_history=60)
    t0 = 1_798_000_000_000
    klines = [
        [t0 + i * 60_000, price, price * 1.001, price * 0.999, price, 100.0, t0 + i * 60_000 + 59999, 77500.0, 50, 0, 38750.0, 0]
        for i in range(30)
    ]
    tracker.seed_from_rest_klines(klines)
    tracker.on_book_ticker(t0 + 30 * 60_000, price - 0.1, price + 0.1)
    return tracker


def test_other_live_strategies_allow_zecusdt_after_zec_live_stopped() -> None:
    assert "ZECUSDT" not in H3B_EXCLUDES
    assert "ZECUSDT" not in H3B_DEFAULTS
    assert "ZECUSDT" not in CS_MOM_EXCLUDES


def test_live_engine_startup_quotes_keep_queue_and_gtx_reject(tmp_path: Path) -> None:
    ex = FakeFuturesExchange(reject_next_gtx=True)
    cfg = LivePlay1Config(
        mode="LIVE",
        margin_type="ISOLATED",
        leverage=10,
        order_notional=50.0,
        max_units=10,
        db_path=tmp_path / "live.sqlite3",
    )
    engine = Play1LiveEngine(cfg, ex)  # type: ignore[arg-type]
    tracker = _seeded_tracker(775.0)
    t0 = 1_798_002_000_000

    engine.startup(t0)
    assert ex.margin_settings == [("ZECUSDT", "ISOLATED", 10)]

    # 首次报价：买单触发一次 GTX 拒单，卖单成功挂出
    engine.on_tick(t0, tracker)
    assert engine.diag["gtx_rejects"] == 1
    assert engine.bid_order is None
    assert engine.ask_order is not None
    first_ask_id = engine.ask_order.order_id

    # 61 秒后价格未变：卖单原地保留（不撤单），买单补挂成功
    engine.on_tick(t0 + 61_000, tracker)
    assert engine.diag["orders_kept"] == 1
    assert engine.ask_order.order_id == first_ask_id
    assert engine.bid_order is not None
    # 50U / ~773 ≈ 0.064 ZEC
    assert 0.060 <= engine.bid_order.qty <= 0.070


def test_live_engine_partial_fill_stop_sync_and_restart_persistence(tmp_path: Path) -> None:
    ex = FakeFuturesExchange()
    db_path = tmp_path / "live.sqlite3"
    cfg = LivePlay1Config(
        mode="LIVE",
        order_notional=50.0,
        stop_loss_pct=0.05,
        stop_cooldown_sec=3600.0,
        daily_max_stops=2,
        daily_loss_limit_usd=30.0,
        db_path=db_path,
    )
    engine = Play1LiveEngine(cfg, ex)  # type: ignore[arg-type]
    tracker = _seeded_tracker(775.0)
    day0_ms = (1_798_000_000_000 // 86_400_000 + 1) * 86_400_000
    t0 = day0_ms + 3600_000

    engine.startup(t0)
    engine.on_tick(t0, tracker)
    assert engine.bid_order is not None
    bid_oid = engine.bid_order.order_id
    bid_cid = engine.bid_order.client_order_id

    # 模拟 User Data Stream 推送部分成交（0.030 ZEC @ 773.0）
    ev1 = engine.on_user_event(
        {
            "e": "ORDER_TRADE_UPDATE",
            "o": {
                "s": "ZECUSDT",
                "i": bid_oid,
                "c": bid_cid,
                "S": "BUY",
                "o": "LIMIT",
                "x": "TRADE",
                "X": "PARTIALLY_FILLED",
                "t": "t101",
                "L": "773.00",
                "l": "0.030",
                "n": "0.0046",
                "N": "USDT",
                "rp": "0",
                "m": True,
                "T": t0 + 5000,
            },
        },
        t0 + 5000,
        tracker,
    )
    assert ev1 is not None
    assert ev1["action"] == "OPEN_LONG"
    assert engine.diag["partial_fills"] == 1
    assert engine.diag["maker_fills"] == 1
    # 持仓建立后应自动挂出交易所端 5% 硬止损 Algo 单
    assert len(ex.placed_stops) == 1
    assert engine.stop_order is not None
    assert engine.stop_order.trigger_price == pytest.approx(773.0 * 0.95, abs=0.05)

    # 模拟交易所端 STOP_MARKET 硬止损触发成交
    stop_cid = engine.stop_order.client_algo_id
    ev_sl = engine.on_user_event(
        {
            "e": "ORDER_TRADE_UPDATE",
            "o": {
                "s": "ZECUSDT",
                "i": "55555",
                "c": stop_cid,
                "S": "SELL",
                "o": "STOP_MARKET",
                "x": "TRADE",
                "X": "FILLED",
                "t": "t102",
                "L": "734.00",
                "l": "0.030",
                "n": "0.0110",
                "N": "USDT",
                "rp": "-1.17",
                "m": False,
                "T": t0 + 10_000,
            },
        },
        t0 + 10_000,
        tracker,
    )
    assert ev_sl is not None
    assert ev_sl["action"] == "STOP_LONG"
    assert engine._stops_today == 1
    assert engine.diag["stop_triggers"] == 1
    assert engine.bid_order is None and engine.ask_order is None

    # 模拟进程重启：新建引擎实例从 SQLite 恢复冷却期与当日止损计数
    engine2 = Play1LiveEngine(cfg, ex)  # type: ignore[arg-type]
    engine2.startup(t0 + 60_000)
    assert engine2._stops_today == 1
    assert engine2._cooldown_until_ms > t0 + 60_000
    assert engine2.diag["maker_fills"] == 1
    assert engine2.diag["partial_fills"] == 1
    # 冷却期内不挂单
    engine2.on_tick(t0 + 60_000, tracker)
    assert engine2.bid_order is None and engine2.ask_order is None


def test_live_engine_reconcile_backfills_missed_user_trades_idempotently(tmp_path: Path) -> None:
    ex = FakeFuturesExchange()
    t0 = 1_798_449_000_000
    ex.get_user_trades = lambda symbol, start_time_ms=None, from_id=None, limit=50: [  # type: ignore[attr-defined]
        {
            "id": 2068723228,
            "time": t0 + 10_000,
            "side": "SELL",
            "price": "784.23",
            "qty": "0.063",
            "quoteQty": "49.40649",
            "commission": "0.00988129",
            "commissionAsset": "USDT",
            "realizedPnl": "0",
            "maker": True,
            "orderId": 819377013130,
        },
        {
            "id": 2068781019,
            "time": t0 + 20_000,
            "side": "BUY",
            "price": "780.38",
            "qty": "0.063",
            "quoteQty": "49.16394",
            "commission": "0.00983278",
            "commissionAsset": "USDT",
            "realizedPnl": "0.24255",
            "maker": True,
            "orderId": 819378547874,
        },
    ]

    cfg = LivePlay1Config(mode="LIVE", db_path=tmp_path / "live.sqlite3")
    engine = Play1LiveEngine(cfg, ex)  # type: ignore[arg-type]
    tracker = _seeded_tracker(780.0)
    engine.startup(t0)

    # 第一次对账应自动补齐 2 笔真实 Maker 成交
    engine.reconcile(t0 + 30_000, tracker)
    assert engine.diag["total_fills"] == 2
    assert engine.diag["maker_fills"] == 2
    assert engine.realized_pnl_total == pytest.approx(0.24255, abs=1e-6)
    assert engine.total_fees == pytest.approx(0.00988129 + 0.00983278, abs=1e-6)
    assert engine._last_trade_id == 2068781019

    # 重复对账不应重复记账
    engine.reconcile(t0 + 60_000, tracker)
    assert engine.diag["total_fills"] == 2
    assert engine.realized_pnl_total == pytest.approx(0.24255, abs=1e-6)


def test_live_engine_reprice_deadband_keeps_queue(tmp_path: Path) -> None:
    ex = FakeFuturesExchange()
    cfg = LivePlay1Config(
        mode="LIVE",
        quote_reprice_min_pct=0.0005,  # 0.05%
        db_path=tmp_path / "live.sqlite3",
    )
    engine = Play1LiveEngine(cfg, ex)  # type: ignore[arg-type]
    tracker = _seeded_tracker(800.0)
    t0 = 1_798_500_000_000

    engine.startup(t0)
    engine.on_tick(t0, tracker)
    assert engine.bid_order is not None and engine.ask_order is not None
    bid_id_1 = engine.bid_order.order_id
    ask_id_1 = engine.ask_order.order_id
    placed_after_first = engine.diag["orders_placed"]

    # 61 秒后价格微移 +0.20 U (+0.025% < 0.05% 死区) -> 应原地保留双边挂单，零撤单
    tracker.on_book_ticker(t0 + 61_000, 800.1, 800.3)
    engine.on_tick(t0 + 61_000, tracker)
    assert engine.bid_order.order_id == bid_id_1
    assert engine.ask_order.order_id == ask_id_1
    assert engine.diag["orders_placed"] == placed_after_first
    assert engine.diag["orders_canceled"] == 0
    assert engine.diag["orders_kept"] == 2

    # 再过 61 秒价格移动 +1.00 U (+0.125% > 0.05%) -> 触发正常重挂
    tracker.on_book_ticker(t0 + 122_000, 800.9, 801.1)
    engine.on_tick(t0 + 122_000, tracker)
    assert engine.bid_order.order_id != bid_id_1
    assert engine.ask_order.order_id != ask_id_1
    assert engine.diag["orders_canceled"] == 2


def test_live_engine_cvd_hysteresis_prevents_chatter(tmp_path: Path) -> None:
    ex = FakeFuturesExchange()
    cfg = LivePlay1Config(
        mode="LIVE",
        cvd_block_threshold=0.35,
        cvd_release_threshold=0.25,
        db_path=tmp_path / "live.sqlite3",
    )
    engine = Play1LiveEngine(cfg, ex)  # type: ignore[arg-type]
    tracker = _seeded_tracker(800.0)
    t0 = 1_798_500_000_000

    engine.startup(t0)
    # Flow = +0.50 (> 0.35) -> 触发停空 (block_state = 1)
    tracker.on_agg_trade(t0 + 1000, 800.0, 75.0, is_buyer_maker=False)
    tracker.on_agg_trade(t0 + 1100, 800.0, 25.0, is_buyer_maker=True)
    engine.on_tick(t0 + 1100, tracker)
    assert engine._last_block_state == 1
    assert engine.ask_order is None and engine.bid_order is not None

    # Flow 回落到 +0.30（仍在 0.25~0.35 迟滞带内）-> 保持停空不抖动、不重挂
    tracker.on_agg_trade(t0 + 2000, 800.0, 15.0, is_buyer_maker=True)  # (75 - 40)/115 = +0.304
    engine.on_tick(t0 + 2000, tracker)
    assert engine._last_block_state == 1
    assert engine.ask_order is None

    # Flow 继续回落到 +0.17 (< 0.25) -> 解除屏蔽，恢复双边挂单
    tracker.on_agg_trade(t0 + 3000, 800.0, 20.0, is_buyer_maker=True)  # (75 - 60)/135 = +0.111
    engine.on_tick(t0 + 3000, tracker)
    assert engine._last_block_state == 0
    assert engine.ask_order is not None


def test_live_engine_error_2022_triggers_immediate_reconcile(tmp_path: Path) -> None:
    ex = FakeFuturesExchange()
    # 交易所已空仓，但本地误以为持有多单
    ex.pos_qty = 0.0
    ex.avg_entry = 0.0
    raised_once = {"done": False}
    orig_place = ex.place_post_only_limit

    def flaky_place(**kwargs: Any) -> dict[str, Any]:
        if kwargs["reduce_only"] and not raised_once["done"]:
            raised_once["done"] = True
            raise ExchangeApiError("ReduceOnly Order is rejected.", code=-2022)
        return orig_place(**kwargs)

    ex.place_post_only_limit = flaky_place  # type: ignore[method-assign]

    cfg = LivePlay1Config(mode="LIVE", db_path=tmp_path / "live.sqlite3")
    engine = Play1LiveEngine(cfg, ex)  # type: ignore[arg-type]
    tracker = _seeded_tracker(800.0)
    t0 = 1_798_500_000_000
    engine.startup(t0)

    # 人为制造本地陈旧持仓
    engine.pos_qty = 0.062
    engine.avg_entry = 800.0
    engine.on_tick(t0 + 2000, tracker)

    # 捕获 -2022 后应立即自动触发 reconcile()，把陈旧 pos_qty 修正为 0.0
    assert raised_once["done"] is True
    assert engine.pos_qty == 0.0
    assert engine._last_reconcile_ms == t0 + 2000


def test_live_engine_hedge_unlock_closes_smaller_side(tmp_path: Path) -> None:
    ex = FakeFuturesExchange()
    state = {"unlocked": False}

    def dual_pos(symbol: str) -> dict[str, Any]:
        if not state["unlocked"]:
            return {
                "qty": -0.060,
                "long_qty": 0.061,
                "short_qty": 0.121,
                "avg_entry": 818.02,
                "unrealized_pnl": 0.20,
                "isolated_margin": 14.8,
                "liq_price": 890.0,
                "active_sides": 2,
            }
        return {
            "qty": -0.121,
            "long_qty": 0.0,
            "short_qty": 0.121,
            "avg_entry": 818.02,
            "unrealized_pnl": -0.14,
            "isolated_margin": 9.88,
            "liq_price": 890.0,
            "active_sides": 1,
        }

    orig_close = ex.place_market_close

    def close_and_mark(**kwargs: Any) -> dict[str, Any]:
        state["unlocked"] = True
        return orig_close(**kwargs)

    ex.get_position = dual_pos  # type: ignore[method-assign]
    ex.place_market_close = close_and_mark  # type: ignore[method-assign]

    cfg = LivePlay1Config(mode="LIVE", db_path=tmp_path / "live.sqlite3")
    engine = Play1LiveEngine(cfg, ex)  # type: ignore[arg-type]
    engine.startup(1_798_500_000_000)

    assert len(ex.market_closes) == 1
    assert ex.market_closes[0]["side"] == "SELL"
    assert ex.market_closes[0]["position_side"] == "LONG"
    assert ex.market_closes[0]["quantity"] == pytest.approx(0.061)
    assert engine.pos_qty == pytest.approx(-0.121)


def test_live_engine_smooth_heavy_protection_and_slow_trend_block(tmp_path: Path) -> None:
    """实盘引擎同步验证：第 6 份重仓平滑保护防贴盘口割肉 + 60m 单边慢涨拦截逆势空单。"""
    ex = FakeFuturesExchange()
    cfg = LivePlay1Config(
        mode="LIVE",
        order_notional=50.0,
        max_units=10,
        protect_max_units=5,
        profit_floor=0.0012,
        heavy_min_edge_ratio=0.5,
        trend_window_bars=60,
        trend_block_pct=0.015,
        db_path=tmp_path / "live_opt.sqlite3",
    )
    engine = Play1LiveEngine(cfg, ex)  # type: ignore[arg-type]
    t0 = 1_798_500_000_000
    engine.startup(t0)

    # 1. 验证重仓 -6 份平滑保护：均价 803.4，现价 828.7，平空买单远低于 best_bid(828.72)
    tracker = _seeded_tracker(828.73)
    engine.pos_qty = -(300.0 / 803.4)  # 6 units * 50U
    engine.avg_entry = 803.4
    bid_target, _ = engine._compute_quote_targets(tracker, block_state=0)
    assert bid_target is not None
    assert float(bid_target[0]) < 812.0
    assert float(bid_target[0]) < tracker.best_bid - 10.0

    # 2. 验证 60m 单边慢涨 (+2.4%) 即使短期 FlowRatio < 0.35 也屏蔽逆势空单
    trend_tracker = MicrostructureTracker(max_trade_window_sec=120.0, bar_history=60)
    klines = [
        [t0 + i * 60_000, 800.0 + i * 0.65, (800.65 + i * 0.65) * 1.001, (800.0 + i * 0.65) * 0.999, 800.65 + i * 0.65, 100.0, t0 + i * 60_000 + 59999, 80_000.0, 50, 0, 40_000.0, 0]
        for i in range(30)
    ]
    trend_tracker.seed_from_rest_klines(klines)
    t1 = t0 + 30 * 60_000
    trend_tracker.on_agg_trade(t1 + 1000, 819.5, 55.0, is_buyer_maker=False)
    trend_tracker.on_agg_trade(t1 + 1500, 819.5, 45.0, is_buyer_maker=True)
    trend_tracker.on_book_ticker(t1 + 1500, 819.4, 819.6)

    engine.pos_qty = 0.0
    engine.avg_entry = 0.0
    engine._last_refresh_ms = 0
    engine.on_tick(t1 + 1500, trend_tracker)
    assert engine.ask_order is None
    assert engine.bid_order is not None

