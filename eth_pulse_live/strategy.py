"""纯规则策略引擎：1h 结构信号 + 1m 脉冲质检（COMBO_B2：3 个高动能正期望组合）+ 小时收盘出场逻辑。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from zec_replay.backtest import Holding, Setup, exit_reason, find_entry
from zec_replay.data import Candle, completed_daily_window, replay_window
from zec_replay.deepseek import Position
from zec_replay.price_action import Direction, describe_price_action

from .config import LIGHT_QUANTITY, NORMAL_QUANTITY, PULSE_THRESHOLD

if TYPE_CHECKING:
    from .dvol_gate import VolatilityGateSnapshot

# 允许入场的 1h 原生形态白名单：reason -> 是否要求信号当小时有 1m 脉冲
# 两年全周期（2024-12 ~ 2026-12）样本外验证：移除几乎打平且占坑的「急跌后急反抽」，
# 并配合多头趋势腿「脉冲回踩确认」（上一小时向上 1m 脉冲 + 当前小时回踩守中位 + 日线非跌）构成 COMBO_B2。
BREAKDOWN_SHORT_REASON = "横盘收破下沿"
REBOUND_LONG_REASON = "两根强反弹"
ALLOWED_COMBINATIONS: dict[str, bool] = {
    BREAKDOWN_SHORT_REASON: True,   # 空：必须有 1m 脉冲 (>= 0.5%)，且屏蔽日线整体向上时的逆势空
    REBOUND_LONG_REASON: True,      # 多：必须有 1m 脉冲 (>= 0.5%)，失效位距离 <= 2.5% 开普通仓，否则轻仓
}
PULSE_PULLBACK_REASON = "脉冲回踩确认"
PULSE_PULLBACK_CLOSE_TOLERANCE = 0.998
REBOUND_NORMAL_MAX_INVALIDATION_DIST = 0.025


@dataclass(frozen=True)
class PulseMetrics:
    bar_count: int
    max_body_pct: float   # 百分比，如 0.72 表示 0.72%
    max_range_pct: float  # 百分比
    pulse_count: int
    has_pulse: bool

    def to_dict(self) -> dict:
        return {
            "bar_count": self.bar_count,
            "max_body_pct": round(self.max_body_pct, 4),
            "max_range_pct": round(self.max_range_pct, 4),
            "pulse_count": self.pulse_count,
            "has_pulse": self.has_pulse,
        }


@dataclass(frozen=True)
class ActivePosition:
    side: str               # "LONG" | "SHORT"
    quantity: Decimal
    entry_price: float
    opened_at: datetime
    reason: str
    invalidation: float
    entry_fee: float = 0.0
    disaster_stop_price: float | None = None
    disaster_stop_order_id: str | None = None
    partial_tp_price: float | None = None
    partial_tp_order_id: str | None = None
    partial_tp_quantity: Decimal | None = None
    partial_tp_filled: bool = False
    breakeven_armed: bool = False

    def to_holding(self) -> Holding:
        pos = Position.LONG if self.side == "LONG" else Position.SHORT
        setup = Setup(position=pos, quantity=float(self.quantity), reason=self.reason, invalidation=self.invalidation)
        return Holding(setup=setup, opened=self.opened_at, price=self.entry_price, entry_fee=self.entry_fee)

    def to_dict(self) -> dict:
        return {
            "side": self.side,
            "quantity": str(self.quantity),
            "entry_price": self.entry_price,
            "opened_at": self.opened_at.isoformat(),
            "reason": self.reason,
            "invalidation": self.invalidation,
            "entry_fee": self.entry_fee,
            "disaster_stop_price": self.disaster_stop_price,
            "disaster_stop_order_id": self.disaster_stop_order_id,
            "partial_tp_price": self.partial_tp_price,
            "partial_tp_order_id": self.partial_tp_order_id,
            "partial_tp_quantity": str(self.partial_tp_quantity) if self.partial_tp_quantity is not None else None,
            "partial_tp_filled": self.partial_tp_filled,
            "breakeven_armed": self.breakeven_armed,
        }

    @classmethod
    def from_dict(cls, raw: dict | None) -> ActivePosition | None:
        if not raw:
            return None
        stop_px = raw.get("disaster_stop_price")
        stop_oid = raw.get("disaster_stop_order_id")
        tp_px = raw.get("partial_tp_price")
        tp_oid = raw.get("partial_tp_order_id")
        tp_qty = raw.get("partial_tp_quantity")
        return cls(
            side=str(raw["side"]),
            quantity=Decimal(str(raw["quantity"])),
            entry_price=float(raw["entry_price"]),
            opened_at=datetime.fromisoformat(str(raw["opened_at"])),
            reason=str(raw["reason"]),
            invalidation=float(raw["invalidation"]),
            entry_fee=float(raw.get("entry_fee", 0.0)),
            disaster_stop_price=float(stop_px) if stop_px is not None else None,
            disaster_stop_order_id=str(stop_oid) if stop_oid is not None else None,
            partial_tp_price=float(tp_px) if tp_px is not None else None,
            partial_tp_order_id=str(tp_oid) if tp_oid is not None else None,
            partial_tp_quantity=Decimal(str(tp_qty)) if tp_qty is not None else None,
            partial_tp_filled=bool(raw.get("partial_tp_filled", False)),
            breakeven_armed=bool(raw.get("breakeven_armed", False)),
        )


def compute_disaster_stop_price(side: str, entry_price: float, stop_pct: float | None) -> float | None:
    """按入场价与灾难止损比例计算盘中兜底止损价（ETHUSDT 最小跳动 0.01）。"""
    if stop_pct is None or stop_pct <= 0 or entry_price <= 0:
        return None
    if side == "LONG":
        return round(entry_price * (1.0 - stop_pct), 2)
    return round(entry_price * (1.0 + stop_pct), 2)


def compute_partial_tp_price(side: str, entry_price: float, tp_pct: float | None) -> float | None:
    """按入场价与分批止盈比例计算限价止盈价（ETHUSDT 最小跳动 0.01）。"""
    if tp_pct is None or tp_pct <= 0 or entry_price <= 0:
        return None
    if side == "LONG":
        return round(entry_price * (1.0 + tp_pct), 2)
    return round(entry_price * (1.0 - tp_pct), 2)


def compute_partial_tp_quantity(
    quantity: Decimal,
    fraction: float = 0.5,
    min_quantity: Decimal = Decimal("0.8"),
) -> Decimal | None:
    """仅对不小于 min_quantity 的普通仓（如 1.0 ETH）计算分批止盈数量（步长 0.001 ETH）。"""
    if quantity < min_quantity or fraction <= 0 or fraction >= 1:
        return None
    tp_qty = (quantity * Decimal(str(fraction))).quantize(Decimal("0.001"))
    if tp_qty <= 0 or tp_qty >= quantity:
        return None
    return tp_qty.normalize()


@dataclass(frozen=True)
class StrategyDecision:
    action: str                      # "HOLD_FLAT" | "HOLD_POSITION" | "OPEN_LONG" | "OPEN_SHORT" | "CLOSE" | "REVERSE_LONG" | "REVERSE_SHORT"
    daily_direction: str | None
    raw_signal: Setup | None
    filtered_signal: Setup | None
    filter_note: str
    exit_note: str | None
    open_quantity: Decimal | None
    open_side: str | None
    open_reason: str | None
    open_invalidation: float | None
    pulse: PulseMetrics
    vol_gate: VolatilityGateSnapshot | None = None

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "daily_direction": self.daily_direction,
            "raw_signal": (
                {
                    "side": "LONG" if self.raw_signal.position == Position.LONG else "SHORT",
                    "reason": self.raw_signal.reason,
                    "invalidation": self.raw_signal.invalidation,
                }
                if self.raw_signal
                else None
            ),
            "filter_note": self.filter_note,
            "exit_note": self.exit_note,
            "open_quantity": str(self.open_quantity) if self.open_quantity is not None else None,
            "open_side": self.open_side,
            "open_reason": self.open_reason,
            "open_invalidation": self.open_invalidation,
            "pulse": self.pulse.to_dict(),
            "vol_gate": self.vol_gate.to_dict() if self.vol_gate is not None else None,
        }


def compute_pulse_metrics(candles_1m: list[dict]) -> PulseMetrics:
    max_body = 0.0
    max_range = 0.0
    pulse_count = 0
    for bar in candles_1m:
        o = float(bar["open"])
        if o <= 0:
            continue
        body = abs(float(bar["close"]) - o) / o
        rng = (float(bar["high"]) - float(bar["low"])) / o
        if body > max_body:
            max_body = body
        if rng > max_range:
            max_range = rng
        if body >= PULSE_THRESHOLD:
            pulse_count += 1
    return PulseMetrics(
        bar_count=len(candles_1m),
        max_body_pct=max_body * 100.0,
        max_range_pct=max_range * 100.0,
        pulse_count=pulse_count,
        has_pulse=max_body >= PULSE_THRESHOLD,
    )


def map_quantity(raw_qty: float) -> Decimal:
    return NORMAL_QUANTITY if raw_qty > 0.5 else LIGHT_QUANTITY


def rebound_invalidation_distance(close_price: float, invalidation: float) -> float | None:
    """计算「两根强反弹」当前收盘价距入场失效位的相对回撤空间（比例，如 0.025 表示 2.5%）。"""
    if close_price <= 0:
        return None
    return (close_price - invalidation) / close_price


def resolve_entry_quantity(signal: Setup, close_price: float) -> tuple[Decimal, str | None]:
    """根据形态规则解析计划仓位（F2：两根强反弹失效位距离 <= 2.5% 给普通仓，否则轻仓）。"""
    if signal.reason == REBOUND_LONG_REASON:
        dist = rebound_invalidation_distance(close_price, signal.invalidation)
        if dist is not None and 0.0 <= dist <= REBOUND_NORMAL_MAX_INVALIDATION_DIST:
            return (
                NORMAL_QUANTITY,
                f"失效位距离 {dist * 100:.2f}% ≤ {REBOUND_NORMAL_MAX_INVALIDATION_DIST * 100:.1f}%",
            )
        dist_desc = (
            f"失效位距离 {dist * 100:.2f}% > {REBOUND_NORMAL_MAX_INVALIDATION_DIST * 100:.1f}%"
            if dist is not None
            else "失效位距离无效"
        )
        return LIGHT_QUANTITY, dist_desc
    return map_quantity(signal.quantity), None


def needs_prev_hour_1m_check(candles_1h: tuple[Candle, ...]) -> bool:
    """快速判断最近两根 1h K 线是否满足「脉冲回踩确认」的价格几何条件（用于决定是否补拉上小时 1m）。"""
    if len(candles_1h) < 2:
        return False
    sig_bar, conf_bar = candles_1h[-2], candles_1h[-1]
    if sig_bar.close <= sig_bar.open:
        return False
    mid_px = (sig_bar.open + sig_bar.close) / 2.0
    return conf_bar.low >= mid_px and conf_bar.close >= sig_bar.close * PULSE_PULLBACK_CLOSE_TOLERANCE


def find_pulse_pullback_entry(
    candles_1h: tuple[Candle, ...],
    candles_1m_prev_hour: list[dict] | None,
    daily_dir: Direction | None,
) -> tuple[Setup | None, str | None]:
    """COMBO_B2 多头趋势腿：上一根 1h 收阳且含向上 1m 脉冲(≥0.5%) + 本根 1h 回踩守中位 + 日线非跌 -> 1.0 ETH。"""
    if not candles_1m_prev_hour or not needs_prev_hour_1m_check(candles_1h):
        return None, None

    max_up_body = 0.0
    for bar in candles_1m_prev_hour:
        o = float(bar["open"])
        if o <= 0:
            continue
        up_body = (float(bar["close"]) - o) / o
        if up_body > max_up_body:
            max_up_body = up_body
    if max_up_body < PULSE_THRESHOLD:
        return None, None

    if daily_dir == Direction.DOWN:
        return (
            None,
            f"形态「{PULSE_PULLBACK_REASON}」因日线整体向下已过滤（上小时向上脉冲 {max_up_body * 100:.2f}%）",
        )

    sig_bar, conf_bar = candles_1h[-2], candles_1h[-1]
    invalidation = min(sig_bar.low, conf_bar.low)
    setup = Setup(Position.LONG, float(NORMAL_QUANTITY), PULSE_PULLBACK_REASON, invalidation)
    note = (
        f"通过质检：形态「{PULSE_PULLBACK_REASON}」+ 上小时向上脉冲 {max_up_body * 100:.2f}% "
        f"→ 计划仓位 {NORMAL_QUANTITY} ETH"
    )
    return setup, note


def evaluate_hour(
    candles_1h: tuple[Candle, ...],
    candles_1m_signal_hour: list[dict],
    active_position: ActivePosition | None,
    candles_1m_prev_hour: list[dict] | None = None,
    vol_gate: VolatilityGateSnapshot | None = None,
) -> StrategyDecision:
    """对刚收盘的最后一根 1h K 线做完整信号与出场评估。"""
    if len(candles_1h) < 40:
        raise ValueError(f"1h K 线数量不足（当前 {len(candles_1h)} 根，至少需要 40 根）。")

    pulse = compute_pulse_metrics(candles_1m_signal_hour)
    index = len(candles_1h) - 1
    window = replay_window(candles_1h, index)
    daily = completed_daily_window(candles_1h, index)
    daily_dir = describe_price_action(daily).direction if daily else None
    daily_label = daily_dir.value if daily_dir else None

    raw_signal = find_entry(window, daily_dir)
    filtered_signal: Setup | None = None
    filter_note = "无小时级入场形态"

    if raw_signal is not None:
        required_pulse = ALLOWED_COMBINATIONS.get(raw_signal.reason)
        if required_pulse is None:
            filter_note = f"形态「{raw_signal.reason}」不在实盘白名单内，已过滤"
        elif pulse.has_pulse != required_pulse:
            need_text = "需要有 1m 脉冲 (≥0.5%)" if required_pulse else "需要无 1m 脉冲 (<0.5%)"
            actual_text = f"实际最大实体 {pulse.max_body_pct:.2f}%"
            filter_note = f"形态「{raw_signal.reason}」未通过 1m 质检（{need_text}，{actual_text}），已过滤"
        elif raw_signal.reason == BREAKDOWN_SHORT_REASON and daily_dir == Direction.UP:
            filter_note = (
                f"形态「{raw_signal.reason}」因日线整体向上逆势做空已过滤"
                f"（实际最大实体 {pulse.max_body_pct:.2f}%）"
            )
        else:
            mapped_qty, sizing_note = resolve_entry_quantity(raw_signal, candles_1h[-1].close)
            filtered_signal = replace(raw_signal, quantity=float(mapped_qty))
            pulse_desc = f"有脉冲 {pulse.max_body_pct:.2f}%" if pulse.has_pulse else f"无脉冲 {pulse.max_body_pct:.2f}%"
            extra = f" · {sizing_note}" if sizing_note else ""
            filter_note = f"通过质检：形态「{raw_signal.reason}」+ {pulse_desc}{extra} → 计划仓位 {mapped_qty} ETH"

    # 若原生 1h 白名单未触发，再检查 COMBO_B2 多头趋势腿「脉冲回踩确认」
    if filtered_signal is None:
        pb_signal, pb_note = find_pulse_pullback_entry(candles_1h, candles_1m_prev_hour, daily_dir)
        if pb_signal is not None:
            filtered_signal = pb_signal
            filter_note = pb_note or filter_note
        elif pb_note is not None and raw_signal is None:
            filter_note = pb_note

    # 波动率排雷门控：仅拦截新开仓与反手开仓，绝不影响已有持仓的正常出场
    if filtered_signal is not None and vol_gate is not None and vol_gate.enabled and not vol_gate.allow_entry:
        filtered_signal = None
        filter_note = f"{filter_note} → {vol_gate.reason}"

    if active_position is not None:
        holding = active_position.to_holding()
        # 出场检查中的「下跌后强反弹」沿用原始小时级反弹判定，与回测完全一致
        exit_note = exit_reason(holding, window, raw_signal)
        if exit_note is None:
            return StrategyDecision(
                action="HOLD_POSITION",
                daily_direction=daily_label,
                raw_signal=raw_signal,
                filtered_signal=filtered_signal,
                filter_note=filter_note,
                exit_note=None,
                open_quantity=None,
                open_side=None,
                open_reason=None,
                open_invalidation=None,
                pulse=pulse,
                vol_gate=vol_gate,
            )

        # 检查是否同时触发合规反向信号 -> 反手一律降为轻仓 0.5 ETH
        if filtered_signal is not None:
            sig_side = "LONG" if filtered_signal.position == Position.LONG else "SHORT"
            if sig_side != active_position.side:
                rev_action = "REVERSE_LONG" if sig_side == "LONG" else "REVERSE_SHORT"
                return StrategyDecision(
                    action=rev_action,
                    daily_direction=daily_label,
                    raw_signal=raw_signal,
                    filtered_signal=replace(filtered_signal, quantity=float(LIGHT_QUANTITY)),
                    filter_note=f"{filter_note}（反手降为轻仓 {LIGHT_QUANTITY} ETH）",
                    exit_note=exit_note,
                    open_quantity=LIGHT_QUANTITY,
                    open_side=sig_side,
                    open_reason=filtered_signal.reason,
                    open_invalidation=filtered_signal.invalidation,
                    pulse=pulse,
                    vol_gate=vol_gate,
                )

        return StrategyDecision(
            action="CLOSE",
            daily_direction=daily_label,
            raw_signal=raw_signal,
            filtered_signal=filtered_signal,
            filter_note=filter_note,
            exit_note=exit_note,
            open_quantity=None,
            open_side=None,
            open_reason=None,
            open_invalidation=None,
            pulse=pulse,
            vol_gate=vol_gate,
        )

    # 当前空仓
    if filtered_signal is not None:
        sig_side = "LONG" if filtered_signal.position == Position.LONG else "SHORT"
        qty = NORMAL_QUANTITY if filtered_signal.quantity >= float(NORMAL_QUANTITY) - 1e-9 else LIGHT_QUANTITY
        return StrategyDecision(
            action="OPEN_LONG" if sig_side == "LONG" else "OPEN_SHORT",
            daily_direction=daily_label,
            raw_signal=raw_signal,
            filtered_signal=filtered_signal,
            filter_note=filter_note,
            exit_note=None,
            open_quantity=qty,
            open_side=sig_side,
            open_reason=filtered_signal.reason,
            open_invalidation=filtered_signal.invalidation,
            pulse=pulse,
            vol_gate=vol_gate,
        )

    return StrategyDecision(
        action="HOLD_FLAT",
        daily_direction=daily_label,
        raw_signal=raw_signal,
        filtered_signal=None,
        filter_note=filter_note,
        exit_note=None,
        open_quantity=None,
        open_side=None,
        open_reason=None,
        open_invalidation=None,
        pulse=pulse,
        vol_gate=vol_gate,
    )
