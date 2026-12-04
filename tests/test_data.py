from datetime import UTC, datetime, timedelta
from math import ceil
from urllib.error import URLError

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


def test_rest_download_uses_calendar_months_and_closed_bounded_pages(monkeypatch):
    cutoff = datetime(2026, 8, 31, 12, tzinfo=UTC)
    start = datetime(2026, 2, 28, 12, tzinfo=UTC)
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
