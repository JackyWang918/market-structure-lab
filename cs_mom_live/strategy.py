"""方向 2（截面动量轮动）纯策略决策模块（无 I/O，便于单测）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CoinCandidate:
    symbol: str
    vol_rank: int          # 30d 成交额排名（1-indexed）
    vol_30d_usd: float
    mom_14d: float         # 14 天收益率
    mark_price: float
    last_funding_rate: float
    in_entry_pool: bool = True  # False 表示仅在出池缓冲带内（允许继续持有，禁止新开/反手）


@dataclass(frozen=True)
class RebalanceDecision:
    target_longs: tuple[str, ...]
    target_shorts: tuple[str, ...]
    to_close: tuple[tuple[str, str, str], ...]   # (symbol, old_side, reason)
    to_open: tuple[tuple[str, str], ...]         # (symbol, new_side)
    to_hold: tuple[tuple[str, str], ...]         # (symbol, side)
    skipped_funding_shorts: tuple[str, ...]
    skipped_overheat_longs: tuple[str, ...] = ()


def select_rebalance_actions(
    candidates: list[CoinCandidate],
    active_positions: dict[str, str],  # symbol -> "LONG" | "SHORT"
    k_legs: int = 5,
    rank_buffer: int = 5,
    short_min_funding_8h: float = -0.001,
    max_long_entry_mom_14d: float | None = None,
) -> RebalanceDecision:
    """按 14d 收益率截面排序 + 排名缓冲带 + 新多过热过滤 + 空头负资费屏蔽生成调仓指令。"""
    entry_candidates = [c for c in candidates if c.in_entry_pool]
    if len(entry_candidates) < 2 * k_legs:
        to_close = tuple((sym, side, "INSUFFICIENT_POOL") for sym, side in sorted(active_positions.items()))
        return RebalanceDecision((), (), to_close, (), (), (), ())

    desc = sorted(candidates, key=lambda c: c.mom_14d, reverse=True)
    asc = list(reversed(desc))
    cand_map = {c.symbol: c for c in candidates}

    keep_cut = k_legs + rank_buffer
    top_keep = {c.symbol for c in desc[:keep_cut]}
    bot_keep = {c.symbol for c in asc[:keep_cut]}

    prev_longs = [s for s, sd in active_positions.items() if sd == "LONG"]
    prev_shorts = [s for s, sd in active_positions.items() if sd == "SHORT"]

    # 1. 多头：先保留仍在缓冲带内的老仓（含 30d 出池缓冲带内老仓，老仓不受新开过热上限约束），再按最新 14d 涨幅从入池标的中补齐
    skipped_overheat: list[str] = []
    overheat_cap = (
        max_long_entry_mom_14d
        if (max_long_entry_mom_14d is not None and max_long_entry_mom_14d > 0)
        else None
    )
    new_longs: list[str] = [s for s in prev_longs if s in top_keep][:k_legs]
    for c in desc:
        if len(new_longs) >= k_legs:
            break
        if c.in_entry_pool and c.symbol not in new_longs:
            if overheat_cap is not None and c.mom_14d > overheat_cap:
                if c.symbol not in skipped_overheat:
                    skipped_overheat.append(c.symbol)
                continue
            new_longs.append(c.symbol)

    # 2. 空头：屏蔽极端负资费（<= short_min_funding_8h），先保留老仓再从入池标的由弱到强补齐
    skipped_funding: list[str] = []

    def _short_ok(sym: str) -> bool:
        c = cand_map.get(sym)
        if c is None:
            return False
        if c.last_funding_rate <= short_min_funding_8h:
            if sym not in skipped_funding:
                skipped_funding.append(sym)
            return False
        return True

    new_shorts: list[str] = [
        s for s in prev_shorts if s in bot_keep and s not in new_longs and _short_ok(s)
    ][:k_legs]
    for c in asc:
        if len(new_shorts) >= k_legs:
            break
        if c.in_entry_pool and c.symbol not in new_shorts and c.symbol not in new_longs and _short_ok(c.symbol):
            new_shorts.append(c.symbol)

    target_map: dict[str, str] = {s: "LONG" for s in new_longs}
    for s in new_shorts:
        target_map[s] = "SHORT"

    to_close: list[tuple[str, str, str]] = []
    to_hold: list[tuple[str, str]] = []
    to_open: list[tuple[str, str]] = []

    for sym, old_side in sorted(active_positions.items()):
        new_side = target_map.get(sym)
        if new_side == old_side:
            to_hold.append((sym, old_side))
        else:
            if sym not in cand_map:
                reason = "POOL_EXIT"
            elif old_side == "SHORT" and sym in skipped_funding:
                reason = "FUNDING_SHIELD"
            elif new_side is not None and new_side != old_side:
                reason = "SIDE_FLIP"
            else:
                reason = "RANK_DROP"
            to_close.append((sym, old_side, reason))

    for sym, new_side in target_map.items():
        if active_positions.get(sym) != new_side:
            to_open.append((sym, new_side))

    return RebalanceDecision(
        target_longs=tuple(new_longs),
        target_shorts=tuple(new_shorts),
        to_close=tuple(to_close),
        to_open=tuple(to_open),
        to_hold=tuple(to_hold),
        skipped_funding_shorts=tuple(skipped_funding),
        skipped_overheat_longs=tuple(skipped_overheat),
    )


def compute_long_trim_qty(
    side: str,
    current_qty: float,
    mark_price: float,
    base_notional_usd: float,
    trigger_mult: float,
) -> float:
    """当多头持仓当前市值 >= base_notional_usd * trigger_mult 时，返回需平掉的超额数量（留 base_notional_usd 底仓）。"""
    if side != "LONG" or trigger_mult <= 1.0 or base_notional_usd <= 0 or mark_price <= 0 or current_qty <= 0:
        return 0.0
    current_notional = current_qty * mark_price
    if current_notional < base_notional_usd * trigger_mult:
        return 0.0
    target_qty = base_notional_usd / mark_price
    return max(0.0, current_qty - target_qty)


def compute_stop_price(side: str, entry_price: float, leg_stop_pct: float) -> float:
    if side == "LONG":
        return entry_price * (1.0 - leg_stop_pct)
    return entry_price * (1.0 + leg_stop_pct)


def is_stop_triggered(side: str, mark_price: float, stop_price: float) -> bool:
    if side == "LONG":
        return mark_price <= stop_price
    return mark_price >= stop_price


def calc_unrealized_pnl(side: str, entry_price: float, mark_price: float, qty: float) -> float:
    if side == "LONG":
        return (mark_price - entry_price) * qty
    return (entry_price - mark_price) * qty
