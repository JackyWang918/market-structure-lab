"""1h 山寨破位纯空核心指标与纯函数决策逻辑（零 IO，严格无未来函数）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Bar1h:
    open_time_ms: int
    close_time_ms: int
    open: float
    high: float
    low: float
    close: float
    quote_volume: float
    taker_buy_quote_volume: float


@dataclass(frozen=True)
class ShortSignal:
    symbol: str
    vol_rank: int
    bar_open_ms: int
    close_price: float
    donchian_low: float
    atr14: float
    vol_ratio: float
    tbr: float
    ema60_4h: float
    close_4h: float


def compute_ema(values: list[float], span: int) -> float | None:
    """标准指数移动平均（与 pandas ewm(span=span, adjust=False).mean() 完全一致）。"""
    if len(values) < span or span <= 0:
        return None
    alpha = 2.0 / (span + 1.0)
    ema = values[0]
    for v in values[1:]:
        ema = alpha * v + (1.0 - alpha) * ema
    return ema


def compute_atr14(bars: list[Bar1h], period: int = 14) -> float | None:
    """最近 period 根已收盘 1h K 线的简单平均真实波幅（与回测 _atr14 口径完全一致）。"""
    if len(bars) < period + 1:
        return None
    trs: list[float] = []
    sub = bars[-(period + 1) :]
    for prev, cur in zip(sub[:-1], sub[1:]):
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev.close),
            abs(cur.low - prev.close),
        )
        trs.append(tr)
    return sum(trs) / len(trs) if trs else None


def evaluate_short_signal(
    *,
    symbol: str,
    vol_rank: int,
    closed_1h: list[Bar1h],
    closed_4h_closes: list[float],
    donchian_len: int = 48,
    vol_mult: float = 1.5,
    tbr_max_short: float = 0.44,
    ema_4h_span: int = 60,
) -> ShortSignal | None:
    """评估单币种最新一根已收盘 1h K 线是否满足山寨破位纯空条件。

    条件（全部严格基于已收盘 K 线，零未来函数）：
      1. 4h 顺势空头：最近一根已收盘 4h close < 4h EMA60；
      2. 破位通道下沿：当前已收盘 1h close < 前 donchian_len 根已收盘 1h low 的最小值；
      3. 放量确认：当前 1h 成交额 >= vol_mult * 前 24 根已收盘 1h 成交额均值；
      4. 主动砸盘失衡：当前 1h taker_buy_quote_volume / quote_volume <= tbr_max_short。
    """
    need_1h = max(donchian_len + 1, 25, 15)
    if len(closed_1h) < need_1h or len(closed_4h_closes) < ema_4h_span:
        return None

    ema60_4h = compute_ema(closed_4h_closes, ema_4h_span)
    close_4h = closed_4h_closes[-1]
    if ema60_4h is None or not (close_4h < ema60_4h):
        return None

    cur = closed_1h[-1]
    prev_donch = closed_1h[-(donchian_len + 1) : -1]
    donch_low = min(b.low for b in prev_donch)
    if not (cur.close < donch_low):
        return None

    prev_24 = closed_1h[-25:-1]
    qv_mean = sum(b.quote_volume for b in prev_24) / len(prev_24)
    if qv_mean <= 0 or cur.quote_volume <= 0:
        return None
    vol_ratio = cur.quote_volume / qv_mean
    if vol_ratio < vol_mult:
        return None

    tbr = cur.taker_buy_quote_volume / cur.quote_volume
    if tbr > tbr_max_short:
        return None

    atr14 = compute_atr14(closed_1h, period=14)
    if atr14 is None or atr14 <= 0:
        return None

    return ShortSignal(
        symbol=symbol,
        vol_rank=vol_rank,
        bar_open_ms=cur.open_time_ms,
        close_price=cur.close,
        donchian_low=donch_low,
        atr14=atr14,
        vol_ratio=vol_ratio,
        tbr=tbr,
        ema60_4h=ema60_4h,
        close_4h=close_4h,
    )


def select_entries(
    signals: list[ShortSignal],
    *,
    active_symbols: set[str],
    max_slots: int,
    same_bar_max_entries: int,
) -> list[ShortSignal]:
    """按放量倍数降序选取本小时可新开空单，遵守总槽位上限与同小时防拥挤上限。"""
    free_slots = max(0, max_slots - len(active_symbols))
    cap = min(free_slots, max(0, same_bar_max_entries))
    if cap <= 0:
        return []
    eligible = [s for s in signals if s.symbol not in active_symbols]
    eligible.sort(key=lambda s: s.vol_ratio, reverse=True)
    return eligible[:cap]


def compute_initial_short_stop(entry_price: float, atr14: float, sl_atr: float) -> float:
    return entry_price + sl_atr * atr14


def update_short_trailing_stop(
    *,
    current_stop: float,
    lowest_price: float,
    new_low: float,
    atr14: float,
    trail_atr: float,
) -> tuple[float, float]:
    """更新空单最低价与移动止损（止损只下移、不上移）。返回 (new_stop, new_lowest)。"""
    if new_low <= 0:
        return current_stop, lowest_price
    updated_low = min(lowest_price, new_low) if lowest_price > 0 else new_low
    candidate_stop = updated_low + trail_atr * atr14
    return min(current_stop, candidate_stop), updated_low


def is_short_stop_hit(price: float, stop_price: float) -> bool:
    return price > 0 and stop_price > 0 and price >= stop_price


def calc_short_unrealized_pnl(entry_price: float, mark_price: float, qty: float) -> float:
    return (entry_price - mark_price) * qty
