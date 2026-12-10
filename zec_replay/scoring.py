from collections.abc import Sequence
from dataclasses import dataclass
from statistics import mean

from .config import BREAKOUT_LOOKBACK_BARS
from .data import Candle, replay_window
from .evidence import check_reference_range


EMA_PERIODS = (7, 25, 99)
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9
WILDER_PERIOD = 14
VOLUME_PERIOD = 20
PIVOT_RADIUS = 2
PIVOT_BUFFER_ATR = 0.10
BREAKOUT_BUFFER_ATR = 0.25
MACD_BUFFER_ATR = 0.02
RSI_BULL, RSI_BEAR = 55, 45
VOLUME_HIGH, VOLUME_LOW = 1.5, 0.7
DIRECTION_THRESHOLD = 2


@dataclass(frozen=True)
class ScoreItem:
    label: str
    reading: str
    explanation: str
    points: int | None = None


@dataclass(frozen=True)
class DirectionScore:
    points: int | None
    max_points: int
    items: tuple[ScoreItem, ...]

    @property
    def direction(self) -> str:
        if self.points is None:
            return "历史不足"
        if self.points >= DIRECTION_THRESHOLD:
            return "看多"
        if self.points <= -DIRECTION_THRESHOLD:
            return "看空"
        return "无方向"


def smoothed(values: Sequence[float], period: int, weight: float) -> list[float]:
    if len(values) < period:
        return []
    result = [mean(values[:period])]
    for value in values[period:]:
        previous = result[-1]
        result.append(previous + weight * (value - previous))
    return result


def ema(values: Sequence[float], period: int) -> list[float]:
    return smoothed(values, period, 2 / (period + 1))


def macd(closes: list[float]) -> tuple[float, float] | None:
    fast = ema(closes, MACD_FAST)
    slow = ema(closes, MACD_SLOW)
    line = [a - b for a, b in zip(fast[MACD_SLOW - MACD_FAST:], slow)]
    signal = ema(line, MACD_SIGNAL)
    return (line[-1], line[-1] - signal[-1]) if signal else None


def rsi(closes: list[float]) -> float | None:
    changes = [current - previous for previous, current in zip(closes, closes[1:])]
    gains = smoothed([max(change, 0) for change in changes], WILDER_PERIOD, 1 / WILDER_PERIOD)
    losses = smoothed([max(-change, 0) for change in changes], WILDER_PERIOD, 1 / WILDER_PERIOD)
    if not gains:
        return None
    total = gains[-1] + losses[-1]
    return 100 * gains[-1] / total if total else 50.0


def trend_item(closes: list[float]) -> ScoreItem:
    label = "EMA7 / EMA25 / EMA99"
    averages = []
    for period in EMA_PERIODS:
        series = ema(closes, period)
        averages.append(series[-1] if series else None)
    values = " / ".join(f"{average:.6g}" if average is not None else "—" for average in averages)
    fast, middle, slow = averages
    if fast is None or middle is None or slow is None:
        return ScoreItem(label, values, "完整排列需要至少 99 根收盘 K 线")
    if fast > middle > slow and closes[-1] >= middle:
        return ScoreItem(label, values, "多头排列，收盘在 EMA25 或其上方", 2)
    if fast < middle < slow and closes[-1] <= middle:
        return ScoreItem(label, values, "空头排列，收盘在 EMA25 或其下方", -2)
    return ScoreItem(label, values, "均线排列与收盘位置没有形成同向趋势", 0)


def macd_item(closes: list[float], atr: float | None) -> ScoreItem:
    label = "MACD (12,26,9)"
    reading = macd(closes)
    if reading is None or atr is None:
        return ScoreItem(label, "—", "需要至少 34 根收盘 K 线")
    line, histogram = reading
    buffer = MACD_BUFFER_ATR * atr
    if line > 0 and histogram > buffer:
        points, explanation = 1, "DIF 与柱值同为正，柱值超过缓冲"
    elif line < 0 and histogram < -buffer:
        points, explanation = -1, "DIF 与柱值同为负，柱值绝对值超过缓冲"
    else:
        points, explanation = 0, "DIF 与柱值方向不一致，或柱值落在缓冲内"
    explanation += f" · 缓冲 {buffer:.5g}"
    return ScoreItem(label, f"DIF {line:.5g} · 柱值 {histogram:+.5g}", explanation, points)


def rsi_item(closes: list[float]) -> ScoreItem:
    value = rsi(closes)
    if value is None:
        return ScoreItem("RSI (14)", "—", "需要至少 15 根收盘 K 线")
    points = 1 if value >= RSI_BULL else -1 if value <= RSI_BEAR else 0
    return ScoreItem("RSI (14)", f"{value:.1f}", "≥55 偏多 · ≤45 偏空 · 中间为中性", points)


