from datetime import UTC, datetime, timedelta
from io import BytesIO
from math import ceil
from urllib.error import HTTPError, URLError

import pytest

from zec_replay import data
from zec_replay.demo import from_closes


def test_csv_round_trip_sorts_deduplicates_and_drops_open_bar(tmp_path):
    first, second, third = from_closes((11, 12, 13))
    path = tmp_path / "candles.csv"
    data.write_csv(path, (second, first, second, third))
    assert data.read_csv(path) == (first, second, third)
    assert data.normalize((first, second, third), third.close_time - timedelta(milliseconds=1)) == (first, second)


def test_gap_is_reported(tmp_path):
    first, _, third = from_closes((11, 12, 13))
    path = tmp_path / "gap.csv"
    data.write_csv(path, (third, first))
    with pytest.raises(data.DataError, match=r"数据缺口.*缺 1 根"):
        data.read_csv(path)


def test_daily_window_uses_only_complete_utc_days_at_the_cursor():
    bars_per_day = timedelta(days=1) // data.BAR_DURATION
    bars = from_closes((500,) * bars_per_day + (100,) * bars_per_day + (900,) * bars_per_day)[1:]
    second_day_close = 2 * bars_per_day - 2
    assert data.completed_daily_window(bars, second_day_close - 1) == ()

    (day,) = data.completed_daily_window(bars, second_day_close)
    assert day.open_time == datetime(2025, 1, 2, tzinfo=UTC)
    assert day.close_time == datetime(2025, 1, 3, tzinfo=UTC)
    assert (day.high, day.low, day.close) == (101, 99, 100)
    assert data.completed_daily_window(bars, second_day_close + 1) == (day,)
    assert data.completed_daily_window(bars, second_day_close + bars_per_day - 1) == (day,)
    assert data.completed_daily_window(bars, second_day_close + bars_per_day)[-1].close == 900


def test_rest_download_uses_calendar_months_and_closed_bounded_pages(monkeypatch):
    cutoff = datetime(2026, 8, 31, 12, tzinfo=UTC)
    start = datetime(2025, 8, 31, 12, tzinfo=UTC)
    period = data.BAR_DURATION // data.MILLISECOND
    calls = []

    def fake_request(endpoint, **params):
        if endpoint == "/fapi/v1/time":
            return {"serverTime": (cutoff - data.EPOCH) // data.MILLISECOND + period - 1}
        assert endpoint == "/fapi/v1/klines"
        assert params["symbol"] == data.SYMBOL and params["interval"] == data.INTERVAL
        calls.append(params)
        rows = [[stamp, "10", "12", "9", "11", "100", stamp + period - 1]
                for stamp in range(params["startTime"], params["endTime"] + 1, period)]
        if params["endTime"] + 1 == (cutoff - data.EPOCH) // data.MILLISECOND:
            stamp = params["endTime"] + 1
            rows.append([stamp, "10", "12", "9", "11", "100", stamp + period - 1])
        return list(reversed(rows + rows[:1]))

    monkeypatch.setattr(data, "request_json", fake_request)
    candles = data.fetch_history()
    total_bars = (cutoff - start) // data.BAR_DURATION
    assert len(calls) == ceil(total_bars / data.PAGE_LIMIT)
    assert [page["endTime"] + 1 for page in calls[:-1]] == [page["startTime"] for page in calls[1:]]
    assert len(candles) == total_bars
    assert candles[0].open_time == start
    assert candles[-1].close_time == cutoff


def test_request_retries_then_reports_endpoint_and_reason(monkeypatch):
    calls = []

    def fail(url, timeout):
        calls.append((url, timeout))
        raise URLError("test timeout")

    monkeypatch.setattr(data, "urlopen", fail)
    monkeypatch.setattr(data, "sleep", lambda _: None)
    with pytest.raises(data.DataError, match=r"尝试 3 次.*fapi/v1/time.*test timeout"):
        data.request_json("/fapi/v1/time")
    assert len(calls) == data.REQUEST_ATTEMPTS


def test_binance_rate_limit_pauses_requests_without_retries(monkeypatch):
    monkeypatch.setattr(data, "_binance_backoff_until", data.EPOCH)
    calls = []

    def limited(url, timeout):
        calls.append(url)
        raise HTTPError(url, 429, "Too Many Requests", {"Retry-After": "60"}, BytesIO(b'{}'))

    monkeypatch.setattr(data, "urlopen", limited)
    for _ in range(2):
        with pytest.raises(data.DataError, match="币安访问暂时限流"):
            data.request_json("/fapi/v1/time")
    assert len(calls) == 1


def test_refresh_downloads_only_missing_closed_bars_and_can_be_repeated(tmp_path, monkeypatch):
    path = tmp_path / "market.csv"
    start = datetime(2025, 1, 1, tzinfo=UTC)
    previous_close = datetime(2026, 1, 1, tzinfo=UTC)
    count = (previous_close - start) // data.BAR_DURATION
    cached = from_closes((100,) * count)
    data.write_csv(path, cached)
    stamp = (previous_close - data.EPOCH) // data.MILLISECOND
    period = data.BAR_DURATION // data.MILLISECOND
    calls = []

    def fake_request(endpoint, **params):
        if endpoint == "/fapi/v1/time":
            return {"serverTime": stamp + period + 100}
        calls.append(params)
        assert params["startTime"] == stamp and params["endTime"] == stamp + period - 1
        return [[stamp, "100", "102", "99", "101", "100", stamp + period - 1]]

    monkeypatch.setattr(data, "request_json", fake_request)
    updated = data.refresh_market_cache(path)
    assert updated[:-1] == cached[1:]
    assert updated[-1].close_time == previous_close + data.BAR_DURATION
    assert data.read_csv(path) == data.refresh_market_cache(path) == updated
    assert len(calls) == 1

    def incomplete_request(endpoint, **params):
        if endpoint == "/fapi/v1/time":
            return {"serverTime": stamp + 2 * period + 100}
        return []

    monkeypatch.setattr(data, "request_json", incomplete_request)
    with pytest.raises(data.DataError, match="数据首尾有缺口"):
        data.refresh_market_cache(path)
    assert data.read_csv(path) == updated


def test_refresh_backfills_short_cache_even_at_current_cutoff(tmp_path, monkeypatch):
    path = tmp_path / "market.csv"
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    start = datetime(2025, 1, 1, tzinfo=UTC)
    count = (cutoff - start) // data.BAR_DURATION
    cached = from_closes((100,) * count)[-48:]
    data.write_csv(path, cached)
    cutoff_ms = (cutoff - data.EPOCH) // data.MILLISECOND
    period = data.BAR_DURATION // data.MILLISECOND
    first_cached_ms = (cached[0].open_time - data.EPOCH) // data.MILLISECOND
    calls = []

    def fake_request(endpoint, **params):
        if endpoint == "/fapi/v1/time":
            return {"serverTime": cutoff_ms + 100}
        calls.append(params)
        assert params["endTime"] < first_cached_ms
        return [[stamp, "99", "100", "98", "99", "100", stamp + period - 1]
                for stamp in range(params["startTime"], params["endTime"] + 1, period)]

    monkeypatch.setattr(data, "request_json", fake_request)
    updated = data.refresh_market_cache(path)
    assert len(updated) == count
    assert updated[0].open_time == start
    assert updated[-len(cached):] == cached
    assert data.read_csv(path) == updated
    assert calls[-1]["endTime"] == first_cached_ms - 1
