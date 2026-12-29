"""玩法 1 (play1_cvd_mm) 实盘执行引擎（ISOLATED 10x / GTX Post-Only / Algo 硬止损 / 状态持久化与诊断）。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import logging
import time
from typing import Any
import uuid

import requests

from .config import LivePlay1Config
from .exchange import (
    BinanceFuturesLiveClient,
    ExchangeApiError,
    SymbolFilter,
    round_price_down,
    round_price_up,
    round_qty_down,
)
from .microstructure import MicrostructureTracker
from .storage import init_db, load_summary, record_equity_snapshot, record_trade, set_state

LOGGER = logging.getLogger("zec_micro_live")
CLIENT_PREFIX = "zm1_"


@dataclass
class LiveOrderRef:
    order_id: str
    client_order_id: str
    side: str          # "BUY" | "SELL"
    price: float
    qty: float
    reduce_only: bool
    position_side: str
    placed_ts_ms: int


@dataclass
class LiveStopRef:
    algo_id: str
    client_algo_id: str
    close_side: str    # "SELL" | "BUY"
    position_side: str # "LONG" | "SHORT"
    trigger_price: float
    qty: float


class Play1LiveEngine:
    """play1_cvd_mm 实盘核心状态机（与 WS 传输解耦，支持纯本地单测）。"""

    STRATEGY_NAME = "play1_cvd_mm_live"

    def __init__(
        self,
        cfg: LivePlay1Config,
        exchange: BinanceFuturesLiveClient,
    ) -> None:
        self.cfg = cfg
        self.exchange = exchange
        self.symbol_filter = SymbolFilter(
            step_size=Decimal("0.001"),
            tick_size=Decimal("0.01"),
            min_notional=5.0,
            min_qty=Decimal("0.001"),
        )

        # 交易所权威持仓状态
        self.pos_qty: float = 0.0          # >0 多, <0 空
        self.avg_entry: float = 0.0
        self.isolated_margin: float = 0.0
        self.liq_price: float = 0.0
        self.avail_usdt: float = 0.0

        # 活跃挂单与交易所端止损单
        self.bid_order: LiveOrderRef | None = None
        self.ask_order: LiveOrderRef | None = None
        self.stop_order: LiveStopRef | None = None

        # 刷新与避雷针状态
        self._last_refresh_ms: int = 0
        self._last_block_state: int = 0

        # 风控：冷却与 UTC 单日熔断（持久化到 SQLite）
        self._current_day_id: int = -1
        self._day_realized_pnl: float = 0.0
        self._day_fees: float = 0.0
        self._stops_today: int = 0
        self._cooldown_until_ms: int = 0
        self._daily_halted: bool = False
        self._daily_halt_reason: str = ""

        # 实盘累计收益与微观结构诊断统计（持久化到 SQLite）
        self.realized_pnl_total: float = 0.0
        self.total_fees: float = 0.0
        self.peak_net_pnl: float = 0.0
        self.max_dd_usd: float = 0.0
        self.diag: dict[str, Any] = {
            "orders_placed": 0,
            "orders_canceled": 0,
            "orders_kept": 0,
            "gtx_rejects": 0,
            "maker_fills": 0,
            "taker_fills": 0,
            "partial_fills": 0,
            "total_fills": 0,
            "slippage_bps_sum": 0.0,
            "stop_triggers": 0,
            "api_errors": 0,
        }

        self._seen_trade_ids: set[str] = set()
        self._last_trade_id: int = 0
        self._engine_start_ms: int = 0
        self._last_balance_sync_ms: int = 0
        self._last_reconcile_ms: int = 0

    # --- 辅助工具 ---

    def _new_cid(self, tag: str) -> str:
        return f"{CLIENT_PREFIX}{tag}_{uuid.uuid4().hex[:12]}"

    def inv_units(self, ref_price: float) -> int:
        if abs(self.pos_qty) < float(self.symbol_filter.step_size) * 0.5:
            return 0
        px = ref_price if ref_price > 0 else self.avg_entry
        if px <= 0:
            return 0
        raw = abs(self.pos_qty) * px / self.cfg.order_notional
        units = max(1, int(round(raw)))
        return units if self.pos_qty > 0 else -units

    def unrealized_pnl(self, mark_price: float) -> float:
        if abs(self.pos_qty) < 1e-12 or self.avg_entry <= 0 or mark_price <= 0:
            return 0.0
        if self.pos_qty > 0:
            return self.pos_qty * (mark_price - self.avg_entry)
        return (-self.pos_qty) * (self.avg_entry - mark_price)

    def net_pnl(self, mark_price: float) -> float:
        return self.realized_pnl_total - self.total_fees + self.unrealized_pnl(mark_price)

    def day_net_pnl(self, mark_price: float) -> float:
        return self._day_realized_pnl - self._day_fees + self.unrealized_pnl(mark_price)

    def _notify_wecom(self, text: str) -> None:
        if not self.cfg.wecom_webhook_url:
            return
        try:
            requests.post(
                self.cfg.wecom_webhook_url,
                json={"msgtype": "text", "text": {"content": text}},
                timeout=6,
            )
        except Exception as exc:
            LOGGER.warning("企微推送失败: %s", exc)

    # --- 持久化与恢复 ---

    def _persist_guard(self) -> None:
        set_state(
            "play1_live_guard",
            {
                "current_day_id": self._current_day_id,
                "day_realized_pnl": self._day_realized_pnl,
                "day_fees": self._day_fees,
                "stops_today": self._stops_today,
                "cooldown_until_ms": self._cooldown_until_ms,
                "daily_halted": self._daily_halted,
                "daily_halt_reason": self._daily_halt_reason,
                "realized_pnl_total": self.realized_pnl_total,
                "total_fees": self.total_fees,
                "peak_net_pnl": self.peak_net_pnl,
                "max_dd_usd": self.max_dd_usd,
                "last_trade_id": self._last_trade_id,
                "engine_start_ms": self._engine_start_ms,
                "diag": self.diag,
            },
            self.cfg.db_path,
        )

    def _load_guard(self) -> None:
        summary = load_summary(self.cfg.db_path, recent_limit=1)
        saved = summary.get("runtime", {}).get("play1_live_guard", {}).get("value")
        if not isinstance(saved, dict):
            return
        self._current_day_id = int(saved.get("current_day_id", -1))
        self._day_realized_pnl = float(saved.get("day_realized_pnl", 0.0))
        self._day_fees = float(saved.get("day_fees", 0.0))
        self._stops_today = int(saved.get("stops_today", 0))
        self._cooldown_until_ms = int(saved.get("cooldown_until_ms", 0))
        self._daily_halted = bool(saved.get("daily_halted", False))
        self._daily_halt_reason = str(saved.get("daily_halt_reason", ""))
        self.realized_pnl_total = float(saved.get("realized_pnl_total", 0.0))
        self.total_fees = float(saved.get("total_fees", 0.0))
        self.peak_net_pnl = float(saved.get("peak_net_pnl", 0.0))
        self.max_dd_usd = float(saved.get("max_dd_usd", 0.0))
        self._last_trade_id = int(saved.get("last_trade_id", 0))
        self._engine_start_ms = int(saved.get("engine_start_ms", 0))
        saved_diag = saved.get("diag")
        if isinstance(saved_diag, dict):
            for k in self.diag:
                if k in saved_diag:
                    self.diag[k] = saved_diag[k]

    def _sync_utc_day(self, ts_ms: int) -> None:
        day_id = ts_ms // 86_400_000
        if day_id != self._current_day_id:
            self._current_day_id = day_id
            self._day_realized_pnl = 0.0
            self._day_fees = 0.0
            self._stops_today = 0
            self._daily_halted = False
            self._daily_halt_reason = ""
            self._persist_guard()

    def _update_dd(self, mark_price: float) -> None:
        if mark_price <= 0:
            return
        npnl = self.net_pnl(mark_price)
        if npnl > self.peak_net_pnl:
            self.peak_net_pnl = npnl
        dd = self.peak_net_pnl - npnl
        if dd > self.max_dd_usd:
            self.max_dd_usd = dd

    # --- 启动初始化与对账 ---

    def startup(self, ts_ms: int) -> None:
        init_db(self.cfg.db_path)
        self._load_guard()
        if self._engine_start_ms <= 0:
            # 兼容旧库升级：若已有快照记录，沿用最早快照时间作为起点，确保不漏历史成交
            import sqlite3
            with sqlite3.connect(self.cfg.db_path) as conn:
                row = conn.execute("SELECT MIN(ts_ms) FROM equity_snapshots").fetchone()
            self._engine_start_ms = int(row[0]) if (row and row[0]) else ts_ms
        self._sync_utc_day(ts_ms)
        self.symbol_filter = self.exchange.get_symbol_filter(self.cfg.symbol)

        if self.cfg.is_live:
            self.exchange.ensure_symbol_settings(
                self.cfg.symbol,
                self.cfg.margin_type,
                self.cfg.leverage,
            )
            # 清理可能遗留的本策略限价挂单（不动其他策略的单）
            for o in self.exchange.get_open_orders(self.cfg.symbol):
                cid = str(o.get("clientOrderId", ""))
                if cid.startswith(CLIENT_PREFIX):
                    self.exchange.cancel_order(symbol=self.cfg.symbol, order_id=str(o.get("orderId")))
                    self.diag["orders_canceled"] += 1
            # 读取现有本策略 Algo 止损单
            for ao in self.exchange.get_open_algo_orders(self.cfg.symbol):
                cid = str(ao.get("clientAlgoId", ""))
                if cid.startswith(CLIENT_PREFIX):
                    self.stop_order = LiveStopRef(
                        algo_id=str(ao.get("algoId")),
                        client_algo_id=cid,
                        close_side=str(ao.get("side", "")),
                        position_side=str(ao.get("positionSide", "BOTH")),
                        trigger_price=float(ao.get("triggerPrice", 0.0)),
                        qty=float(ao.get("quantity", 0.0)),
                    )
            self._sync_position_from_exchange()
            self.avail_usdt = self.exchange.get_available_balance("USDT")
            self._sync_stop_order()

        self._persist_guard()
        LOGGER.info(
            "ZEC 微观结构实盘引擎启动 | mode=%s | %s %s %dx | notional=%.0fU x %d | pos=%.4f @ %.2f | avail=%.2fU",
            self.cfg.mode,
            self.cfg.symbol,
            self.cfg.margin_type,
            self.cfg.leverage,
            self.cfg.order_notional,
            self.cfg.max_units,
            self.pos_qty,
            self.avg_entry,
            self.avail_usdt,
        )

    def _sync_position_from_exchange(self) -> None:
        pos = self.exchange.get_position(self.cfg.symbol)
        long_q = float(pos.get("long_qty", 0.0))
        short_q = float(pos.get("short_qty", 0.0))
        min_step = float(self.symbol_filter.step_size) * 0.5
        # 双向持仓防对锁保护：若 LONG 和 SHORT 同时非零，自动市价平掉较小一侧解锁
        if self.cfg.is_live and long_q >= min_step and short_q >= min_step:
            if long_q <= short_q:
                unlock_side, unlock_pos, unlock_qty = "SELL", "LONG", long_q
            else:
                unlock_side, unlock_pos, unlock_qty = "BUY", "SHORT", short_q
            qty_dec = round_qty_down(unlock_qty, self.symbol_filter.step_size)
            if qty_dec >= self.symbol_filter.min_qty:
                LOGGER.warning(
                    "[HEDGE UNLOCK] 检测到双向对锁 (LONG=%.4f, SHORT=%.4f)，自动市价平掉较小一侧 %s %s qty=%.4f",
                    long_q,
                    short_q,
                    unlock_side,
                    unlock_pos,
                    float(qty_dec),
                )
                try:
                    self.exchange.place_market_close(
                        symbol=self.cfg.symbol,
                        side=unlock_side,
                        position_side=unlock_pos,
                        quantity=qty_dec,
                        client_order_id=self._new_cid("ulk"),
                    )
                    pos = self.exchange.get_position(self.cfg.symbol)
                except ExchangeApiError as exc:
                    self.diag["api_errors"] += 1
                    LOGGER.error("[HEDGE UNLOCK] 自动解锁失败: %s", exc)
        self.pos_qty = float(pos["qty"])
        self.avg_entry = float(pos["avg_entry"])
        self.isolated_margin = float(pos["isolated_margin"])
        self.liq_price = float(pos["liq_price"])

    def _cancel_strategy_quotes(self) -> None:
        for attr in ("bid_order", "ask_order"):
            ref: LiveOrderRef | None = getattr(self, attr)
            if ref is not None:
                if self.cfg.is_live:
                    try:
                        if self.exchange.cancel_order(symbol=self.cfg.symbol, order_id=ref.order_id):
                            self.diag["orders_canceled"] += 1
                    except ExchangeApiError as exc:
                        self.diag["api_errors"] += 1
                        LOGGER.warning("撤单失败 (%s): %s", ref.order_id, exc)
                setattr(self, attr, None)

    def _sync_stop_order(self) -> None:
        """确保有持仓时交易所端始终存在对应的 5% MARK_PRICE Algo STOP_MARKET 兜底单。"""
        if not self.cfg.is_live:
            return
        step = self.symbol_filter.step_size
        tick = self.symbol_filter.tick_size

        if abs(self.pos_qty) < float(step) * 0.5 or self.avg_entry <= 0:
            if self.stop_order is not None:
                try:
                    self.exchange.cancel_algo_order(algo_id=self.stop_order.algo_id)
                except ExchangeApiError as exc:
                    self.diag["api_errors"] += 1
                    LOGGER.warning("撤销空仓止损单失败: %s", exc)
                self.stop_order = None
            return

        is_long = self.pos_qty > 0
        close_side = "SELL" if is_long else "BUY"
        pos_side = "LONG" if is_long else "SHORT"
        qty_dec = round_qty_down(abs(self.pos_qty), step)
        if qty_dec < self.symbol_filter.min_qty:
            return
        raw_stop = (
            self.avg_entry * (1.0 - self.cfg.stop_loss_pct)
            if is_long
            else self.avg_entry * (1.0 + self.cfg.stop_loss_pct)
        )
        stop_dec = round_price_down(raw_stop, tick) if is_long else round_price_up(raw_stop, tick)
        stop_f = float(stop_dec)
        qty_f = float(qty_dec)

        # 检查现有止损单是否仍然足够准确，避免频繁撤挂
        if self.stop_order is not None:
            same_dir = self.stop_order.close_side == close_side
            same_qty = abs(self.stop_order.qty - qty_f) < float(step) * 0.5
            px_diff = abs(self.stop_order.trigger_price - stop_f) / max(stop_f, 1e-9)
            if same_dir and same_qty and px_diff < self.cfg.stop_modify_min_pct:
                return
            try:
                self.exchange.cancel_algo_order(algo_id=self.stop_order.algo_id)
            except ExchangeApiError as exc:
                self.diag["api_errors"] += 1
                LOGGER.warning("改挂前撤销旧止损单失败: %s", exc)
            self.stop_order = None

        cid = self._new_cid("sl")
        try:
            res = self.exchange.place_stop_market_algo(
                symbol=self.cfg.symbol,
                close_side=close_side,
                position_side=pos_side,
                quantity=qty_dec,
                trigger_price=stop_dec,
                client_algo_id=cid,
            )
            self.stop_order = LiveStopRef(
                algo_id=res["algo_id"],
                client_algo_id=cid,
                close_side=close_side,
                position_side=pos_side,
                trigger_price=res["trigger_price"],
                qty=res["quantity"],
            )
            LOGGER.info(
                "[SL SYNC] 挂出交易所端硬止损 %s %s qty=%.4f @ %.2f (algoId=%s)",
                close_side,
                pos_side,
                qty_f,
                stop_f,
                res["algo_id"],
            )
        except ExchangeApiError as exc:
            self.diag["api_errors"] += 1
            LOGGER.error("挂交易所端硬止损单失败: %s", exc)

    # --- 风控熔断 ---

    def _on_hard_stop_triggered(self, ts_ms: int, mark_price: float, source: str) -> None:
        self._stops_today += 1
        self.diag["stop_triggers"] += 1
        if self.cfg.stop_cooldown_sec > 0:
            self._cooldown_until_ms = max(
                self._cooldown_until_ms,
                ts_ms + int(self.cfg.stop_cooldown_sec * 1000),
            )
        day_pnl = self.day_net_pnl(mark_price)
        if self.cfg.daily_max_stops > 0 and self._stops_today >= self.cfg.daily_max_stops:
            self._daily_halted = True
            self._daily_halt_reason = f"daily_max_stops_{self._stops_today}"
        elif self.cfg.daily_loss_limit_usd > 0 and day_pnl <= -self.cfg.daily_loss_limit_usd:
            self._daily_halted = True
            self._daily_halt_reason = f"daily_loss_limit_{self.cfg.daily_loss_limit_usd:.0f}U"
        self._cancel_strategy_quotes()
        self._persist_guard()
        msg = (
            f"[ZEC play1 实盘硬止损] source={source} | stops_today={self._stops_today} | "
            f"day_pnl={day_pnl:+.2f}U | halted={self._daily_halted} ({self._daily_halt_reason})"
        )
        LOGGER.warning(msg)
        self._notify_wecom(msg)

    # --- User Data Stream 实时事件处理 ---

    def on_user_event(
        self,
        msg: dict[str, Any],
        ts_ms: int,
        tracker: MicrostructureTracker,
    ) -> dict[str, Any] | None:
        """处理币安 User Data Stream 推送（ORDER_TRADE_UPDATE / ACCOUNT_UPDATE）。"""
        self._sync_utc_day(ts_ms)
        etype = msg.get("e", "")

        if etype == "ACCOUNT_UPDATE":
            positions = msg.get("a", {}).get("P", [])
            updated = False
            for p in positions:
                if p.get("s") == self.cfg.symbol:
                    amt = float(p.get("pa", 0.0))
                    ep = float(p.get("ep", 0.0))
                    self.pos_qty = amt
                    self.avg_entry = ep if abs(amt) > 1e-12 else 0.0
                    self.isolated_margin = float(p.get("iw", self.isolated_margin))
                    updated = True
            if updated:
                self._sync_stop_order()
                self._persist_guard()
            return None

        if etype != "ORDER_TRADE_UPDATE":
            return None

        o = msg.get("o", {})
        if o.get("s") != self.cfg.symbol:
            return None

        order_id = str(o.get("i", ""))
        cid = str(o.get("c", ""))
        side = str(o.get("S", ""))
        exec_type = str(o.get("x", ""))
        status = str(o.get("X", ""))
        order_type = str(o.get("o", ""))

        # 清理已终结的活跃挂单引用
        if status in ("FILLED", "CANCELED", "EXPIRED", "REJECTED"):
            if self.bid_order and (self.bid_order.order_id == order_id or self.bid_order.client_order_id == cid):
                self.bid_order = None
            if self.ask_order and (self.ask_order.order_id == order_id or self.ask_order.client_order_id == cid):
                self.ask_order = None
            if status == "EXPIRED" and str(o.get("f", "")) == "GTX":
                self.diag["gtx_rejects"] += 1

        if exec_type != "TRADE":
            return None

        trade_id = str(o.get("t", ""))
        if trade_id and trade_id in self._seen_trade_ids:
            return None
        if trade_id:
            self._seen_trade_ids.add(trade_id)
            try:
                tid_int = int(trade_id)
                if tid_int > self._last_trade_id:
                    self._last_trade_id = tid_int
            except ValueError:
                pass
            if len(self._seen_trade_ids) > 2000:
                self._seen_trade_ids = set(list(self._seen_trade_ids)[-1000:])

        fill_px = float(o.get("L", 0.0))
        fill_qty = float(o.get("l", 0.0))
        fee_asset = str(o.get("N", "USDT"))
        fee = float(o.get("n", 0.0)) if fee_asset == "USDT" else 0.0
        rpnl = float(o.get("rp", 0.0))
        is_maker = bool(o.get("m", False))
        notional = fill_px * fill_qty
        event_ts = int(o.get("T") or ts_ms)

        self.diag["total_fills"] += 1
        if is_maker:
            self.diag["maker_fills"] += 1
        else:
            self.diag["taker_fills"] += 1
        if status == "PARTIALLY_FILLED":
            self.diag["partial_fills"] += 1
        if tracker.mid > 0 and fill_px > 0:
            # 相对当刻 mid 的正/负偏离（bps）
            signed_bps = (
                (tracker.mid - fill_px) / tracker.mid * 10000.0
                if side == "BUY"
                else (fill_px - tracker.mid) / tracker.mid * 10000.0
            )
            self.diag["slippage_bps_sum"] += signed_bps

        self.realized_pnl_total += rpnl
        self.total_fees += fee
        self._day_realized_pnl += rpnl
        self._day_fees += fee

        # 若 ACCOUNT_UPDATE 尚未到达，先按成交增量更新本地估算仓位（后续 ACCOUNT_UPDATE 会覆盖为权威值）
        prev_qty = self.pos_qty
        delta = fill_qty if side == "BUY" else -fill_qty
        self.pos_qty = prev_qty + delta
        if abs(self.pos_qty) < float(self.symbol_filter.step_size) * 0.5:
            self.pos_qty = 0.0
            self.avg_entry = 0.0
        elif (prev_qty == 0.0) or (prev_qty > 0 and delta > 0) or (prev_qty < 0 and delta < 0):
            old_abs = abs(prev_qty)
            new_abs = abs(self.pos_qty)
            self.avg_entry = (old_abs * self.avg_entry + fill_qty * fill_px) / new_abs if new_abs > 0 else fill_px

        is_stop_fill = (
            order_type in ("STOP_MARKET", "STOP")
            or cid.startswith(f"{CLIENT_PREFIX}sl_")
            or cid.startswith(f"{CLIENT_PREFIX}emg_")
        )
        if is_stop_fill:
            action = "STOP_LONG" if side == "SELL" else "STOP_SHORT"
        elif side == "BUY":
            if prev_qty >= 0:
                action = "OPEN_LONG" if prev_qty == 0 else "ADD_LONG"
            else:
                action = "CLOSE_SHORT" if self.pos_qty == 0 else "REDUCE_SHORT"
        else:
            if prev_qty <= 0:
                action = "OPEN_SHORT" if prev_qty == 0 else "ADD_SHORT"
            else:
                action = "CLOSE_LONG" if self.pos_qty == 0 else "REDUCE_LONG"

        ev = {
            "ts_ms": event_ts,
            "strategy": self.STRATEGY_NAME,
            "side": side,
            "action": action,
            "price": fill_px,
            "qty": fill_qty,
            "notional": notional,
            "fee": fee,
            "realized_pnl": rpnl,
            "inv_units": self.inv_units(fill_px),
            "flow_ratio": tracker.flow_ratio(self.cfg.cvd_window_sec, event_ts),
            "reason": f"{'maker' if is_maker else 'taker'}|{status}|{cid}",
        }
        record_trade(ev, self.cfg.db_path)
        self._update_dd(tracker.mid or fill_px)

        if is_stop_fill:
            self.stop_order = None
            self._on_hard_stop_triggered(event_ts, tracker.mid or fill_px, source="exchange_stop")
        else:
            self._sync_stop_order()
            # 成交后强制允许下次 tick 立即刷新报价
            self._last_refresh_ms = 0
            self._persist_guard()

        return ev

    # --- 盘口 Tick 驱动报价 ---

    def on_tick(self, ts_ms: int, tracker: MicrostructureTracker) -> None:
        if tracker.best_bid <= 0 or tracker.best_ask <= 0:
            return
        self._sync_utc_day(ts_ms)
        self._update_dd(tracker.mid)

        # 1. 本地硬止损双保险（仅当交易所端止损单因异常未触发且价格已穿破 5.2% 时紧急市价平仓）
        if abs(self.pos_qty) >= float(self.symbol_filter.step_size) * 0.5 and self.avg_entry > 0:
            emergency_pct = self.cfg.stop_loss_pct + 0.002
            is_long = self.pos_qty > 0
            breached = (
                (is_long and tracker.best_bid <= self.avg_entry * (1.0 - emergency_pct))
                or (not is_long and tracker.best_ask >= self.avg_entry * (1.0 + emergency_pct))
            )
            if breached:
                self._emergency_flatten(ts_ms, tracker)
                return

        # 2. 空仓时检查单日亏损熔断与冷却期
        inv = self.inv_units(tracker.mid)
        if inv == 0:
            if not self._daily_halted and self.cfg.daily_loss_limit_usd > 0:
                if self.day_net_pnl(tracker.mid) <= -self.cfg.daily_loss_limit_usd:
                    self._daily_halted = True
                    self._daily_halt_reason = f"daily_loss_limit_{self.cfg.daily_loss_limit_usd:.0f}U"
                    self._persist_guard()
                    self._notify_wecom(f"[ZEC play1 实盘熔断] {self._daily_halt_reason}")
            if self._daily_halted or ts_ms < self._cooldown_until_ms:
                self._cancel_strategy_quotes()
                return

        # 3. CVD 避雷针状态判断（带迟滞防抖 Hysteresis：触发 |Flow|>0.35，回落至 <0.25 才解除）
        flow = tracker.flow_ratio(self.cfg.cvd_window_sec, ts_ms)
        hi = self.cfg.cvd_block_threshold
        lo = min(self.cfg.cvd_release_threshold, hi)
        if self._last_block_state == 1:
            if flow < -hi:
                block_state = -1
            elif flow < lo:
                block_state = 0
            else:
                block_state = 1
        elif self._last_block_state == -1:
            if flow > hi:
                block_state = 1
            elif flow > -lo:
                block_state = 0
            else:
                block_state = -1
        else:
            if flow > hi:
                block_state = 1
            elif flow < -hi:
                block_state = -1
            else:
                block_state = 0

        # 3.5 60m 慢趋势避雷针兜底：短期 CVD 未拦截时，若 60m 单边涨跌幅超阈值则禁止逆势开/加仓
        if block_state == 0 and self.cfg.trend_block_pct > 0:
            trend_ret = tracker.window_return_pct(self.cfg.trend_window_bars)
            if trend_ret >= self.cfg.trend_block_pct:
                block_state = 1
            elif trend_ret <= -self.cfg.trend_block_pct:
                block_state = -1

        need_refresh = (
            self._last_refresh_ms == 0
            or block_state != self._last_block_state
            or (ts_ms - self._last_refresh_ms) >= int(self.cfg.quote_refresh_sec * 1000)
        )
        if need_refresh:
            self._refresh_quotes(ts_ms, tracker, block_state)
            self._last_block_state = block_state
            self._last_refresh_ms = ts_ms

    def _emergency_flatten(self, ts_ms: int, tracker: MicrostructureTracker) -> None:
        self._cancel_strategy_quotes()
        if not self.cfg.is_live:
            self.pos_qty = 0.0
            self.avg_entry = 0.0
            self._on_hard_stop_triggered(ts_ms, tracker.mid, source="dry_emergency")
            return
        qty_dec = round_qty_down(abs(self.pos_qty), self.symbol_filter.step_size)
        if qty_dec < self.symbol_filter.min_qty:
            return
        is_long = self.pos_qty > 0
        try:
            self.exchange.place_market_close(
                symbol=self.cfg.symbol,
                side="SELL" if is_long else "BUY",
                position_side="LONG" if is_long else "SHORT",
                quantity=qty_dec,
                client_order_id=self._new_cid("emg"),
            )
            self._sync_position_from_exchange()
            self._sync_stop_order()
            self._on_hard_stop_triggered(ts_ms, tracker.mid, source="local_emergency_stop")
        except ExchangeApiError as exc:
            self.diag["api_errors"] += 1
            LOGGER.error("本地紧急市价平仓失败: %s", exc)

    def _compute_quote_targets(
        self,
        tracker: MicrostructureTracker,
        block_state: int,
    ) -> tuple[tuple[Decimal, Decimal, bool, str] | None, tuple[Decimal, Decimal, bool, str] | None]:
        """计算目标双边挂单：(bid_target, ask_target)，每项为 (price, qty, reduce_only, position_side)。"""
        mid = tracker.mid
        tick = self.symbol_filter.tick_size
        step = self.symbol_filter.step_size

        hs = tracker.atr_pct(60) * self.cfg.atr_mult
        hs = max(self.cfg.min_half_spread, min(self.cfg.max_half_spread, hs))

        inv = self.inv_units(mid)
        center = mid * (1.0 - self.cfg.skew_ratio * hs * inv)
        bid_raw = center * (1.0 - hs)
        ask_raw = center * (1.0 + hs)

        # 轻仓成本价保护（ProtU = 5）+ 重仓平滑渐进释放（杜绝 5->6 份断崖跳变贴盘口割肉）
        if self.cfg.protect_max_units > 0 and inv != 0 and self.avg_entry > 0:
            min_edge = max(self.cfg.heavy_min_edge_ratio * hs, self.cfg.min_half_spread * 0.5)
            abs_inv = abs(inv)
            if inv > 0:
                bid_raw = min(bid_raw, self.avg_entry * (1.0 - hs))
                prot_px = self.avg_entry * (1.0 + self.cfg.profit_floor)
                if abs_inv <= self.cfg.protect_max_units:
                    ask_raw = max(ask_raw, prot_px)
                else:
                    safe_floor = mid * (1.0 + min_edge)
                    span = max(1, self.cfg.max_units - self.cfg.protect_max_units)
                    decay = max(0.0, 1.0 - (abs_inv - self.cfg.protect_max_units) / span)
                    smooth_floor = prot_px - (1.0 - decay) * max(0.0, prot_px - safe_floor)
                    ask_raw = max(ask_raw, smooth_floor, safe_floor)
            else:
                ask_raw = max(ask_raw, self.avg_entry * (1.0 + hs))
                prot_px = self.avg_entry * (1.0 - self.cfg.profit_floor)
                if abs_inv <= self.cfg.protect_max_units:
                    bid_raw = min(bid_raw, prot_px)
                else:
                    safe_cap = mid * (1.0 - min_edge)
                    span = max(1, self.cfg.max_units - self.cfg.protect_max_units)
                    decay = max(0.0, 1.0 - (abs_inv - self.cfg.protect_max_units) / span)
                    smooth_cap = prot_px + (1.0 - decay) * max(0.0, safe_cap - prot_px)
                    bid_raw = min(bid_raw, smooth_cap, safe_cap)

        # Post-Only 约束 + 按 tick 方向安全取整
        bid_px = round_price_down(min(bid_raw, tracker.best_bid), tick)
        ask_px = round_price_up(max(ask_raw, tracker.best_ask), tick)

        # 可用保证金安全垫检查（余额不足时只允许减仓）
        can_open = (not self.cfg.is_live) or (self.avail_usdt >= self.cfg.min_avail_usdt)

        allow_buy = (inv < 0) or (can_open and inv < self.cfg.max_units and block_state != -1)
        allow_sell = (inv > 0) or (can_open and inv > -self.cfg.max_units and block_state != 1)

        bid_target = None
        if allow_buy and bid_px > 0:
            is_reduce = inv < 0
            pos_side = "SHORT" if is_reduce else "LONG"
            qty_dec = self._calc_order_qty(float(bid_px), is_reduce=is_reduce, inv=inv)
            if qty_dec >= self.symbol_filter.min_qty and float(qty_dec) * float(bid_px) >= self.symbol_filter.min_notional:
                bid_target = (bid_px, qty_dec, is_reduce, pos_side)

        ask_target = None
        if allow_sell and ask_px > 0:
            is_reduce = inv > 0
            pos_side = "LONG" if is_reduce else "SHORT"
            qty_dec = self._calc_order_qty(float(ask_px), is_reduce=is_reduce, inv=inv)
            if qty_dec >= self.symbol_filter.min_qty and float(qty_dec) * float(ask_px) >= self.symbol_filter.min_notional:
                ask_target = (ask_px, qty_dec, is_reduce, pos_side)

        return bid_target, ask_target

    def _calc_order_qty(self, price: float, *, is_reduce: bool, inv: int) -> Decimal:
        step = self.symbol_filter.step_size
        unit_qty = self.cfg.order_notional / price
        if not is_reduce:
            return round_qty_down(unit_qty, step)
        abs_pos = abs(self.pos_qty)
        if abs(inv) <= 1 or abs_pos <= unit_qty * 1.25:
            return round_qty_down(abs_pos, step)
        return round_qty_down(abs_pos / abs(inv), step)

    def _refresh_quotes(self, ts_ms: int, tracker: MicrostructureTracker, block_state: int) -> None:
        bid_target, ask_target = self._compute_quote_targets(tracker, block_state)
        self._sync_one_side("bid_order", "BUY", bid_target, ts_ms, tracker)
        self._sync_one_side("ask_order", "SELL", ask_target, ts_ms, tracker)

    def _sync_one_side(
        self,
        attr: str,
        side: str,
        target: tuple[Decimal, Decimal, bool, str] | None,
        ts_ms: int,
        tracker: MicrostructureTracker,
    ) -> None:
        cur: LiveOrderRef | None = getattr(self, attr)
        tick_f = float(self.symbol_filter.tick_size)
        step_f = float(self.symbol_filter.step_size)

        if target is None:
            if cur is not None:
                if self.cfg.is_live:
                    try:
                        if self.exchange.cancel_order(symbol=self.cfg.symbol, order_id=cur.order_id):
                            self.diag["orders_canceled"] += 1
                    except ExchangeApiError as exc:
                        self.diag["api_errors"] += 1
                        LOGGER.warning("撤单失败 (%s): %s", cur.order_id, exc)
                setattr(self, attr, None)
            return

        px_dec, qty_dec, reduce_only, pos_side = target
        px_f, qty_f = float(px_dec), float(qty_dec)

        # 智能差量刷新 + 最小改价死区：价格变动 < quote_reprice_min_pct 且数量/属性不变时原地保留队列排位
        if cur is not None:
            px_diff_pct = abs(cur.price - px_f) / max(cur.price, 1e-9)
            min_reprice_pct = max(self.cfg.quote_reprice_min_pct, (tick_f * 0.5) / max(cur.price, 1e-9))
            same_px = px_diff_pct < min_reprice_pct
            same_qty = abs(cur.qty - qty_f) < step_f * 0.5
            if same_px and same_qty and cur.reduce_only == reduce_only and cur.position_side == pos_side:
                self.diag["orders_kept"] += 1
                return
            if self.cfg.is_live:
                try:
                    if self.exchange.cancel_order(symbol=self.cfg.symbol, order_id=cur.order_id):
                        self.diag["orders_canceled"] += 1
                except ExchangeApiError as exc:
                    self.diag["api_errors"] += 1
                    LOGGER.warning("重挂前撤单失败 (%s): %s", cur.order_id, exc)
            setattr(self, attr, None)

        cid = self._new_cid("b" if side == "BUY" else "s")
        if not self.cfg.is_live:
            self.diag["orders_placed"] += 1
            setattr(
                self,
                attr,
                LiveOrderRef(
                    order_id=cid,
                    client_order_id=cid,
                    side=side,
                    price=px_f,
                    qty=qty_f,
                    reduce_only=reduce_only,
                    position_side=pos_side,
                    placed_ts_ms=ts_ms,
                ),
            )
            return

        try:
            res = self.exchange.place_post_only_limit(
                symbol=self.cfg.symbol,
                side=side,
                price=px_dec,
                quantity=qty_dec,
                reduce_only=reduce_only,
                position_side=pos_side,
                client_order_id=cid,
            )
            if res.get("rejected_post_only"):
                self.diag["gtx_rejects"] += 1
                LOGGER.debug("GTX Post-Only 拒单: %s %.4f @ %.2f", side, qty_f, px_f)
                return
            self.diag["orders_placed"] += 1
            setattr(
                self,
                attr,
                LiveOrderRef(
                    order_id=res["order_id"],
                    client_order_id=res["client_order_id"],
                    side=side,
                    price=res["price"],
                    qty=res["orig_qty"],
                    reduce_only=reduce_only,
                    position_side=pos_side,
                    placed_ts_ms=ts_ms,
                ),
            )
        except ExchangeApiError as exc:
            self.diag["api_errors"] += 1
            LOGGER.warning("挂 GTX 限价单失败 (%s %.4f @ %.2f): %s", side, qty_f, px_f, exc)
            # -2022 ReduceOnly 拒单意味着仓位已在交易所侧变化，立即对账自愈，杜绝盲区刷错
            if exc.code == -2022 and (ts_ms - self._last_reconcile_ms) >= 1000:
                LOGGER.info("捕获 -2022 ReduceOnly 拒单，立即触发对账刷新持仓与成交...")
                self.reconcile(ts_ms, tracker)

    def _sync_user_trades_from_exchange(self, ts_ms: int, tracker: MicrostructureTracker) -> int:
        """从币安 REST userTrades 增量补齐成交明细（作为 User Data Stream 的 100% 兜底）。"""
        if not self.cfg.is_live or not hasattr(self.exchange, "get_user_trades"):
            return 0
        try:
            if self._last_trade_id > 0:
                raw_trades = self.exchange.get_user_trades(
                    self.cfg.symbol,
                    from_id=self._last_trade_id + 1,
                    limit=50,
                )
            else:
                # 首次拉取：从引擎启动时间（提前 5 分钟防边界）开始
                start_ms = max(0, (self._engine_start_ms or ts_ms) - 300_000)
                raw_trades = self.exchange.get_user_trades(
                    self.cfg.symbol,
                    start_time_ms=start_ms,
                    limit=50,
                )
        except ExchangeApiError as exc:
            self.diag["api_errors"] += 1
            LOGGER.warning("REST 同步 userTrades 失败: %s", exc)
            return 0

        synced = 0
        raw_trades.sort(key=lambda r: (int(r.get("time", 0)), int(r.get("id", 0))))
        for t in raw_trades:
            tid_int = int(t.get("id", 0))
            tid = str(tid_int)
            if tid in self._seen_trade_ids or (self._last_trade_id > 0 and tid_int <= self._last_trade_id):
                continue
            self._seen_trade_ids.add(tid)
            if tid_int > self._last_trade_id:
                self._last_trade_id = tid_int

            t_ms = int(t.get("time") or ts_ms)
            self._sync_utc_day(t_ms)
            side = str(t.get("side", ""))
            fill_px = float(t.get("price", 0.0))
            fill_qty = float(t.get("qty", 0.0))
            notional = float(t.get("quoteQty") or (fill_px * fill_qty))
            fee_asset = str(t.get("commissionAsset", "USDT"))
            fee = float(t.get("commission", 0.0)) if fee_asset == "USDT" else 0.0
            rpnl = float(t.get("realizedPnl", 0.0))
            is_maker = bool(t.get("maker", False))
            oid = str(t.get("orderId", ""))

            self.diag["total_fills"] += 1
            if is_maker:
                self.diag["maker_fills"] += 1
            else:
                self.diag["taker_fills"] += 1
            self.realized_pnl_total += rpnl
            self.total_fees += fee
            if (t_ms // 86_400_000) == self._current_day_id:
                self._day_realized_pnl += rpnl
                self._day_fees += fee

            if abs(rpnl) > 1e-12:
                action = "CLOSE_SHORT" if side == "BUY" else "CLOSE_LONG"
            else:
                action = "OPEN_LONG" if side == "BUY" else "OPEN_SHORT"

            ev = {
                "ts_ms": t_ms,
                "strategy": self.STRATEGY_NAME,
                "side": side,
                "action": action,
                "price": fill_px,
                "qty": fill_qty,
                "notional": notional,
                "fee": fee,
                "realized_pnl": rpnl,
                "inv_units": self.inv_units(fill_px),
                "flow_ratio": tracker.flow_ratio(self.cfg.cvd_window_sec, t_ms),
                "reason": f"{'maker' if is_maker else 'taker'}|rest_sync|oid={oid}|tid={tid}",
            }
            record_trade(ev, self.cfg.db_path)
            LOGGER.info(
                "[REST FILL SYNC] %s %s @ %.2f | qty=%.4f (%.1fU) | fee=%.4f | rpnl=%+.4f | maker=%s | tid=%s",
                side,
                action,
                fill_px,
                fill_qty,
                notional,
                fee,
                rpnl,
                is_maker,
                tid,
            )
            synced += 1

        if synced > 0:
            self._update_dd(tracker.mid)
            self._last_refresh_ms = 0
        return synced

    # --- 定时对账与快照 ---

    def reconcile(self, ts_ms: int, tracker: MicrostructureTracker) -> None:
        if not self.cfg.is_live:
            return
        self._last_reconcile_ms = ts_ms
        try:
            prev_pos = self.pos_qty
            self._sync_position_from_exchange()
            synced = self._sync_user_trades_from_exchange(ts_ms, tracker)
            # 余额每 60s 或持仓变化时刷新一次，降低 5s 轻量对账的 REST 权重
            if (
                self._last_balance_sync_ms == 0
                or abs(self.pos_qty - prev_pos) > 1e-9
                or synced > 0
                or (ts_ms - self._last_balance_sync_ms) >= 60_000
            ):
                self.avail_usdt = self.exchange.get_available_balance("USDT")
                self._last_balance_sync_ms = ts_ms
            open_orders = self.exchange.get_open_orders(self.cfg.symbol)
            open_ids = {str(o.get("orderId")) for o in open_orders}
            if self.bid_order and self.bid_order.order_id not in open_ids:
                self.bid_order = None
            if self.ask_order and self.ask_order.order_id not in open_ids:
                self.ask_order = None
            self._sync_stop_order()
            if synced > 0 or abs(self.pos_qty - prev_pos) > 1e-9:
                self._last_refresh_ms = 0
                self._persist_guard()
        except ExchangeApiError as exc:
            self.diag["api_errors"] += 1
            LOGGER.warning("定时对账异常: %s", exc)

    def shutdown(self) -> None:
        """优雅退出：撤销活跃限价挂单，但保留交易所端 Algo 硬止损单保护现有持仓。"""
        LOGGER.info("正在优雅退出：撤销策略限价挂单（保留交易所端硬止损单）...")
        self._cancel_strategy_quotes()
        self._persist_guard()

    def status_dict(self, ts_ms: int, tracker: MicrostructureTracker) -> dict[str, Any]:
        mark = tracker.mid
        self._update_dd(mark)
        upnl = self.unrealized_pnl(mark)
        inv = self.inv_units(mark)
        notional = abs(self.pos_qty) * mark if mark > 0 else 0.0
        placed = int(self.diag["orders_placed"])
        rejects = int(self.diag["gtx_rejects"])
        fills = int(self.diag["total_fills"])
        cancels = int(self.diag["orders_canceled"])
        attempts = placed + rejects

        return {
            "ts_ms": ts_ms,
            "strategy": self.STRATEGY_NAME,
            "mode": self.cfg.mode,
            "symbol": self.cfg.symbol,
            "margin_type": self.cfg.margin_type,
            "leverage": self.cfg.leverage,
            "order_notional": self.cfg.order_notional,
            "max_units": self.cfg.max_units,
            "mark_price": mark,
            "cash_balance": self.realized_pnl_total - self.total_fees,
            "unrealized_pnl": upnl,
            "equity": self.net_pnl(mark),
            "max_dd_pct": self.max_dd_usd,
            "inv_units": inv,
            "pos_qty": round(self.pos_qty, 6),
            "avg_entry": round(self.avg_entry, 4),
            "notional": notional,
            "isolated_margin": round(self.isolated_margin, 4),
            "liq_price": round(self.liq_price, 4),
            "avail_usdt": round(self.avail_usdt, 2),
            "flow_ratio_60s": tracker.flow_ratio(self.cfg.cvd_window_sec, ts_ms),
            "atr_pct": tracker.atr_pct(60),
            "trades_count": fills,
            "total_fees": self.total_fees,
            "realized_pnl_total": round(self.realized_pnl_total, 4),
            "day_pnl": round(self.day_net_pnl(mark), 4),
            "stops_today": self._stops_today,
            "cooldown_remaining_sec": max(0, int((self._cooldown_until_ms - ts_ms) / 1000)),
            "daily_halted": self._daily_halted,
            "daily_halt_reason": self._daily_halt_reason,
            "bid_quote": round(self.bid_order.price, 4) if self.bid_order else None,
            "ask_quote": round(self.ask_order.price, 4) if self.ask_order else None,
            "stop_trigger": round(self.stop_order.trigger_price, 4) if self.stop_order else None,
            "cvd_block": self._last_block_state,
            "diagnostics": {
                **self.diag,
                "fill_rate_pct": round(fills / placed * 100.0, 2) if placed > 0 else 0.0,
                "cancel_to_fill_ratio": round(cancels / fills, 2) if fills > 0 else float(cancels),
                "gtx_reject_rate_pct": round(rejects / attempts * 100.0, 2) if attempts > 0 else 0.0,
                "avg_slippage_bps": round(self.diag["slippage_bps_sum"] / fills, 2) if fills > 0 else 0.0,
            },
        }

    def persist_snapshot(self, ts_ms: int, tracker: MicrostructureTracker) -> dict[str, Any]:
        snap = self.status_dict(ts_ms, tracker)
        record_equity_snapshot(snap, self.cfg.db_path)
        set_state("live_status", snap, self.cfg.db_path)
        return snap
