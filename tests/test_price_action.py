import pytest

from zec_replay.demo import from_closes
from zec_replay.price_action import Direction, describe_price_action


@pytest.mark.parametrize(("step", "direction", "fast"), [
    (0.25, Direction.UP, False),
    (-0.25, Direction.DOWN, False),
    (4, Direction.UP, True),
    (-4, Direction.DOWN, True),
])
def test_describes_direction_and_pace_over_the_whole_window(step, direction, fast):
    candles = from_closes(400 + step * index for index in range(72))
    description = describe_price_action(candles)
    assert description.direction == direction
    assert not description.repeated_range
    (leg,) = description.legs
    assert leg.fast == fast
    assert description.highest.high == max(candle.high for candle in candles)
    assert description.lowest.low == min(candle.low for candle in candles)


def test_similar_highs_and_lows_across_multiple_cycles_form_a_range():
    candles = from_closes((100, 101, 104, 107, 109, 105, 101, 99) * 9)
    description = describe_price_action(candles)
    assert description.direction == Direction.RANGE
    assert description.repeated_range


def test_one_recovery_can_have_flat_endpoints_without_repeated_range_edges():
    closes = (100,) * 24 + tuple(range(99, 87, -1)) + tuple(range(89, 101)) + (100,) * 24
    description = describe_price_action(from_closes(closes))
    assert description.direction == Direction.RANGE
    assert not description.repeated_range
    assert [leg.rising for leg in description.legs] == [False, True]


def test_single_candle_supplies_extremes_without_a_window_direction():
    (candle,) = from_closes((100,))
    description = describe_price_action((candle,))
    assert description.direction is None
    assert description.highest == description.lowest == candle
