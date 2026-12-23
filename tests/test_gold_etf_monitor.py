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
from gold_etf_monitor.timing import (
    GoldVolatilitySnapshot,
    compute_overnight_volatility_snapshot,
    evaluate_gold_timing,
)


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
    monkeypatch.setattr(
        "gold_etf_monitor.runner.fetch_overnight_gold_volatility",
        lambda *a, **kw: GoldVolatilitySnapshot(
            status="ok",
            as_of_date="2026-12-18",
            gvz=24.5,
            gvz_pct_60d=0.55,
            rv7=19.2,
            spread_gvz_rv7=5.3,
            is_high_vol=False,
            is_iv_inverted=False,
        ),
    )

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
    assert "timing" in record


def _long_bars(count: int = 65, base: float = 7.0, step: float = 0.01) -> list[DailyBar]:
    from datetime import date, timedelta

    start = date(2026, 8, 1)
    bars: list[DailyBar] = []
    for i in range(count):
        d = (start + timedelta(days=i)).isoformat()
        px = round(base + i * step, 3)
        bars.append(DailyBar(date=d, open=px, high=px + 0.02, low=px - 0.02, close=px, volume=1000.0, source="tencent"))
    return bars


def test_overnight_volatility_and_timing_tiers() -> None:
    from datetime import date, timedelta

    start = date(2026, 9, 1)
    gld_closes: dict[str, float] = {}
    gvz_closes: dict[str, float] = {}
    for i in range(70):
        d = (start + timedelta(days=i)).isoformat()
        gld_closes[d] = 300.0 + (i % 5) * 0.5
        gvz_closes[d] = 18.0 + (i % 10) * 0.5
    # 最新美股日故意设成 A 股当日，确认严格过滤 < as_of_trade_date（零未来函数）
    today = (start + timedelta(days=69)).isoformat()
    prev_day = (start + timedelta(days=68)).isoformat()
    gvz_closes[today] = 99.0

    vol = compute_overnight_volatility_snapshot(gld_closes, gvz_closes, as_of_trade_date=today)
    assert vol.status == "ok"
    assert vol.as_of_date == prev_day
    assert vol.gvz is not None and vol.gvz < 50.0

    bars = _long_bars(65, base=7.0, step=0.01)
    # 1) 低于 MA60 -> 0% 空仓
    q_low = EtfQuote(
        symbol="sh518880", name="黄金ETF华安", price=6.800, prev_close=6.900, open=6.850,
        high=6.900, low=6.780, change=-0.100, change_pct=-1.45, volume=1000,
        trade_date="2026-12-21", quote_time="14:45:00", source="tencent",
    )
    sig_flat = evaluate_gold_timing(bars, q_low, vol)
    assert sig_flat.target_position_pct == 0
    assert sig_flat.above_ma60 is False

    # 2) 高于 MA60 + 波动健康 -> 100% 满仓
    q_high = EtfQuote(
        symbol="sh518880", name="黄金ETF华安", price=7.900, prev_close=7.850, open=7.860,
        high=7.920, low=7.850, change=0.050, change_pct=0.64, volume=1000,
        trade_date="2026-12-21", quote_time="14:45:00", source="tencent",
    )
    vol_ok = GoldVolatilitySnapshot(
        status="ok", as_of_date="2026-12-18", gvz=22.0, gvz_pct_60d=0.50,
        rv7=18.0, spread_gvz_rv7=4.0, is_high_vol=False, is_iv_inverted=False,
    )
    sig_full = evaluate_gold_timing(bars, q_high, vol_ok)
    assert sig_full.target_position_pct == 100

    # 3) 高于 MA60 + IV 倒挂 -> 50% 半仓
    vol_inv = GoldVolatilitySnapshot(
        status="ok", as_of_date="2026-12-18", gvz=22.0, gvz_pct_60d=0.60,
        rv7=28.0, spread_gvz_rv7=-6.0, is_high_vol=False, is_iv_inverted=True,
    )
    sig_half = evaluate_gold_timing(bars, q_high, vol_inv)
    assert sig_half.target_position_pct == 50
    assert "IV 倒挂" in sig_half.reason

    # 4) 高于 MA60 + GVZ 缺失 -> 保守降级 50% 半仓
    vol_na = GoldVolatilitySnapshot(
        status="unavailable", as_of_date=None, gvz=None, gvz_pct_60d=None,
        rv7=None, spread_gvz_rv7=None, is_high_vol=None, is_iv_inverted=None, error="timeout",
    )
    sig_fallback = evaluate_gold_timing(bars, q_high, vol_na)
    assert sig_fallback.target_position_pct == 50

    # 5) 简报排版包含择时板块
    pos = analyze_price_position(bars, q_high, lookback_days=20)
    ai = NewsAiAnalysis(status="disabled", model="deepseek-chat", sentiment="中性", summary="测试", key_points=[])
    msg = format_briefing_message(
        slot_label="尾盘前简报", quote=q_high, position=pos, intl_quotes=[], ai_analysis=ai, timing=sig_full,
    )
    assert "择时信号（MA60 + 隔夜 GVZ 双排雷）" in msg
    assert "建议目标仓位：100%" in msg
