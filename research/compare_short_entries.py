"""Offline comparison of short entries after ETH hourly support breaks."""

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from random import Random
from statistics import mean, median

from zec_replay.config import CACHE_PATH, DISPLAY_ZONE
from zec_replay.data import Candle, read_csv
from zec_replay.price_action import Direction, describe_price_action


METHODS = ("break", "limit", "confirmed")


@dataclass(frozen=True)
class Signal:
    index: int
    support: float
    down: bool
    lower_high: bool
    retention: float
    relative_volume: float
    support_tests: int = 0


@dataclass(frozen=True)
class Entry:
    index: int
    price: float
    limit: bool = False


def signals(bars: tuple[Candle, ...], cooldown: int = 24) -> list[Signal]:
    selected = []
    was_breaking = len(bars) >= 24 and bars[23].close < min(bar.low for bar in bars[15:23])
    for i in range(24, len(bars) - 25):
        before, current = bars[i - 8:i], bars[i]
        support = min(bar.low for bar in before)
        breaking = current.close < support
        first_break = breaking and not was_breaking
        was_breaking = breaking
        if not first_break or (selected and i - selected[-1].index <= cooldown):
            continue
        volume = median(bar.volume for bar in bars[i - 20:i])
        tolerance = .25 * median(bar.high - bar.low for bar in before)
        touches = [bar.low <= support + tolerance for bar in before]
        selected.append(Signal(
            i, support,
            describe_price_action(bars[i - 24:i]).direction == Direction.DOWN,
            max(bar.high for bar in before[4:]) < max(bar.high for bar in before[:4]),
            (support - current.close) / (support - current.low),
            current.volume / volume if volume else 0,
            sum(hit and (j == 0 or not touches[j - 1]) for j, hit in enumerate(touches)),
        ))
    return selected


def choose_entry(bars: tuple[Candle, ...], signal: Signal, method: str, wait: int) -> Entry | None:
    i, support = signal.index, signal.support
    if method == "break":
        return Entry(i + 1, bars[i + 1].open)
    if method not in METHODS:
        raise ValueError(f"Unknown entry method: {method}")
    for j in range(i + 1, i + wait + 1):
        bar = bars[j]
        if method == "limit" and bar.high > support:
            # Require a trade through the limit and do not assume price improvement.
            return Entry(j, support, limit=True)
        if bar.close > support:
            return None
        if method == "confirmed" and bar.high >= support and bar.close < support:
            return Entry(j + 1, bars[j + 1].open)
    return None


def net_return(
    bars: tuple[Candle, ...], signal: Signal, entry: Entry, horizon: int, *,
    reclaim_exit: bool = True, fee_bp: float = 5, slippage_bp: float = 2,
) -> float:
    last = signal.index + horizon
    exit_index = last + 1
    if reclaim_exit:
        for j in range(entry.index, last + 1):
            if bars[j].close > signal.support:
                exit_index = j + 1
                break
    sell = entry.price * (1 - slippage_bp / 10_000 if not entry.limit else 1)
    buy = bars[exit_index].open * (1 + slippage_bp / 10_000)
    return (sell - buy - (sell + buy) * fee_bp / 10_000) / entry.price * 10_000


def outcomes(bars, sample, horizon=12, wait=4, reclaim_exit=True, fee_bp=5, slippage_bp=2):
    result = {method: [] for method in METHODS}
    for s in sample:
        for method in METHODS:
            entry = choose_entry(bars, s, method, min(wait, horizon - 1))
            result[method].append(
                net_return(bars, s, entry, horizon, reclaim_exit=reclaim_exit,
                           fee_bp=fee_bp, slippage_bp=slippage_bp) if entry else None
            )
    return result


def difference_interval(bars, sample, left, right, draws=2_000):
    # Resample paired differences by calendar week to retain clustering.
    if not sample:
        return None
    weeks = defaultdict(list)
    for s, a, b in zip(sample, left, right, strict=True):
        week = bars[s.index].close_time.astimezone(DISPLAY_ZONE).isocalendar()[:2]
        weeks[week].append((a or 0) - (b or 0))
    groups = [(sum(values), len(values)) for values in weeks.values()]
    if len(groups) < 2:
        return None
    rng = Random(264)
    estimates = []
    for _ in range(draws):
        picked = rng.choices(groups, k=len(groups))
        estimates.append(sum(group[0] for group in picked) / sum(group[1] for group in picked))
    estimates.sort()
    return estimates[int(draws * .025)], estimates[int(draws * .975)]


