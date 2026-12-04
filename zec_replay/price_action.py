from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from statistics import median

from .config import (
    FAST_LEG_BARS, FAST_LEG_MULTIPLIER, LEG_REVERSAL_FRACTION, RANGE_EDGE_FRACTION,
    WINDOW_DRIFT_FRACTION,
)
from .data import Candle


class Direction(StrEnum):
    UP = "整体向上"
    DOWN = "整体向下"
    RANGE = "来回震荡"


@dataclass(frozen=True)
class Leg:
    rising: bool
    fast: bool
    distance: float


@dataclass(frozen=True)
class WindowDescription:
    direction: Direction | None
    highest: Candle
    lowest: Candle
    legs: tuple[Leg, ...]
    repeated_range: bool
    tail_move: float = 0.0


def repeats_range(closes: Sequence[float], low: float, high: float) -> bool:
    if low == high:
        return False
    band = (high - low) * RANGE_EDGE_FRACTION
    last_edge = 0
    visits = {1: 0, -1: 0}
    for close in closes:
        edge = 1 if close >= high - band else -1 if close <= low + band else 0
        if edge and edge != last_edge:
            visits[edge] += 1
            last_edge = edge
    return min(visits.values()) >= 2


def turning_indexes(closes: Sequence[float], reversal: float) -> list[int]:
    """Retain turns large enough to describe the visible path."""
    if reversal == 0:
        return []
    turns = []
    lowest = highest = extreme = 0
    direction = 0
    for index, close in enumerate(closes[1:], start=1):
        if direction == 0:
            if close <= closes[lowest]:
                lowest = index
            if close >= closes[highest]:
                highest = index
            if close - closes[lowest] >= reversal:
                turns.append(lowest)
                direction, extreme = 1, index
            elif closes[highest] - close >= reversal:
                turns.append(highest)
                direction, extreme = -1, index
            continue

        move = (close - closes[extreme]) * direction
        if move >= 0:
            extreme = index
        elif move <= -reversal:
            turns.append(extreme)
            direction, extreme = -direction, index

    if turns:
        turns.append(extreme)
    return turns


def describe_leg(closes: Sequence[float], start: int, end: int, typical_range: float) -> Leg:
    change = closes[end] - closes[start]
    sign = 1 if change > 0 else -1
    span = min(FAST_LEG_BARS, end - start)
    largest_push = max((closes[i + span] - closes[i]) * sign for i in range(start, end - span + 1))
    pace_threshold = FAST_LEG_MULTIPLIER * typical_range
    sustained_fast = abs(change) * span / (end - start) >= pace_threshold
    concentrated_push = largest_push >= max(pace_threshold, abs(change) * 0.40)
    fast = sustained_fast or concentrated_push
    return Leg(change > 0, fast, abs(change))


def describe_price_action(candles: Sequence[Candle]) -> WindowDescription:
    """Describe only the candles being drawn in the current replay window."""
    highest = max(candles, key=lambda candle: candle.high)
    lowest = min(candles, key=lambda candle: candle.low)
    if len(candles) == 1:
        return WindowDescription(None, highest, lowest, (), False)

    closes = [candle.close for candle in candles]
    low, high = min(closes), max(closes)
    repeated = repeats_range(closes, low, high)
    typical_range = median(candle.high - candle.low for candle in candles)
    edge_size = max(1, len(candles) // 8)
    drift = median(closes[-edge_size:]) - median(closes[:edge_size])
    drift_fraction = RANGE_EDGE_FRACTION if repeated else WINDOW_DRIFT_FRACTION
    tolerance = max(typical_range * 0.75, (highest.high - lowest.low) * drift_fraction)
    if drift > tolerance:
        direction = Direction.UP
    elif drift < -tolerance:
        direction = Direction.DOWN
    else:
        direction = Direction.RANGE

    reversal = max((high - low) * LEG_REVERSAL_FRACTION, typical_range)
    turns = turning_indexes(closes, reversal)
    legs = tuple(describe_leg(closes, start, end, typical_range) for start, end in zip(turns, turns[1:]))
    tail_move = closes[-1] - closes[turns[-1]] if turns else 0.0
    return WindowDescription(direction, highest, lowest, legs, repeated,
                             tail_move if abs(tail_move) >= typical_range else 0.0)
