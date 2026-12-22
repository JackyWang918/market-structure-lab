"""H3b 4h 顺势回调均值回归纯规则策略引擎（零外部 IO，100% 可单测）。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
import math

from .config import (
    ATR_PERIOD,
    ATR_SL_MULT,
    BB_PERIOD,
    EMA_SPAN,
    SL_MAX_PCT,
    SL_MIN_PCT,
    Z_THRESHOLD,
)


@dataclass(frozen=True)
class Bar4h:
    open_time_ms: int
    close_time_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class SymbolFilter:
    step_size: Decimal
    tick_size: Decimal
    min_notional: float
    min_qty: Decimal = Decimal("0")


@dataclass(frozen=True)
class SignalEval:
    symbol: str
    bar_open_ms: int
    bar_close_ms: int
    close: float
    ema60: float
    ma20: float
    std20: float
    atr14: float
    z_score: float
    side: str | None          # "LONG" | "SHORT" | None
    sl_pct: float | None
    sl_price: float | None
    tp_price: float | None
    note: str


def calc_ema(values: list[float], span: int) -> list[float]:
    k = 2.0 / (span + 1.0)
    out = [values[0]]
    for x in values[1:]:
        out.append(x * k + out[-1] * (1.0 - k))
    return out


def calc_atr(bars: list[Bar4h], period: int = ATR_PERIOD) -> list[float]:
    n = len(bars)
    out = [math.nan] * n
    tr_sum = 0.0
    for i in range(1, n):
        hi, lo, prev_c = bars[i].high, bars[i].low, bars[i - 1].close
        tr = max(hi - lo, abs(hi - prev_c), abs(lo - prev_c))
        if i <= period:
            tr_sum += tr
            if i == period:
                out[i] = tr_sum / period
        else:
            out[i] = (out[i - 1] * (period - 1) + tr) / period
    return out


def evaluate_4h_bars(symbol: str, bars: list[Bar4h]) -> SignalEval:
    """对已完成收盘的 4h K 线序列（最后一根为刚收盘 K 线）做信号评估。"""
    min_bars = max(EMA_SPAN, BB_PERIOD, ATR_PERIOD) + 5
    if len(bars) < min_bars:
        raise ValueError(f"{symbol} 4h K 线数量不足（当前 {len(bars)} 根，至少需要 {min_bars} 根）")

    closes = [b.close for b in bars]
    ema_series = calc_ema(closes, EMA_SPAN)
    atr_series = calc_atr(bars, ATR_PERIOD)

    last = bars[-1]
    c = last.close
    ema60 = ema_series[-1]
    atr14 = atr_series[-1]

    win20 = closes[-BB_PERIOD:]
    ma20 = sum(win20) / BB_PERIOD
    var20 = max(0.0, sum((x - ma20) ** 2 for x in win20) / BB_PERIOD)
    std20 = math.sqrt(var20)

    if std20 <= 1e-12 or math.isnan(atr14) or atr14 <= 0 or c <= 0:
        return SignalEval(
            symbol=symbol,
            bar_open_ms=last.open_time_ms,
            bar_close_ms=last.close_time_ms,
            close=c,
            ema60=ema60,
            ma20=ma20,
            std20=std20,
            atr14=atr14 if not math.isnan(atr14) else 0.0,
            z_score=0.0,
            side=None,
            sl_pct=None,
            sl_price=None,
            tp_price=None,
            note="波动率异常，跳过",
        )

    z = (c - ma20) / std20
    sl_pct = max(SL_MIN_PCT, min(SL_MAX_PCT, (ATR_SL_MULT * atr14) / c))

    if c > ema60 and z <= -Z_THRESHOLD and ma20 > c:
        return SignalEval(
            symbol=symbol,
            bar_open_ms=last.open_time_ms,
            bar_close_ms=last.close_time_ms,
            close=c,
            ema60=ema60,
            ma20=ma20,
            std20=std20,
            atr14=atr14,
            z_score=z,
            side="LONG",
            sl_pct=sl_pct,
            sl_price=c * (1.0 - sl_pct),
            tp_price=ma20,
            note=f"顺势回调做多：close>{ema60:.4g}, Z={z:.2f}<=-{Z_THRESHOLD}, SL={sl_pct*100:.2f}%",
        )

    if c < ema60 and z >= Z_THRESHOLD and ma20 < c:
        return SignalEval(
            symbol=symbol,
            bar_open_ms=last.open_time_ms,
            bar_close_ms=last.close_time_ms,
            close=c,
            ema60=ema60,
            ma20=ma20,
            std20=std20,
            atr14=atr14,
            z_score=z,
            side="SHORT",
            sl_pct=sl_pct,
            sl_price=c * (1.0 + sl_pct),
            tp_price=ma20,
            note=f"顺势反抽做空：close<{ema60:.4g}, Z={z:+.2f}>=+{Z_THRESHOLD}, SL={sl_pct*100:.2f}%",
        )

    trend_txt = "多头趋势" if c > ema60 else "空头趋势"
    return SignalEval(
        symbol=symbol,
        bar_open_ms=last.open_time_ms,
        bar_close_ms=last.close_time_ms,
        close=c,
        ema60=ema60,
        ma20=ma20,
        std20=std20,
        atr14=atr14,
        z_score=z,
        side=None,
        sl_pct=sl_pct,
        sl_price=None,
        tp_price=None,
        note=f"无信号（{trend_txt}, Z={z:+.2f}）",
    )


def round_price(price: float, tick_size: Decimal) -> Decimal:
    p = Decimal(str(price))
    return (p / tick_size).to_integral_value(rounding=ROUND_DOWN) * tick_size


def compute_order_quantity(
    entry_price: float,
    sl_pct: float,
    risk_usd: float,
    max_notional_usd: float,
    filt: SymbolFilter,
) -> tuple[Decimal | None, float, str]:
    """按固定风险预算 R / sl_pct 计算合规下单数量，校验 stepSize 与 minNotional。"""
    if entry_price <= 0 or sl_pct <= 0:
        return None, 0.0, "价格或止损幅度无效"

    raw_notional = min(max_notional_usd, risk_usd / sl_pct)
    raw_qty = Decimal(str(raw_notional / entry_price))
    qty = (raw_qty / filt.step_size).to_integral_value(rounding=ROUND_DOWN) * filt.step_size
    actual_notional = float(qty) * entry_price

    if qty <= 0 or qty < filt.min_qty:
        return None, 0.0, f"计算数量 {qty} 低于最小步长/数量 {filt.min_qty}"
    if actual_notional < filt.min_notional:
        return None, actual_notional, f"实际名义价值 {actual_notional:.2f}U 低于交易所最小额 {filt.min_notional:.2f}U"
    return qty.normalize(), actual_notional, "OK"
