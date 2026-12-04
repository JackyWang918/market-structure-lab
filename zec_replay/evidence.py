from collections.abc import Sequence
from dataclasses import dataclass
from operator import gt, lt

from .config import BREAKOUT_LOOKBACK_BARS
from .data import Candle


@dataclass(frozen=True)
class Breakout:
    upward: bool
    level: float
    reference: Candle
    first_intrabar: Candle
    first_close: Candle | None
    closes_back_inside: int | None
    latest_close_outside: bool


def check_reference_range(candles: Sequence[Candle]) -> tuple[Breakout, ...]:
    """Check the right side against prices from the earlier part of the visible window."""
    recent_count = min(BREAKOUT_LOOKBACK_BARS, len(candles) // 2)
    if not recent_count:
        return ()
    earlier, recent = candles[:-recent_count], candles[-recent_count:]
    upper = max(earlier, key=lambda candle: candle.high)
    lower = min(earlier, key=lambda candle: candle.low)
    breakouts = []
    for upward, reference, level, beyond in ((True, upper, upper.high, gt), (False, lower, lower.low, lt)):
        first_intrabar = next((candle for candle in recent if beyond(candle.high if upward else candle.low, level)), None)
        if first_intrabar is None:
            continue
        close_index = next((i for i, candle in enumerate(recent) if beyond(candle.close, level)), None)
        first_close = None if close_index is None else recent[close_index]
        inside = None if close_index is None else sum(not beyond(candle.close, level) for candle in recent[close_index + 1:])
        breakouts.append(Breakout(upward, level, reference, first_intrabar, first_close, inside,
                                  beyond(recent[-1].close, level)))
    return tuple(breakouts)
