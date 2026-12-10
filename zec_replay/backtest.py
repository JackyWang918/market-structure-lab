from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from datetime import datetime
from statistics import median

from .data import Candle, completed_daily_window, replay_window
from .deepseek import Position, rebound_comparison, selloff_comparison
from .price_action import Direction, describe_price_action

INITIAL_EQUITY = 3000.0
TAKER_RATE = 0.0005
NORMAL_QUANTITY = 1.0
LIGHT_QUANTITY = 1.0 / 3.0
BOX_BARS = 8
PRIOR_HIGH_BARS = 24
RETEST_BARS = 4
RECOVERY_FRACTION = 0.7


@dataclass(frozen=True)
class Setup:
    position: Position
    quantity: float
    reason: str
    invalidation: float


@dataclass(frozen=True)
class Box:
    low: float
    high: float
    prior_high: float
    typical_range: float


@dataclass(frozen=True)
class Holding:
    setup: Setup
    opened: datetime
    price: float
    entry_fee: float

    def gross_profit(self, mark: float) -> float:
        direction = 1 if self.setup.position == Position.LONG else -1
        return direction * (mark - self.price) * self.setup.quantity


@dataclass(frozen=True)
class Order:
    reason: str
    entry: Setup | None = None


@dataclass(frozen=True)
class Trade:
    entry: Holding
    closed: datetime
    exit_price: float
    reason: str
    exit_fee: float

    @property
    def net(self) -> float:
        return self.entry.gross_profit(self.exit_price) - self.entry.entry_fee - self.exit_fee


@dataclass(frozen=True)
class Backtest:
    equity: tuple[tuple[datetime, float], ...]
    trades: tuple[Trade, ...]
    fees: float
    drawdown: float
    drawdown_pct: float
    holding: Holding | None
    unrealized: float
    pending: Order | None
    insufficient_margin: int

    @property
    def net(self) -> float:
        return self.equity[-1][1] - INITIAL_EQUITY


def local_box(history: tuple[Candle, ...]) -> Box | None:
    if len(history) < BOX_BARS + PRIOR_HIGH_BARS:
        return None
    base = history[-BOX_BARS:]
    typical = median(bar.high - bar.low for bar in history[-BOX_BARS - 12:-BOX_BARS])
    closes = [bar.close for bar in base]
    if typical <= 0 or max(closes) - min(closes) > 2.5 * typical or abs(closes[-1] - closes[0]) > typical:
        return None
    return Box(
        min(bar.low for bar in base), max(bar.high for bar in base),
        max(bar.high for bar in history[-BOX_BARS - PRIOR_HIGH_BARS:-BOX_BARS]), typical,
    )


def breaks_down(box: Box, previous: Candle, current: Candle) -> bool:
    return (
        box.high < box.prior_high
        and current.close < box.low
        and previous.close - current.close >= 0.75 * box.typical_range
    )


def rebound_setup(window: tuple[Candle, ...]) -> Setup | None:
    comparison = rebound_comparison(window)
    recent = comparison["最近两根各自收盘变动"]
    if all(move > 0 for move in recent):
        for count in (7, 8):
            preceding = comparison[f"反弹前{count}根"]
            decline = -preceding["收盘净变动"]
            typical = preceding["单根收盘绝对变动中位数"]
            if decline > 0 and sum(recent) >= max(RECOVERY_FRACTION * decline, 2 * typical):
                low = min(bar.low for bar in window[-3:])
                return Setup(Position.LONG, LIGHT_QUANTITY, "两根强反弹", low)

    decline, typical = selloff_comparison(window)
    previous = [bar.close for bar in window[-25:-1]]
    extended_drop = previous[-3] > previous[-2] > previous[-1] and max(previous) - previous[-1] >= 3 * typical
    if decline > 0 and (decline >= 2 * typical or extended_drop) and (
        recent[-1] >= max(2 * typical, RECOVERY_FRACTION * decline)
    ):
        low = min(bar.low for bar in window[-5:])
        return Setup(Position.LONG, LIGHT_QUANTITY, "急跌后急反抽", low)
    return None