def report(bars, sample, name, *, interval=False, **settings):
    if not sample:
        return
    result = outcomes(bars, sample, **settings)
    fields = [name, str(len(sample))]
    for trades in result.values():
        fills = [p for p in trades if p is not None]
        summary = f"{len(fills)} / {sum(fills) / len(sample):+.2f}"
        if fills:
            summary += f" / {mean(fills):+.2f} / {sum(p > 0 for p in fills) / len(fills):.0%}"
        fields.append(summary)
    if interval:
        for method in METHODS[1:]:
            ci = difference_interval(bars, sample, result[method], result["break"])
            fields.append(" / ".join(f"{v:+.2f}" for v in ci) if ci else "-")
    print(" | ".join(fields))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=CACHE_PATH)
    args = parser.parse_args()
    bars = read_csv(args.csv)
    sample = signals(bars)
    down = [s for s in sample if s.down]
    cut = bars[-1].close_time - timedelta(days=90)
    print(f"Hourly bars: {len(bars)} / {bars[0].close_time.astimezone(DISPLAY_ZONE)}"
          f" to {bars[-1].close_time.astimezone(DISPLAY_ZONE)}")
    print(f"CSV SHA-256: {sha256(args.csv.read_bytes()).hexdigest()}")
    print("First close below the prior 8-hour low. Prior trend excludes the signal candle.")
    print("Baseline: 24h between events, 4h to retest, 12h exit or next open after a close above support.")
    print("Costs: 5 bp fee per side plus 2 bp slippage per market fill, no funding.")
    print("Cells: fills / net bp per signal / net bp per fill / fill win rate")
    print("Group | N | Break | Retest limit | Retest confirmed | Limit minus break CI | Confirmed minus break CI")
    for name, subset in (
        ("All", sample), ("Prior 24h down", down),
        ("Prior 24h not down", [s for s in sample if not s.down]),
        ("Down; retained >=50%", [s for s in down if s.retention >= .5]),
        ("Down; retained <50%", [s for s in down if s.retention < .5]),
        ("Down; volume >=1.5x median", [s for s in down if s.relative_volume >= 1.5]),
        ("Down; volume <1.5x median", [s for s in down if s.relative_volume < 1.5]),
        ("Down; earlier range had lower highs", [s for s in down if s.lower_high]),
        ("Down; earlier range had no lower highs", [s for s in down if not s.lower_high]),
        ("Down; two or more separated support tests", [s for s in down if s.support_tests >= 2]),
        ("Down; fewer than two separated support tests", [s for s in down if s.support_tests < 2]),
        ("Down; first period", [s for s in down if bars[s.index].close_time < cut]),
        ("Down; final 90 days", [s for s in down if bars[s.index].close_time >= cut]),
    ):
        report(bars, subset, name, interval=True)
    print("Sensitivity tests (prior 24h down)")
    for name, settings in (
        ("6h exit", {"horizon": 6}), ("24h exit", {"horizon": 24}),
        ("12h fixed time exit", {"reclaim_exit": False}),
        ("2h retest wait", {"wait": 2}), ("6h retest wait", {"wait": 6}),
        ("Double costs", {"fee_bp": 10, "slippage_bp": 4}),
    ):
        report(bars, down, name, **settings)
    for cooldown in (0, 4, 8, 12, 18):
        other = [s for s in signals(bars, cooldown=cooldown) if s.down]
        report(bars, other, f"{cooldown}h event spacing")
        if cooldown in (0, 12):
            for name, subset in (
                ("retained >=50%", [s for s in other if s.retention >= .5]),
                ("retained <50%", [s for s in other if s.retention < .5]),
                ("earlier range had lower highs", [s for s in other if s.lower_high]),
                ("earlier range had no lower highs", [s for s in other if not s.lower_high]),
            ):
                report(bars, subset, f"{cooldown}h event spacing; {name}")
    print("Subsample checks for retained >=50% (prior 24h down; 12h event spacing)")
    retained = [s for s in signals(bars, cooldown=12) if s.down and s.retention >= .5]
    report(bars, retained, "Baseline", interval=True)
    report(bars, [s for s in retained if bars[s.index].close_time >= cut], "Final 90 days", interval=True)
    report(bars, retained, "Double costs", fee_bp=10, slippage_bp=4)
    confirmed = outcomes(bars, retained)["confirmed"]
    best = sorted(range(len(retained)), key=lambda i: confirmed[i] or 0, reverse=True)[:2]
    report(bars, [s for i, s in enumerate(retained) if i not in best], "Exclude two best confirmed events")
    for horizon in (6, 24):
        report(bars, retained, f"{horizon}h exit", horizon=horizon)


if __name__ == "__main__":
    main()