def volume_item(history: Sequence[Candle]) -> ScoreItem:
    if len(history) <= VOLUME_PERIOD:
        return ScoreItem("VOL", "—", "需要当前及此前 20 根收盘 K 线")
    baseline = mean(bar.volume for bar in history[-VOLUME_PERIOD - 1:-1])
    if baseline == 0:
        return ScoreItem("VOL", "—", "此前 20 根均量为 0")
    ratio = history[-1].volume / baseline
    activity = "放量" if ratio >= VOLUME_HIGH else "缩量" if ratio <= VOLUME_LOW else "常态"
    return ScoreItem("VOL", f"{ratio:.2f}× · {activity}", "当前成交量 ÷ 前 20 根均量，仅显示参与度")


def score_indicators(history: Sequence[Candle], atr: float | None) -> DirectionScore:
    closes = [bar.close for bar in history]
    directional = (trend_item(closes), macd_item(closes, atr), rsi_item(closes))
    atr_reading = "—" if atr is None else f"{atr:.6g}"
    if atr is not None and closes[-1] > 0:
        atr_reading += f" · 收盘价的 {atr / closes[-1]:.2%}"
    atr_item = ScoreItem("ATR (14)", atr_reading, "衡量波动，为 MACD 柱值和价格结构设确认缓冲")
    points = None if len(closes) < EMA_PERIODS[-1] else sum(item.points or 0 for item in directional)
    return DirectionScore(points, 4, (*directional, volume_item(history), atr_item))


def swing_prices(window: Sequence[Candle], *, highs: bool) -> list[float]:
    # On a plateau, use the rightmost extreme once its right-hand candles are closed.
    prices = [bar.high if highs else -bar.low for bar in window]
    turns = []
    for index in range(PIVOT_RADIUS, len(prices) - PIVOT_RADIUS):
        value = prices[index]
        if (value >= max(prices[index - PIVOT_RADIUS:index])
                and value > max(prices[index + 1:index + 1 + PIVOT_RADIUS])):
            turns.append(value if highs else -value)
    return turns


def swing_item(window: Sequence[Candle], previous_atr: float) -> ScoreItem:
    highs, lows = swing_prices(window, highs=True), swing_prices(window, highs=False)
    if min(len(highs), len(lows)) < 2:
        return ScoreItem("波段高低点", "已确认的高点或低点不足两个", "波段极值需要左右各两根 K 线", 0)
    high_change, low_change = highs[-1] - highs[-2], lows[-1] - lows[-2]
    buffer = PIVOT_BUFFER_ATR * previous_atr
    if min(high_change, low_change) > buffer:
        description, points = "高点与低点同步抬高", 2
    elif max(high_change, low_change) < -buffer:
        description, points = "高点与低点同步降低", -2
    else:
        description, points = "高低点变化方向不一致，或变动落在缓冲内", 0
    reading = f"高 {highs[-2]:.6g} → {highs[-1]:.6g} · 低 {lows[-2]:.6g} → {lows[-1]:.6g}"
    return ScoreItem("波段高低点", reading, f"{description} · 缓冲 {buffer:.5g}", points)


def breakout_item(window: Sequence[Candle], previous_atr: float) -> ScoreItem:
    label = "前段区间突破"
    reference = window[:-BREAKOUT_LOOKBACK_BARS]
    lower, upper = min(bar.low for bar in reference), max(bar.high for bar in reference)
    close = window[-1].close
    buffer = BREAKOUT_BUFFER_ATR * previous_atr
    reading = f"区间 {lower:.6g}–{upper:.6g} · 收盘 {close:.6g} · 缓冲 {buffer:.5g}"
    if close > upper + buffer:
        return ScoreItem(label, reading, "收盘高于前段上沿，且超过缓冲", 2)
    if close < lower - buffer:
        return ScoreItem(label, reading, "收盘低于前段下沿，且超过缓冲", -2)
    events = check_reference_range(window)
    if any(event.latest_close_outside for event in events):
        explanation = "收盘越过区间边界，幅度落在缓冲内"
    elif any(event.first_close is not None for event in events):
        explanation = "近期曾收盘越界，当前收盘已回到区间"
    elif events:
        explanation = "近期有影线越界，收盘均在区间内"
    else:
        explanation = "近期收盘仍处在参考区间内"
    return ScoreItem(label, reading, explanation, 0)


def score_replay(candles: tuple[Candle, ...], cursor: int) -> tuple[DirectionScore, DirectionScore]:
    """Score the closed candles available at the replay cursor, independent of chart paging."""
    history = candles[:cursor + 1]
    true_ranges = [history[0].high - history[0].low]
    for previous, bar in zip(history, history[1:]):
        true_ranges.append(max(bar.high, previous.close) - min(bar.low, previous.close))
    atrs = smoothed(true_ranges, WILDER_PERIOD, 1 / WILDER_PERIOD)
    indicators = score_indicators(history, atrs[-1] if atrs else None)

    window = replay_window(candles, cursor)
    minimum = 2 * BREAKOUT_LOOKBACK_BARS
    if len(window) < minimum:
        waiting = ScoreItem("结构样本", f"{len(window)} / {minimum} 根", "积累足够的 K 线后再比较前段区间")
        return indicators, DirectionScore(None, 4, (waiting,))
    items = (swing_item(window, atrs[-2]), breakout_item(window, atrs[-2]))
    structure = DirectionScore(sum(item.points or 0 for item in items), 4, items)
    return indicators, structure
