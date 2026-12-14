from datetime import UTC, datetime, timedelta

import pytest

from research.compare_short_entries import Entry, Signal, choose_entry, net_return, signals
from zec_replay.data import Candle


def candles(*prices):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return tuple(Candle(start + timedelta(hours=i), start + timedelta(hours=i + 1), *row, 100)
                 for i, row in enumerate(prices))


def test_confirmed_retest_enters_after_confirmation_and_limit_can_fill_during_it():
    bars = candles((102, 103, 97, 98), (98, 101, 96, 97), (96, 99, 93, 95))
    event = Signal(0, 100, True, True, .5, 2)
    assert choose_entry(bars, event, "break", 1) == Entry(1, 98)
    assert choose_entry(bars, event, "limit", 1) == Entry(1, 100, limit=True)
    assert choose_entry(bars, event, "confirmed", 1) == Entry(2, 96)


def test_reclaim_cancels_confirmation_and_exits_a_filled_limit_at_following_open():
    bars = candles((102, 103, 97, 98), (98, 103, 98, 102), (103, 104, 97, 98), (98, 99, 95, 95))
    event = Signal(0, 100, True, True, .5, 2)
    assert choose_entry(bars, event, "confirmed", 2) is None
    limit = choose_entry(bars, event, "limit", 2)
    assert net_return(bars, event, limit, 2, fee_bp=0, slippage_bp=0) == pytest.approx(-300)
    assert net_return(bars, event, limit, 2, reclaim_exit=False, fee_bp=0, slippage_bp=0) == pytest.approx(200)
    assert net_return(bars, event, limit, 2, fee_bp=5, slippage_bp=2) < -300


def test_equal_high_can_confirm_a_retest_without_assuming_a_limit_fill():
    bars = candles((102, 103, 97, 98), (98, 100, 95, 96), (96, 98, 90, 94))
    event = Signal(0, 100, True, True, .5, 2)
    assert choose_entry(bars, event, "limit", 1) is None
    assert choose_entry(bars, event, "confirmed", 1) == Entry(2, 96)


def test_only_first_break_in_a_run_is_selected_without_future_input():
    normal = (103, 105, 100, 103)
    original = candles(*([normal] * 24), (103, 104, 97, 98), (98, 99, 94, 95), *([normal] * 29))
    changed = candles(*([normal] * 24), (103, 104, 97, 98), *([(94, 95, 89, 90)] * 30))
    first, = signals(original, cooldown=0)
    assert first.index == 24
    assert first.support == 100
    assert first.retention == pytest.approx(2 / 3)
    assert signals(changed, cooldown=0)[0] == first