def find_entry(window: tuple[Candle, ...], daily: Direction | None) -> Setup | None:
    if len(window) < 13:
        return None
    previous, current = window[-2:]
    long_qty = LIGHT_QUANTITY if daily == Direction.DOWN else NORMAL_QUANTITY
    short_qty = LIGHT_QUANTITY if daily == Direction.UP else NORMAL_QUANTITY
    box = local_box(window[:-1])
    if box and breaks_down(box, previous, current):
        return Setup(Position.SHORT, short_qty, "横盘收破下沿", box.low)
    box = local_box(window[:-2])
    if box and breaks_down(box, window[-3], current) and current.close < previous.close:
        return Setup(Position.SHORT, short_qty, "横盘收破下沿", box.low)

    rebound = rebound_setup(window)
    if rebound:
        return rebound

    for age in range(1, RETEST_BARS + 1):
        breakout_index = len(window) - 1 - age
        box = local_box(window[:breakout_index])
        if box is None:
            continue
        breakout = window[breakout_index]
        after = window[breakout_index + 1:]
        if (breakout.close > box.high and current.close > max(box.high, previous.close)
                and box.low < min(bar.low for bar in after) < breakout.close):
            return Setup(Position.LONG, long_qty, "突破后回撤守位", box.low)
        if (breaks_down(box, window[breakout_index - 1], breakout)
                and all(bar.close < box.low for bar in after)
                and max(bar.high for bar in after) >= box.low - 0.5 * box.typical_range
                and current.close < previous.close):
            return Setup(Position.SHORT, short_qty, "破位后反抽受阻", box.low)
    return None


def exit_reason(holding: Holding, window: tuple[Candle, ...], entry: Setup | None) -> str | None:
    current = window[-1]
    side = 1 if holding.setup.position == Position.LONG else -1
    if side * (current.close - holding.setup.invalidation) < 0:
        return "收盘越过入场失效位"
    if side == -1 and entry and entry.reason in {"两根强反弹", "急跌后急反抽"}:
        return "下跌后强反弹"

    held_bars = [bar for bar in window if bar.open_time >= holding.opened]
    if len(held_bars) < 2:
        return None
    # The first change starts at the fill price. Later changes use prior closes.
    moves = [side * (right - left) for left, right in zip(
        [holding.price, *(bar.close for bar in held_bars[:-1])], (bar.close for bar in held_bars),
    )]
    typical = median(bar.high - bar.low for bar in window[-13:-1])
    if all(move < 0 for move in moves[-2:]) and sum(moves[-2:]) <= -typical:
        return "连续两根反向收盘，原走势转弱"
    if len(held_bars) >= 6:
        latest = [bar.close for bar in held_bars[-6:]]
        if max(latest) - min(latest) <= typical and abs(latest[-1] - latest[0]) <= typical / 2:
            return "持仓后转入窄幅横盘"
    return None


def run_backtest(candles: tuple[Candle, ...], start: datetime, end: datetime) -> Backtest:
    first = bisect_left(candles, start, key=lambda bar: bar.close_time)
    stop = bisect_right(candles, end, key=lambda bar: bar.close_time)
    if start > end or first >= stop:
        raise ValueError("所选时段内没有已收盘 K 线。")

    cash = peak = INITIAL_EQUITY
    fees = drawdown = drawdown_pct = unrealized = 0.0
    holding = pending = None
    rejected = 0
    equity = []
    trades = []
    for index in range(first, stop):
        current = candles[index]
        if pending:
            if holding:
                fee = current.open * holding.setup.quantity * TAKER_RATE
                cash += holding.gross_profit(current.open) - fee
                fees += fee
                trades.append(Trade(holding, current.open_time, current.open, pending.reason, fee))
                holding = None
            if entry := pending.entry:
                notional = current.open * entry.quantity
                fee = notional * TAKER_RATE
                if cash >= notional + fee:
                    cash -= fee
                    fees += fee
                    holding = Holding(entry, current.open_time, current.open, fee)
                else:
                    rejected += 1
            pending = None

        unrealized = holding.gross_profit(current.close) if holding else 0.0
        balance = cash + unrealized
        equity.append((current.close_time, balance))
        peak = max(peak, balance)
        drawdown = max(drawdown, peak - balance)
        drawdown_pct = max(drawdown_pct, (peak - balance) / peak * 100)

        window = replay_window(candles, index)
        daily = completed_daily_window(candles, index)
        direction = describe_price_action(daily).direction if daily else None
        signal = find_entry(window, direction)
        if holding:
            if reason := exit_reason(holding, window, signal):
                reverse = replace(signal, quantity=LIGHT_QUANTITY) if signal and signal.position != holding.setup.position else None
                pending = Order(reason, reverse)
        elif signal:
            pending = Order(signal.reason, signal)
    return Backtest(tuple(equity), tuple(trades), fees, drawdown, drawdown_pct, holding, unrealized, pending, rejected)
