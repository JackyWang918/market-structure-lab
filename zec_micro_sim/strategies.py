"""玩法 1（CVD 避雷针做市）与玩法 2（爆量插针狙击）的实时盘口模拟引擎。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config import CvdMakerConfig, MMR, SpikeSniperConfig
from .microstructure import MicrostructureTracker


@dataclass
class ActiveQuote:
    side: str          # "BUY" | "SELL"
    price: float
    notional: float
    placed_ts_ms: int
    reason: str = ""


class PaperAccount:
    """单向净仓位模拟账户（严格计算手续费、均价、浮盈亏、最大回撤）。"""

    def __init__(self, strategy_name: str, initial_capital: float) -> None:
        self.strategy_name = strategy_name
        self.initial_capital = initial_capital
        self.cash: float = initial_capital
        self.qty: float = 0.0          # >0 多单, <0 空单
        self.avg_entry: float = 0.0
        self.inv_units: int = 0
        self.total_fees: float = 0.0
        self.trades_count: int = 0
        self.peak_equity: float = initial_capital
        self.max_dd_pct: float = 0.0
        self.liquidated: bool = False

    def unrealized_pnl(self, mark_price: float) -> float:
        if self.qty > 0:
            return self.qty * (mark_price - self.avg_entry)
        if self.qty < 0:
            return (-self.qty) * (self.avg_entry - mark_price)
        return 0.0

    def notional(self, mark_price: float) -> float:
        return abs(self.qty) * mark_price

    def equity(self, mark_price: float) -> float:
        if self.liquidated:
            return 0.0
        return self.cash + self.unrealized_pnl(mark_price)

    def update_drawdown(self, mark_price: float) -> None:
        if self.liquidated or mark_price <= 0:
            return
        eq = self.equity(mark_price)
        if eq > self.peak_equity:
            self.peak_equity = eq
        if self.peak_equity > 0:
            dd = (self.peak_equity - eq) / self.peak_equity * 100.0
            if dd > self.max_dd_pct:
                self.max_dd_pct = dd
        if eq <= self.notional(mark_price) * MMR:
            self.liquidated = True
            self.cash = 0.0
            self.qty = 0.0
            self.avg_entry = 0.0
            self.inv_units = 0

    def execute_unit_fill(
        self,
        *,
        ts_ms: int,
        side: str,
        price: float,
        unit_notional: float,
        fee_rate: float,
        flow_ratio: float,
        reason: str,
    ) -> dict[str, Any]:
        """按 1 份单位成交（开仓/加仓按 unit_notional，减仓按均分持仓，归零无残留）。"""
        realized = 0.0
        if side == "BUY":
            if self.inv_units >= 0:
                action = "OPEN_LONG" if self.inv_units == 0 else "ADD_LONG"
                fill_qty = unit_notional / price
                new_qty = self.qty + fill_qty
                self.avg_entry = (
                    (self.qty * self.avg_entry + fill_qty * price) / new_qty
                    if self.qty > 0
                    else price
                )
                self.qty = new_qty
                self.inv_units += 1
            else:
                action = "CLOSE_SHORT" if self.inv_units == -1 else "REDUCE_SHORT"
                fill_qty = (-self.qty) / (-self.inv_units)
                realized = fill_qty * (self.avg_entry - price)
                self.cash += realized
                self.qty += fill_qty
                self.inv_units += 1
                if self.inv_units == 0:
                    self.qty = 0.0
                    self.avg_entry = 0.0
        else:  # SELL
            if self.inv_units <= 0:
                action = "OPEN_SHORT" if self.inv_units == 0 else "ADD_SHORT"
                fill_qty = unit_notional / price
                new_abs = (-self.qty) + fill_qty
                self.avg_entry = (
                    ((-self.qty) * self.avg_entry + fill_qty * price) / new_abs
                    if self.qty < 0
                    else price
                )
                self.qty = -new_abs
                self.inv_units -= 1
            else:
                action = "CLOSE_LONG" if self.inv_units == 1 else "REDUCE_LONG"
                fill_qty = self.qty / self.inv_units
                realized = fill_qty * (price - self.avg_entry)
                self.cash += realized
                self.qty -= fill_qty
                self.inv_units -= 1
                if self.inv_units == 0:
                    self.qty = 0.0
                    self.avg_entry = 0.0

        notional = fill_qty * price
        fee = notional * fee_rate
        self.cash -= fee
        self.total_fees += fee
        self.trades_count += 1
        self.update_drawdown(price)

        return {
            "ts_ms": ts_ms,
            "strategy": self.strategy_name,
            "side": side,
            "action": action,
            "price": price,
            "qty": fill_qty,
            "notional": notional,
            "fee": fee,
            "realized_pnl": realized,
            "inv_units": self.inv_units,
            "flow_ratio": flow_ratio,
            "reason": reason,
        }

    def flatten_all(
        self,
        *,
        ts_ms: int,
        price: float,
        fee_rate: float,
        flow_ratio: float,
        reason: str,
    ) -> dict[str, Any] | None:
        """市价全平当前所有净仓位（用于硬止损或超时强平）。"""
        if self.inv_units == 0 or self.qty == 0.0:
            return None
        if self.qty > 0:
            side = "SELL"
            action = "STOP_LONG"
            fill_qty = self.qty
            realized = fill_qty * (price - self.avg_entry)
        else:
            side = "BUY"
            action = "STOP_SHORT"
            fill_qty = -self.qty
            realized = fill_qty * (self.avg_entry - price)

        notional = fill_qty * price
        fee = notional * fee_rate
        self.cash += realized - fee
        self.total_fees += fee
        self.trades_count += 1
        self.qty = 0.0
        self.avg_entry = 0.0
        self.inv_units = 0
        self.update_drawdown(price)

        return {
            "ts_ms": ts_ms,
            "strategy": self.strategy_name,
            "side": side,
            "action": action,
            "price": price,
            "qty": fill_qty,
            "notional": notional,
            "fee": fee,
            "realized_pnl": realized,
            "inv_units": 0,
            "flow_ratio": flow_ratio,
            "reason": reason,
        }

    def snapshot(self, ts_ms: int, tracker: MicrostructureTracker) -> dict[str, Any]:
        mark = tracker.mid
        self.update_drawdown(mark)
        return {
            "ts_ms": ts_ms,
            "strategy": self.strategy_name,
            "mark_price": mark,
            "cash_balance": self.cash,
            "unrealized_pnl": self.unrealized_pnl(mark),
            "equity": self.equity(mark),
            "max_dd_pct": self.max_dd_pct,
            "inv_units": self.inv_units,
            "notional": self.notional(mark),
            "flow_ratio_60s": tracker.flow_ratio(60.0, ts_ms),
            "atr_pct": tracker.atr_pct(60),
            "trades_count": self.trades_count,
            "total_fees": self.total_fees,
        }

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "cash": self.cash,
            "qty": self.qty,
            "avg_entry": self.avg_entry,
            "inv_units": self.inv_units,
            "total_fees": self.total_fees,
            "trades_count": self.trades_count,
            "peak_equity": self.peak_equity,
            "max_dd_pct": self.max_dd_pct,
            "liquidated": self.liquidated,
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return
        self.cash = float(state.get("cash", self.cash))
        self.qty = float(state.get("qty", self.qty))
        self.avg_entry = float(state.get("avg_entry", self.avg_entry))
        self.inv_units = int(state.get("inv_units", self.inv_units))
        self.total_fees = float(state.get("total_fees", self.total_fees))
        self.trades_count = int(state.get("trades_count", self.trades_count))
        self.peak_equity = float(state.get("peak_equity", self.peak_equity))
        self.max_dd_pct = float(state.get("max_dd_pct", self.max_dd_pct))
        self.liquidated = bool(state.get("liquidated", self.liquidated))


class CvdMakerSim:
    """玩法 1：CVD 订单流避雷针 + 动态 ATR 做市 + 轻仓成本保护 + 5% 硬止损 + 冷却/单日熔断。"""

    NAME = "play1_cvd_mm"

    def __init__(self, cfg: CvdMakerConfig | None = None) -> None:
        self.cfg = cfg or CvdMakerConfig()
        self.account = PaperAccount(self.NAME, self.cfg.initial_capital)
        self.bid_quote: ActiveQuote | None = None
        self.ask_quote: ActiveQuote | None = None
        self._last_refresh_ms: int = 0
        self._last_block_state: int = 0  # +1 停空, -1 停多, 0 双边正常
        self._cooldown_until_ms: int = 0
        self._current_day_id: int = -1
        self._day_start_equity: float = self.cfg.initial_capital
        self._stops_today: int = 0
        self._daily_halted: bool = False
        self._daily_halt_reason: str = ""

    def _sync_utc_day(self, ts_ms: int, mark_price: float) -> None:
        """跨 UTC 自然日时重置单日止损计数与熔断状态。"""
        day_id = ts_ms // 86_400_000
        if day_id != self._current_day_id:
            self._current_day_id = day_id
            self._day_start_equity = self.account.equity(mark_price)
            self._stops_today = 0
            self._daily_halted = False
            self._daily_halt_reason = ""

    def _on_hard_stop_triggered(self, ts_ms: int, mark_price: float) -> None:
        """记录硬止损并更新冷却期与单日熔断状态。"""
        self._stops_today += 1
        if self.cfg.stop_cooldown_sec > 0:
            self._cooldown_until_ms = max(
                self._cooldown_until_ms,
                ts_ms + int(self.cfg.stop_cooldown_sec * 1000),
            )
        day_pnl = self.account.equity(mark_price) - self._day_start_equity
        if self.cfg.daily_max_stops > 0 and self._stops_today >= self.cfg.daily_max_stops:
            self._daily_halted = True
            self._daily_halt_reason = f"daily_max_stops_{self._stops_today}"
        elif self.cfg.daily_loss_limit_usd > 0 and day_pnl <= -self.cfg.daily_loss_limit_usd:
            self._daily_halted = True
            self._daily_halt_reason = f"daily_loss_limit_{self.cfg.daily_loss_limit_usd:.0f}U"

    def on_tick(self, ts_ms: int, tracker: MicrostructureTracker) -> list[dict[str, Any]]:
        if self.account.liquidated or tracker.best_bid <= 0 or tracker.best_ask <= 0:
            return []

        self._sync_utc_day(ts_ms, tracker.mid)

        fills: list[dict[str, Any]] = []
        flow = tracker.flow_ratio(self.cfg.cvd_window_sec, ts_ms)

        # 1. 硬止损检查（按当前盘口对手价）
        if self.account.inv_units != 0 and self.cfg.stop_loss_pct > 0:
            if self.account.inv_units > 0:
                stop_px = self.account.avg_entry * (1.0 - self.cfg.stop_loss_pct)
                if tracker.best_bid <= stop_px:
                    exec_px = tracker.best_bid * (1.0 - self.cfg.stop_slippage)
                    ev = self.account.flatten_all(
                        ts_ms=ts_ms,
                        price=exec_px,
                        fee_rate=self.cfg.taker_fee,
                        flow_ratio=flow,
                        reason=f"hard_stop_loss_{self.cfg.stop_loss_pct*100:.1f}%",
                    )
                    if ev:
                        fills.append(ev)
                    self.bid_quote = None
                    self.ask_quote = None
                    self._last_refresh_ms = 0
                    self._on_hard_stop_triggered(ts_ms, tracker.mid)
                    return fills
            else:
                stop_px = self.account.avg_entry * (1.0 + self.cfg.stop_loss_pct)
                if tracker.best_ask >= stop_px:
                    exec_px = tracker.best_ask * (1.0 + self.cfg.stop_slippage)
                    ev = self.account.flatten_all(
                        ts_ms=ts_ms,
                        price=exec_px,
                        fee_rate=self.cfg.taker_fee,
                        flow_ratio=flow,
                        reason=f"hard_stop_loss_{self.cfg.stop_loss_pct*100:.1f}%",
                    )
                    if ev:
                        fills.append(ev)
                    self.bid_quote = None
                    self.ask_quote = None
                    self._last_refresh_ms = 0
                    self._on_hard_stop_triggered(ts_ms, tracker.mid)
                    return fills

        # 1.5 空仓时检查单日亏损熔断，或处于冷却/熔断期时禁止新挂单
        if self.account.inv_units == 0:
            if not self._daily_halted and self.cfg.daily_loss_limit_usd > 0:
                day_pnl = self.account.equity(tracker.mid) - self._day_start_equity
                if day_pnl <= -self.cfg.daily_loss_limit_usd:
                    self._daily_halted = True
                    self._daily_halt_reason = f"daily_loss_limit_{self.cfg.daily_loss_limit_usd:.0f}U"
            if self._daily_halted or ts_ms < self._cooldown_until_ms:
                self.bid_quote = None
                self.ask_quote = None
                self.account.update_drawdown(tracker.mid)
                return fills

        # 2. 检查当前挂单是否被盘口严格穿透成交
        #    Maker 买单：best_ask <= bid_price 必成交
        #    Maker 卖单：best_bid >= ask_price 必成交
        filled_any = False
        if self.bid_quote is not None and tracker.best_ask <= self.bid_quote.price:
            ev = self.account.execute_unit_fill(
                ts_ms=ts_ms,
                side="BUY",
                price=self.bid_quote.price,
                unit_notional=self.cfg.order_notional,
                fee_rate=self.cfg.maker_fee,
                flow_ratio=flow,
                reason=self.bid_quote.reason,
            )
            fills.append(ev)
            self.bid_quote = None
            filled_any = True
        elif self.ask_quote is not None and tracker.best_bid >= self.ask_quote.price:
            ev = self.account.execute_unit_fill(
                ts_ms=ts_ms,
                side="SELL",
                price=self.ask_quote.price,
                unit_notional=self.cfg.order_notional,
                fee_rate=self.cfg.maker_fee,
                flow_ratio=flow,
                reason=self.ask_quote.reason,
            )
            fills.append(ev)
            self.ask_quote = None
            filled_any = True

        # 3. CVD 避雷针 + 60m 慢趋势避雷针状态判断
        if flow > self.cfg.cvd_block_threshold:
            block_state = 1   # 资金疯狂扫货 -> 暂停新开空单
        elif flow < -self.cfg.cvd_block_threshold:
            block_state = -1  # 资金疯狂砸盘 -> 暂停新开多单
        else:
            block_state = 0

        if block_state == 0 and self.cfg.trend_block_pct > 0:
            trend_ret = tracker.window_return_pct(self.cfg.trend_window_bars)
            if trend_ret >= self.cfg.trend_block_pct:
                block_state = 1   # 60m 单边慢涨 -> 暂停逆势开/加空单
            elif trend_ret <= -self.cfg.trend_block_pct:
                block_state = -1  # 60m 单边慢跌 -> 暂停逆势开/加多单

        need_refresh = (
            filled_any
            or self._last_refresh_ms == 0
            or block_state != self._last_block_state
            or (ts_ms - self._last_refresh_ms) >= int(self.cfg.quote_refresh_sec * 1000)
        )
        if need_refresh:
            self._refresh_quotes(ts_ms, tracker, block_state)
            self._last_block_state = block_state
            self._last_refresh_ms = ts_ms

        self.account.update_drawdown(tracker.mid)
        return fills

    def _refresh_quotes(self, ts_ms: int, tracker: MicrostructureTracker, block_state: int) -> None:
        mid = tracker.mid
        hs = tracker.atr_pct(60) * self.cfg.atr_mult
        hs = max(self.cfg.min_half_spread, min(self.cfg.max_half_spread, hs))

        inv = self.account.inv_units
        center = mid * (1.0 - self.cfg.skew_ratio * hs * inv)
        bid_px = center * (1.0 - hs)
        ask_px = center * (1.0 + hs)

        # 轻仓成本价保护（ProtU = 5）+ 重仓平滑渐进释放（杜绝 5->6 份断崖跳变贴盘口割肉）
        if self.cfg.protect_max_units > 0 and inv != 0 and self.account.avg_entry > 0:
            min_edge = max(self.cfg.heavy_min_edge_ratio * hs, self.cfg.min_half_spread * 0.5)
            abs_inv = abs(inv)
            if inv > 0:
                bid_px = min(bid_px, self.account.avg_entry * (1.0 - hs))
                prot_px = self.account.avg_entry * (1.0 + self.cfg.profit_floor)
                if abs_inv <= self.cfg.protect_max_units:
                    ask_px = max(ask_px, prot_px)
                else:
                    safe_floor = mid * (1.0 + min_edge)
                    span = max(1, self.cfg.max_units - self.cfg.protect_max_units)
                    decay = max(0.0, 1.0 - (abs_inv - self.cfg.protect_max_units) / span)
                    smooth_floor = prot_px - (1.0 - decay) * max(0.0, prot_px - safe_floor)
                    ask_px = max(ask_px, smooth_floor, safe_floor)
            else:
                ask_px = max(ask_px, self.account.avg_entry * (1.0 + hs))
                prot_px = self.account.avg_entry * (1.0 - self.cfg.profit_floor)
                if abs_inv <= self.cfg.protect_max_units:
                    bid_px = min(bid_px, prot_px)
                else:
                    safe_cap = mid * (1.0 - min_edge)
                    span = max(1, self.cfg.max_units - self.cfg.protect_max_units)
                    decay = max(0.0, 1.0 - (abs_inv - self.cfg.protect_max_units) / span)
                    smooth_cap = prot_px + (1.0 - decay) * max(0.0, safe_cap - prot_px)
                    bid_px = min(bid_px, smooth_cap, safe_cap)

        # Post-Only 约束：不跨盘口吃单
        bid_px = min(bid_px, tracker.best_bid)
        ask_px = max(ask_px, tracker.best_ask)

        # 买单资格：减空单始终允许；新开/加多单需未达上限且未被 CVD 砸盘避雷针拦截
        allow_buy = (inv < 0) or (inv < self.cfg.max_units and block_state != -1)
        # 卖单资格：减多单始终允许；新开/加空单需未达上限且未被 CVD 扫货避雷针拦截
        allow_sell = (inv > 0) or (inv > -self.cfg.max_units and block_state != 1)

        self.bid_quote = (
            ActiveQuote("BUY", bid_px, self.cfg.order_notional, ts_ms, f"cvd_mm_hs={hs*100:.2f}%")
            if allow_buy
            else None
        )
        self.ask_quote = (
            ActiveQuote("SELL", ask_px, self.cfg.order_notional, ts_ms, f"cvd_mm_hs={hs*100:.2f}%")
            if allow_sell
            else None
        )

    def status_dict(self, ts_ms: int, tracker: MicrostructureTracker) -> dict[str, Any]:
        snap = self.account.snapshot(ts_ms, tracker)
        snap["bid_quote"] = round(self.bid_quote.price, 4) if self.bid_quote else None
        snap["ask_quote"] = round(self.ask_quote.price, 4) if self.ask_quote else None
        snap["cvd_block"] = self._last_block_state
        snap["stops_today"] = self._stops_today
        snap["cooldown_remaining_sec"] = max(0, int((self._cooldown_until_ms - ts_ms) / 1000))
        snap["daily_halted"] = self._daily_halted
        snap["daily_halt_reason"] = self._daily_halt_reason
        snap["day_pnl"] = round(self.account.equity(tracker.mid) - self._day_start_equity, 4)
        return snap

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "account": self.account.to_state_dict(),
            "current_day_id": self._current_day_id,
            "day_start_equity": self._day_start_equity,
            "stops_today": self._stops_today,
            "cooldown_until_ms": self._cooldown_until_ms,
            "daily_halted": self._daily_halted,
            "daily_halt_reason": self._daily_halt_reason,
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return
        if isinstance(state.get("account"), dict):
            self.account.restore_state(state["account"])
        self._current_day_id = int(state.get("current_day_id", self._current_day_id))
        self._day_start_equity = float(state.get("day_start_equity", self._day_start_equity))
        self._stops_today = int(state.get("stops_today", self._stops_today))
        self._cooldown_until_ms = int(state.get("cooldown_until_ms", self._cooldown_until_ms))
        self._daily_halted = bool(state.get("daily_halted", self._daily_halted))
        self._daily_halt_reason = str(state.get("daily_halt_reason", self._daily_halt_reason))


class SpikeSniperSim:
    """玩法 2：爆量插针 + 20 秒订单流拐头狙击（快进快出，绝不扛单）。"""

    NAME = "play2_spike_sniper"

    def __init__(self, cfg: SpikeSniperConfig | None = None) -> None:
        self.cfg = cfg or SpikeSniperConfig()
        self.account = PaperAccount(self.NAME, self.cfg.initial_capital)
        self.state: str = "IDLE"  # IDLE | ARMED_LONG | ARMED_SHORT | PENDING_ENTRY | IN_POSITION
        self.armed_until_ms: int = 0
        self.spike_extreme: float = 0.0
        self.entry_quote: ActiveQuote | None = None
        self.tp_quote: ActiveQuote | None = None
        self.sl_price: float = 0.0
        self.entry_ts_ms: int = 0
        self.cooldown_until_ms: int = 0

    def on_tick(self, ts_ms: int, tracker: MicrostructureTracker) -> list[dict[str, Any]]:
        if self.account.liquidated or tracker.best_bid <= 0 or tracker.best_ask <= 0:
            return []

        fills: list[dict[str, Any]] = []
        flow20 = tracker.flow_ratio(self.cfg.confirm_window_sec, ts_ms)

        # 状态 1：持仓中 -> 检查止盈 / 硬止损 / 15 分钟超时强平
        if self.state == "IN_POSITION" and self.account.inv_units != 0:
            is_long = self.account.inv_units > 0
            # 硬止损优先
            if (is_long and tracker.best_bid <= self.sl_price) or (
                not is_long and tracker.best_ask >= self.sl_price
            ):
                exec_px = (
                    tracker.best_bid * (1.0 - self.cfg.stop_slippage)
                    if is_long
                    else tracker.best_ask * (1.0 + self.cfg.stop_slippage)
                )
                ev = self.account.flatten_all(
                    ts_ms=ts_ms,
                    price=exec_px,
                    fee_rate=self.cfg.taker_fee,
                    flow_ratio=flow20,
                    reason="sniper_stop_loss",
                )
                if ev:
                    fills.append(ev)
                self._reset_to_idle(ts_ms)
                return fills

            # Maker 止盈穿透检查
            if self.tp_quote is not None:
                tp_hit = (
                    (is_long and tracker.best_bid >= self.tp_quote.price)
                    or (not is_long and tracker.best_ask <= self.tp_quote.price)
                )
                if tp_hit:
                    ev = self.account.execute_unit_fill(
                        ts_ms=ts_ms,
                        side=self.tp_quote.side,
                        price=self.tp_quote.price,
                        unit_notional=self.cfg.order_notional,
                        fee_rate=self.cfg.maker_fee,
                        flow_ratio=flow20,
                        reason="sniper_take_profit",
                    )
                    fills.append(ev)
                    self._reset_to_idle(ts_ms)
                    return fills

            # 最长持仓超时强平（绝不过夜扛单）
            if (ts_ms - self.entry_ts_ms) >= int(self.cfg.max_hold_sec * 1000):
                exec_px = tracker.best_bid if is_long else tracker.best_ask
                ev = self.account.flatten_all(
                    ts_ms=ts_ms,
                    price=exec_px,
                    fee_rate=self.cfg.taker_fee,
                    flow_ratio=flow20,
                    reason="sniper_max_hold_timeout",
                )
                if ev:
                    fills.append(ev)
                self._reset_to_idle(ts_ms)
                return fills

            self.account.update_drawdown(tracker.mid)
            return fills

        # 状态 2：Maker 进场单等待成交
        if self.state == "PENDING_ENTRY" and self.entry_quote is not None:
            q = self.entry_quote
            hit = (
                (q.side == "BUY" and tracker.best_ask <= q.price)
                or (q.side == "SELL" and tracker.best_bid >= q.price)
            )
            if hit:
                ev = self.account.execute_unit_fill(
                    ts_ms=ts_ms,
                    side=q.side,
                    price=q.price,
                    unit_notional=self.cfg.order_notional,
                    fee_rate=self.cfg.maker_fee,
                    flow_ratio=flow20,
                    reason=q.reason,
                )
                fills.append(ev)
                self.entry_quote = None
                self.entry_ts_ms = ts_ms
                self.state = "IN_POSITION"
                if q.side == "BUY":
                    tp_px = q.price * (1.0 + self.cfg.tp_pct)
                    self.tp_quote = ActiveQuote("SELL", tp_px, self.cfg.order_notional, ts_ms, "sniper_tp")
                    self.sl_price = q.price * (1.0 - self.cfg.sl_pct)
                else:
                    tp_px = q.price * (1.0 - self.cfg.tp_pct)
                    self.tp_quote = ActiveQuote("BUY", tp_px, self.cfg.order_notional, ts_ms, "sniper_tp")
                    self.sl_price = q.price * (1.0 + self.cfg.sl_pct)
                return fills

            if (ts_ms - q.placed_ts_ms) >= int(self.cfg.entry_timeout_sec * 1000):
                self.entry_quote = None
                self.state = "IDLE"
                return fills

            # 防逆向选择：挂单尚未被穿透前，若 20s 订单流已重新反扑（多单转净卖 / 空单转净买），立即撤单
            flow_reversed = (q.side == "BUY" and flow20 < 0.0) or (q.side == "SELL" and flow20 > 0.0)
            if flow_reversed:
                self.entry_quote = None
                self.state = "IDLE"
            return fills

        # 冷却期内不寻找新信号
        if ts_ms < self.cooldown_until_ms:
            return fills

        # 状态 3：已捕捉到爆量插针，等待 20 秒订单流拐头确认
        if self.state == "ARMED_LONG":
            if ts_ms > self.armed_until_ms:
                self.state = "IDLE"
            elif flow20 >= self.cfg.confirm_flow_flip:
                self.entry_quote = ActiveQuote(
                    "BUY", tracker.best_bid, self.cfg.order_notional, ts_ms,
                    f"spike_dump_flip_f20={flow20:+.2f}",
                )
                self.state = "PENDING_ENTRY"
            return fills

        if self.state == "ARMED_SHORT":
            if ts_ms > self.armed_until_ms:
                self.state = "IDLE"
            elif flow20 <= -self.cfg.confirm_flow_flip:
                self.entry_quote = ActiveQuote(
                    "SELL", tracker.best_ask, self.cfg.order_notional, ts_ms,
                    f"spike_pump_flip_f20={flow20:+.2f}",
                )
                self.state = "PENDING_ENTRY"
            return fills

        # 状态 4：IDLE -> 监测当前 1m K 线是否出现爆量急拉/急砸（含 ATR 动态门槛与 60m 单边趋势过滤）
        bar = tracker.current_bar
        if bar is not None and tracker.closed_bars_count >= 5:
            vol_ratio = tracker.current_volume_ratio(30)
            ret = bar.return_pct
            min_spike = max(
                self.cfg.price_spike_pct,
                tracker.atr_pct(60) * self.cfg.price_spike_atr_mult,
            )
            if vol_ratio >= self.cfg.vol_spike_mult and abs(ret) >= min_spike:
                trend_ret = (
                    tracker.window_return_pct(self.cfg.trend_window_bars)
                    if self.cfg.trend_block_pct > 0
                    else 0.0
                )
                if ret <= -min_spike:
                    # 60m 单边暴跌时不盲目接飞刀抄底
                    if self.cfg.trend_block_pct <= 0 or trend_ret > -self.cfg.trend_block_pct:
                        self.armed_until_ms = ts_ms + int(self.cfg.arm_ttl_sec * 1000)
                        self.state = "ARMED_LONG"
                        self.spike_extreme = bar.low
                else:
                    # 60m 单边主升浪时不逆势摸顶空插针
                    if self.cfg.trend_block_pct <= 0 or trend_ret < self.cfg.trend_block_pct:
                        self.armed_until_ms = ts_ms + int(self.cfg.arm_ttl_sec * 1000)
                        self.state = "ARMED_SHORT"
                        self.spike_extreme = bar.high

        return fills

    def _reset_to_idle(self, ts_ms: int) -> None:
        self.state = "IDLE"
        self.entry_quote = None
        self.tp_quote = None
        self.sl_price = 0.0
        self.cooldown_until_ms = ts_ms + int(self.cfg.cooldown_sec * 1000)

    def status_dict(self, ts_ms: int, tracker: MicrostructureTracker) -> dict[str, Any]:
        snap = self.account.snapshot(ts_ms, tracker)
        snap["sniper_state"] = self.state
        snap["entry_quote"] = round(self.entry_quote.price, 4) if self.entry_quote else None
        snap["tp_quote"] = round(self.tp_quote.price, 4) if self.tp_quote else None
        snap["sl_price"] = round(self.sl_price, 4) if self.sl_price > 0 else None
        return snap

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "account": self.account.to_state_dict(),
            "state": self.state if self.state == "IN_POSITION" else "IDLE",
            "entry_ts_ms": self.entry_ts_ms,
            "sl_price": self.sl_price,
            "cooldown_until_ms": self.cooldown_until_ms,
            "tp_quote": (
                {
                    "side": self.tp_quote.side,
                    "price": self.tp_quote.price,
                    "notional": self.tp_quote.notional,
                    "placed_ts_ms": self.tp_quote.placed_ts_ms,
                    "reason": self.tp_quote.reason,
                }
                if self.tp_quote is not None and self.state == "IN_POSITION"
                else None
            ),
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return
        if isinstance(state.get("account"), dict):
            self.account.restore_state(state["account"])
        self.cooldown_until_ms = int(state.get("cooldown_until_ms", self.cooldown_until_ms))
        if state.get("state") == "IN_POSITION" and self.account.inv_units != 0:
            self.state = "IN_POSITION"
            self.entry_ts_ms = int(state.get("entry_ts_ms", 0))
            self.sl_price = float(state.get("sl_price", 0.0))
            tp = state.get("tp_quote")
            if isinstance(tp, dict):
                self.tp_quote = ActiveQuote(
                    side=str(tp["side"]),
                    price=float(tp["price"]),
                    notional=float(tp["notional"]),
                    placed_ts_ms=int(tp["placed_ts_ms"]),
                    reason=str(tp.get("reason", "sniper_tp")),
                )
        else:
            self.state = "IDLE"
            self.entry_quote = None
            self.tp_quote = None
            self.sl_price = 0.0
