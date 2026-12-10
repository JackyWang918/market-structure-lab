from dataclasses import replace

import pytest

from zec_replay import backtest
from zec_replay.deepseek import Position
from zec_replay.demo import from_closes


def test_backtest_fills_at_next_open_charges_both_sides_and_marks_pending_orders(monkeypatch):
    dates = from_closes((100, 101, 97, 96))
    candles = (dates[0], replace(dates[1], open=100), replace(dates[2], open=98), dates[3])
    long = backtest.Setup(Position.LONG, 1, "试验多单", 98)
    short = backtest.Setup(Position.SHORT, 1, "试验空单", 100)
    plans = {candles[0].close_time: long, candles[-1].close_time: short}
    monkeypatch.setattr(backtest, "find_entry", lambda window, *_: plans.get(window[-1].close_time))

    result = backtest.run_backtest(candles, candles[0].close_time, candles[-1].close_time)
    trade, = result.trades
    assert trade.entry.opened == candles[1].open_time and trade.entry.price == 100
    assert trade.closed == candles[3].open_time and trade.exit_price == candles[3].open
    assert result.fees == pytest.approx((100 + trade.exit_price) * backtest.TAKER_RATE)
    assert result.net == pytest.approx(trade.net)
    assert result.pending.entry == short
    assert result.holding is None


def test_rebound_signal_requires_both_prior_closes_to_rise_or_a_prior_selloff():
    weak = from_closes((2310, 2309, 2312, 2311, 2309, 2315, 2304, 2314,
                       2312.73, 2312.20, 2315.65, 2315.12, 2334.46))
    stronger = from_closes((2411, 2413.8, 2411.57, 2395.57, 2397.26, 2389.68, 2384.21,
                           2382.98, 2385.96, 2385.30, 2383.43, 2395.30, 2410.51))
    assert backtest.rebound_setup(weak) is None
    entry = backtest.rebound_setup(stronger)
    assert entry.position == Position.LONG and entry.quantity == pytest.approx(1/3)
    assert entry.reason == "两根强反弹"
