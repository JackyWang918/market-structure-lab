from dataclasses import replace

import pytest

from zec_replay.demo import from_closes
from zec_replay.scoring import score_replay, swing_prices


@pytest.mark.parametrize(("sign", "direction"), [(1, "看多"), (-1, "看空")])
def test_indicators_and_breakout_score_in_both_directions(sign, direction):
    candles = from_closes(200 + sign * index ** 2 / 100 for index in range(110))
    indicator, structure = score_replay(candles, len(candles) - 1)
    assert [item.points for item in indicator.items] == [2 * sign, sign, sign, None, None]
    assert (indicator.points, indicator.direction) == (4 * sign, direction)
    assert (structure.points, structure.direction) == (2 * sign, direction)


def test_neutral_market_scores_zero_and_short_history_reports_unavailable():
    candles = from_closes([100] * 100)
    indicator, structure = score_replay(candles, 22)
    assert indicator.points is None and structure.points is None
    indicator, structure = score_replay(candles, 97)
    assert (indicator.points, structure.points) == (None, 0)
    indicator, structure = score_replay(candles, 98)
    assert (indicator.points, structure.points) == (0, 0)
    assert indicator.direction == structure.direction == "无方向"
    assert indicator.items[2].reading == "50.0"


def test_trend_averages_seed_at_each_period_and_weight_the_latest_close():
    candles = from_closes((100,) * 99 + (108, 50))
    initial = score_replay(candles, 98)[0].items[0]
    assert initial.reading == "100 / 100 / 100"
    updated = score_replay(candles, 99)[0].items[0]
    assert updated.label == "EMA7 / EMA25 / EMA99"
    assert updated.reading == "102 / 100.615 / 100.16"
    assert updated.points == 2


def test_turn_waits_for_both_right_candles_and_counts_equal_highs_once():
    candles = from_closes((100, 102, 107, 107, 102, 100))
    assert swing_prices(candles[:-1], highs=True) == []
    assert swing_prices(candles, highs=True) == [108]


def test_later_candles_do_not_change_the_score_or_publish_a_swing_early():
    closes = (100,) * 45 + (105, 110, 104, 101, 106, 113, 107, 103, 106, 110, 114)
    candles = from_closes(closes + (107, 106, 90))
    cursor = len(closes) - 1
    score = score_replay(candles, cursor)
    assert score == score_replay(candles[:cursor + 1], cursor)
    old_swing = score[1].items[0]
    assert old_swing.points == 2
    assert old_swing.reading == "高 111 → 114 · 低 100 → 102"
    new_swing = score_replay(candles, cursor + 2)[1].items[0]
    assert new_swing.reading == "高 114 → 115 · 低 100 → 102"


def test_wick_small_close_and_reentry_do_not_score_as_breakouts():
    candles = from_closes((100,) * 72)
    wick = (*candles[:-1], replace(candles[-1], high=110))
    small_close = from_closes((100,) * 71 + (101.4,))
    confirmed = from_closes((100,) * 71 + (101.6,))
    reentry = from_closes((100,) * 70 + (110, 100))
    items = [score_replay(series, 71)[1].items[1] for series in (wick, small_close, confirmed, reentry)]
    assert [item.points for item in items] == [0, 0, 2, 0]
    assert "影线越界" in items[0].explanation
    assert "落在缓冲内" in items[1].explanation
    assert "回到区间" in items[3].explanation


def test_opposing_swings_and_breakout_cancel_each_other():
    closes = (100,) * 54 + (104, 108, 104, 101, 104, 112, 108, 105, 108, 114, 108, 108, 108, 108, 108, 108, 108, 95)
    candles = from_closes(closes)
    _, structure = score_replay(candles, len(candles) - 1)
    assert [item.points for item in structure.items] == [2, -2]
    assert (structure.points, structure.direction) == (0, "无方向")


def test_volume_uses_the_previous_twenty_bars_as_baseline():
    history = tuple(replace(bar, volume=100) for bar in from_closes((100,) * 101))
    for current_volume, reading in [(150, "1.50× · 放量"), (70, "0.70× · 缩量")]:
        candles = (*history[:-1], replace(history[-1], volume=current_volume))
        item = score_replay(candles, 100)[0].items[3]
        assert item.reading == reading
        assert item.points is None
