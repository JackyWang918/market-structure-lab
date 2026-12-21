"""gold_etf_monitor 单元测试。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from gold_etf_monitor.ai_analyst import NewsAiAnalysis, _extract_json_object
from gold_etf_monitor.analytics import analyze_price_position
from gold_etf_monitor.config import BJ_TZ, GoldMonitorConfig
from gold_etf_monitor.market_data import (
    DailyBar,
    EtfQuote,
    parse_sina_daily_bars,
    parse_sina_etf_quote,
    parse_sina_intl_gold,
    parse_tencent_daily_bars,
    parse_tencent_etf_quote,
)
from gold_etf_monitor.notify import format_briefing_message
from gold_etf_monitor.runner import compute_next_trigger, infer_slot, run_once
from gold_etf_monitor.storage import GoldStorage


SAMPLE_TENCENT_RT = (
    'v_sh518880="1~黄金ETF华安~518880~7.488~7.523~7.530~1628033~737230~890803~'
    '7.488~1610~7.487~1473~7.486~6557~7.485~670~7.484~6456~7.489~1365~7.490~4125~'
    '7.491~739~7.492~5292~7.493~5617~~20261221110937~-0.035~-0.47~7.542~7.479~'
    '7.488/1628033/1222713065";'
)

SAMPLE_SINA_RT = (
    'var hq_str_sh518880="黄金ETF华安,7.530,7.523,7.488,7.542,7.479,7.488,7.489,'
    '162803290,1222713065.000,161000,7.488,147300,7.487,655700,7.486,67000,7.485,'
    '645600,7.484,136500,7.489,412500,7.490,73900,7.491,529200,7.492,561700,7.493,'
    '2026-12-21,11:09:37,00,";'
)

SAMPLE_INTL_GOLD = (
    'var hq_str_hf_XAU="3655.31,3658.020,3655.31,3655.66,3689.74,3643.72,11:54:00,3658.02,3660.19,0,0,0,2026-12-21,伦敦金（现货黄金）";\n'
    'var hq_str_hf_GC="3671.230,,3672.200,3672.600,3708.000,3661.600,11:54:48,3677.900,3677.900,0,1,2,2026-12-21,纽约黄金,0";'
)


def _sample_bars(count: int = 22) -> list[DailyBar]:
    bars: list[DailyBar] = []
    for i in range(count):
        day = f"2026-11-{i + 1:02d}"
        base = 7.400 + i * 0.020
        bars.append(
            DailyBar(
                date=day,
                open=round(base, 3),
                high=round(base + 0.030, 3),
                low=round(base - 0.020, 3),
                close=round(base + 0.010, 3),
                volume=1000000.0,
                source="tencent",
            )
        )
    return bars


def test_parse_tencent_and_sina_quotes() -> None:
    tq = parse_tencent_etf_quote(SAMPLE_TENCENT_RT, "sh518880")
    sq = parse_sina_etf_quote(SAMPLE_SINA_RT, "sh518880")

    assert tq.price == pytest.approx(7.488)
    assert tq.prev_close == pytest.approx(7.523)
    assert tq.high == pytest.approx(7.542)
    assert tq.low == pytest.approx(7.479)
    assert tq.trade_date == "2026-12-21"
    assert tq.quote_time == "11:09:37"

    assert sq.price == pytest.approx(7.488)
    assert sq.change_pct == pytest.approx(-0.47)
    assert sq.trade_date == "2026-12-21"


def test_parse_kline_and_intl_gold() -> None:
    t_bars = parse_tencent_daily_bars(
        {"data": {"sh518880": {"qfqday": [["2026-12-18", "7.594", "7.523", "7.615", "7.522", "3790810"]]}}},
        "sh518880",
    )
    assert len(t_bars) == 1
    assert t_bars[0].close == pytest.approx(7.523)

    s_bars = parse_sina_daily_bars(
        [{"day": "2026-12-18", "open": "7.594", "high": "7.615", "low": "7.522", "close": "7.523", "volume": "379080978"}]
    )
    assert len(s_bars) == 1
    assert s_bars[0].high == pytest.approx(7.615)

    intl = parse_sina_intl_gold(SAMPLE_INTL_GOLD)
    assert len(intl) == 2
    assert intl[0].code == "hf_XAU"
    assert intl[0].price == pytest.approx(3655.31)
    assert intl[1].code == "hf_GC"


def test_price_position_zones() -> None:
    bars = _sample_bars(22)
    low_quote = EtfQuote(
        symbol="sh518880",
        name="黄金ETF华安",
        price=7.445,
        prev_close=7.500,
        open=7.490,
        high=7.500,
        low=7.440,
        change=-0.055,
        change_pct=-0.73,
        volume=100000,
        trade_date="2026-12-21",
        quote_time="11:15:00",
        source="tencent",
    )
    pos_low = analyze_price_position(bars, low_quote, lookback_days=20)
    assert pos_low.range_pos_pct <= 20.0
    assert "偏低位" in pos_low.zone_label
    assert pos_low.change_3d_pct is not None
    assert pos_low.change_5d_pct is not None
    assert pos_low.change_10d_pct is not None
    assert len(pos_low.recent_5d) == 5

    high_quote = EtfQuote(
        symbol="sh518880",
        name="黄金ETF华安",
        price=7.845,
        prev_close=7.800,
        open=7.810,
        high=7.850,
        low=7.800,
        change=0.045,
        change_pct=0.58,
        volume=100000,
        trade_date="2026-12-21",
        quote_time="14:45:00",
        source="tencent",
    )
    pos_high = analyze_price_position(bars, high_quote, lookback_days=20)
    assert pos_high.range_pos_pct >= 85.0
    assert "偏高位" in pos_high.zone_label


def test_storage_kline_upsert_and_slot_dedup(tmp_path: Path) -> None:
    storage = GoldStorage(tmp_path)
    bars = _sample_bars(3)
    quote = parse_tencent_etf_quote(SAMPLE_TENCENT_RT, "sh518880")
    total = storage.upsert_kline_bars(bars, quote=quote)
    assert total == 4

    loaded = storage.load_kline_bars()
    assert len(loaded) == 4
    assert loaded[-1].date == "2026-12-21"
    assert loaded[-1].close == pytest.approx(7.488)

    assert not storage.is_slot_sent("2026-12-21", "morning")
    storage.mark_slot_sent("2026-12-21", "morning")
    assert storage.is_slot_sent("2026-12-21", "morning")
    assert not storage.is_slot_sent("2026-12-21", "afternoon")


def test_schedule_and_slot_inference() -> None:
    dt_mon_morning = datetime(2026, 12, 21, 10, 0, tzinfo=BJ_TZ)
    next_dt, slot = compute_next_trigger(("11:15", "14:45"), dt_mon_morning)
    assert next_dt.strftime("%Y-%m-%d %H:%M") == "2026-12-21 11:15"
    assert slot == "morning"

    dt_fri_after = datetime(2026, 12, 25, 15, 5, tzinfo=BJ_TZ)
    next_dt2, slot2 = compute_next_trigger(("11:15", "14:45"), dt_fri_after)
    assert next_dt2.strftime("%Y-%m-%d %H:%M") == "2026-12-28 11:15"
    assert slot2 == "morning"

    assert infer_slot(datetime(2026, 12, 21, 11, 15, tzinfo=BJ_TZ))[0] == "morning"
    assert infer_slot(datetime(2026, 12, 21, 14, 45, tzinfo=BJ_TZ))[0] == "afternoon"


def test_extract_json_object_and_format_message() -> None:
    parsed = _extract_json_object(
        '```json\n{"sentiment": "偏多", "summary": "降息预期升温", "key_points": ["11:10 美联储鸽派表态"]}\n```'
    )
    assert parsed["sentiment"] == "偏多"

    quote = parse_tencent_etf_quote(SAMPLE_TENCENT_RT, "sh518880")
    pos = analyze_price_position(_sample_bars(20), quote)
    intl = parse_sina_intl_gold(SAMPLE_INTL_GOLD)
    ai = NewsAiAnalysis(
        status="ok",
        model="deepseek-chat",
        sentiment="偏多",
        summary="美元走弱支撑金价。",
        key_points=["11:10 现货黄金走强"],
    )
    msg = format_briefing_message(
        slot_label="午盘前简报",
        quote=quote,
        position=pos,
        intl_quotes=intl,
        ai_analysis=ai,
        now_bj=datetime(2026, 12, 21, 11, 15, tzinfo=BJ_TZ),
    )
    assert "518880" in msg
    assert "伦敦金" in msg
    assert "偏多" in msg


def test_run_once_holiday_skip_and_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = GoldMonitorConfig(
        symbol="sh518880",
        wecom_webhook_url="",
        deepseek_api_key="",
        deepseek_model="deepseek-chat",
        deepseek_proxy_mode="system",
        ai_enabled=False,
        schedule_times=("11:15", "14:45"),
        data_dir=tmp_path,
    )
    quote = parse_tencent_etf_quote(SAMPLE_TENCENT_RT, "sh518880")
    monkeypatch.setattr("gold_etf_monitor.runner.fetch_etf_quote", lambda *a, **kw: quote)
    monkeypatch.setattr("gold_etf_monitor.runner.fetch_daily_bars", lambda *a, **kw: _sample_bars(22))
    monkeypatch.setattr("gold_etf_monitor.runner.fetch_intl_gold_quotes", lambda *a, **kw: [])
    monkeypatch.setattr("gold_etf_monitor.runner.fetch_latest_news", lambda *a, **kw: [])

    # 非交易日（行情日期 12-21 与当前 12-22 不一致）自动跳过
    res_holiday = run_once(
        cfg,
        now_bj=datetime(2026, 12, 22, 11, 15, tzinfo=BJ_TZ),
    )
    assert res_holiday.status == "skipped_holiday"

    # 当日 dry_run 正常产出并归档 kline + briefings.jsonl
    res_dry = run_once(
        cfg,
        dry_run=True,
        now_bj=datetime(2026, 12, 21, 11, 15, tzinfo=BJ_TZ),
    )
    assert res_dry.status == "dry_run"
    assert cfg.kline_csv_path.exists()
    assert cfg.briefings_jsonl_path.exists()
    lines = cfg.briefings_jsonl_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["trade_date"] == "2026-12-21"
    assert record["dry_run"] is True
