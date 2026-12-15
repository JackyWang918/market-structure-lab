import json
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

from zec_replay import daily_dashboard, klines_2026


def _sample_bar(open_dt: datetime, interval_ms: int, base: float = 1500.0) -> tuple:
    open_ms = int(open_dt.timestamp() * 1000)
    return (
        open_ms, open_ms + interval_ms - 1,
        base, base + 5.0, base - 5.0, base + 2.0,
        100.0, 150_000.0, 60.0, 90_000.0, 40.0, 60_000.0,
    )


def test_selected_day_and_hour_event_parsing():
    day_event = SimpleNamespace(selection={"points": [{"x": "2026-12-04 00:00:00"}]})
    assert daily_dashboard._selected_day_from_event(day_event, {"2026-12-03", "2026-12-04"}) == date(2026, 12, 4)
    assert daily_dashboard._selected_day_from_event(day_event, {"2026-12-03"}) is None

    hour_dt = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
    hour_ms = int(hour_dt.timestamp() * 1000)
    hour_event = SimpleNamespace(selection=SimpleNamespace(points=[{"x": "2026-12-04 22:00:00"}]))
    assert daily_dashboard._selected_hour_from_event(hour_event, {hour_ms}) == hour_ms
    assert daily_dashboard._selected_hour_from_event(hour_event, set()) is None


def test_klines_db_and_drilldown_figures(tmp_path):
    db_path = tmp_path / "klines.sqlite3"
    day = date(2026, 12, 4)
    day_start = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    win_start = day_start - timedelta(days=1)

    with closing(klines_2026.open_klines_db(db_path)) as db:
        h_rows = [_sample_bar(win_start + timedelta(hours=i), 3_600_000, 1500.0 + i) for i in range(72)]
        db.executemany("INSERT INTO klines_1h VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", h_rows)

        target_hour = day_start + timedelta(hours=22)
        m_start = target_hour - timedelta(hours=1)
        m_rows = [_sample_bar(m_start + timedelta(minutes=i), 60_000, 1480.0 - i * 0.1) for i in range(180)]
        db.executemany("INSERT INTO klines_1m VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", m_rows)
        db.commit()

    hours = klines_2026.query_klines(
        "1h",
        int(win_start.timestamp() * 1000),
        int((day_start + timedelta(days=2)).timestamp() * 1000),
        db_path=db_path,
    )
    assert len(hours) == 72

    h_fig = daily_dashboard.drilldown_figure(
        hours, day_start, day_start + timedelta(days=1), "选中日 2026-12-04 (24h)",
        tickformat="%m-%d\n%H:%M", hoverformat="%Y-%m-%d %H:%M",
    )
    spec_h = json.loads(h_fig.to_json())
    assert len(spec_h["data"]) == 3
    assert len(spec_h["data"][0]["x"]) == 72
    assert len(spec_h["layout"]["shapes"]) == 1

    minutes = klines_2026.query_klines(
        "1m",
        int(m_start.timestamp() * 1000),
        int((target_hour + timedelta(hours=2)).timestamp() * 1000),
        db_path=db_path,
    )
    assert len(minutes) == 180

    m_fig = daily_dashboard.drilldown_figure(
        minutes, target_hour, target_hour + timedelta(hours=1), "选中小时 22:00 UTC (60m)",
        tickformat="%H:%M", hoverformat="%Y-%m-%d %H:%M",
    )
    spec_m = json.loads(m_fig.to_json())
    assert len(spec_m["data"][0]["x"]) == 180
