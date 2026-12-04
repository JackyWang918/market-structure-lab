from datetime import UTC, datetime

from .config import BAR_DURATION
from .data import Candle

def from_closes(closes) -> tuple[Candle, ...]:
    start = datetime(2025, 1, 1, tzinfo=UTC)
    candles = []
    for index, close in enumerate(closes):
        open_time = start + index * BAR_DURATION
        opening = close + (0.35 if index % 3 == 2 else -0.35)
        candles.append(Candle(open_time, open_time + BAR_DURATION, opening, close + 1, close - 1,
                              close, 80 + (index % 7) * 12))
    return tuple(candles)


def demo_candles() -> tuple[Candle, ...]:
    closes = (100, 101, 100, 99) * 5 + (102, 104, 106, 105, 109, 112, 111, 108, 105, 105, 102, 101)
    return from_closes(closes)
