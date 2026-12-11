import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from zec_replay import live, news
from zec_replay.deepseek import DeepSeekConfig, DeepSeekError


def test_feeder_keeps_btc_systemic_news_and_excludes_other_sources(monkeypatch):
    now = datetime.now(UTC)
    date = (now - timedelta(minutes=10)).isoformat()
    payload = {"version": "https://jsonfeed.org/version/1.1", "items": [
        {"title": "Bitcoin falls amid warnings about cryptography", "date_published": date,
         "url": "https://www.binance.com/en/square/post/123?ref=reader"},
        {"title": "ETH upgrade", "date_published": date, "url": "https://example.com/cross-post"},
        {"title": "Robotics startup acquires new team", "date_published": date,
         "url": "https://www.binance.com/en/square/post/124"},
    ]}
    monkeypatch.setattr(news, "download", lambda *args, **kwargs: json.dumps(payload).encode())
    items, status = news.read_source(news.FEEDER, "https://feeder.co/out/example.json")
    assert status == "已取得"
    (warning,) = items
    assert warning.category == "加密市场事件"
    assert warning.url == "https://www.binance.com/en/square/post/123"
    assert warning.published and warning.seen >= warning.published


def test_news_freezes_by_availability_and_prefers_the_newest_version():
    hour = datetime(2026, 12, 9, 19, tzinfo=UTC)
    freeze = hour + timedelta(seconds=15)
    old = news.NewsItem(news.FED, "Federal Reserve issues FOMC statement", "https://fed.example/fomc", hour, hour,
                        "货币政策", "预览")
    updated = replace(old, seen=hour + timedelta(seconds=8), summary="最新声明")
    late = news.NewsItem(news.FEEDER, "ETH update", "https://www.binance.com/en/square/post/123", hour,
                         freeze + timedelta(seconds=1), "ETH 直接事件")
    snapshot = news.NewsSnapshot(hour, (old, updated, late), {news.FED: "已取得"}, scheduled_fomc=True)
    context = news.news_context(snapshot, freeze)
    assert [item["summary"] for item in context["items"]] == ["最新声明"]
    assert not context["pending_fomc"]
    assert news.news_context(news.NewsSnapshot(hour, scheduled_fomc=True), freeze)["pending_fomc"]


def test_news_at_close_cannot_use_that_bar_as_the_market_reaction(monkeypatch):
    market = {"标的": "ETHUSDT", "回放截止": "2026-12-10 03:00",
              "K线": [["2026-12-10 03:00", 100, 103, 99, 102, 12]]}
    captured = []
    item = {"id": "N1", "published": "2026-12-09T19:00:00+00:00", "seen": "2026-12-09T19:00:05+00:00"}

    def completion(config, payload, prompt, max_tokens):
        captured.append(json.loads(payload)["新闻"][0]["可引用的事件后小时收盘时间（北京时间）"])
        return {"summary": "FOMC 事件", "items": [{"id": "N1", "reason": "政策发布。", "reaction": "上涨",
                "reference": {"time": "2026-12-10 03:00", "field": "收"}}]}

    monkeypatch.setattr(news, "request_completion", completion)
    context = {"items": [item], "pending_fomc": False}
    first = news.analyze_news(DeepSeekConfig("test"), market, context)["entries"][0]
    assert (first["reaction"], first["reference"]) == ("暂无事件后完整小时K线", None)
    market["K线"].append(["2026-12-10 04:00", 102, 103, 98, 100, 13])
    with pytest.raises(DeepSeekError, match="引用核验"):
        news.analyze_news(DeepSeekConfig("test"), market, context)
    assert captured == [[], ["2026-12-10 04:00"]]


def test_chinese_news_digest_keeps_article_order_and_omits_duplicate_excerpt(monkeypatch):
    articles = ((news.FED, "Fed policy statement", "The target range was raised by 25 basis points."),
                (news.FED, "New projections released", "New projections released"))

    def completion(config, payload, prompt, max_tokens):
        assert json.loads(payload)["items"][1]["excerpt"] == ""
        return {"items": [{"id": 2, "title": "美联储发布经济预测", "summary": "当前订阅没有提供具体预测数值。"},
                          {"id": 1, "title": "美联储上调利率", "summary": "联邦基金利率目标区间上调25个基点。"}]}

    monkeypatch.setattr(news, "request_completion", completion)
    titles = [title for title, _ in news.summarize_news(DeepSeekConfig("test"), articles)]
    assert titles == ["美联储上调利率", "美联储发布经济预测"]


def test_prefetch_then_fomc_refresh_then_hour_check(monkeypatch, tmp_path):
    hour = datetime(2026, 12, 9, 19, tzinfo=UTC)
    now = hour - timedelta(minutes=3, seconds=1)
    steps = []
    monitor = live.LiveMonitor(tmp_path / "unused.sqlite3")

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now

    def advance_clock(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    def prefetch(config, cutoff):
        steps.append(("prefetch", now))
        return news.NewsSnapshot(cutoff, scheduled_fomc=True)

    def refresh(snapshot, *, timeout):
        steps.append(("fed refresh", now))
        return snapshot

    def tick(cutoff, *_args, news):
        if cutoff == hour:
            steps.append(("hour check", now))
            assert news.cutoff == cutoff
            monitor.pause()

    monkeypatch.setattr(live, "datetime", Clock)
    monkeypatch.setattr(monitor._stop, "wait", advance_clock)
    monkeypatch.setattr(live, "read_credentials", lambda: live.BinanceCredentials("test", "test"))
    monkeypatch.setattr(live, "read_config", lambda: DeepSeekConfig("test"))
    monkeypatch.setattr(live, "read_news_config", lambda: news.NewsConfig(enabled=True))
    monkeypatch.setattr(live, "prefetch_news", prefetch)
    monkeypatch.setattr(live, "refresh_fomc", refresh)
    monkeypatch.setattr(monitor, "_tick", tick)
    monitor._monitor()
    assert steps == [("prefetch", hour - timedelta(minutes=3)), ("fed refresh", hour + timedelta(seconds=2)),
                     ("hour check", hour + timedelta(seconds=15))]


def test_news_failure_is_logged_after_existing_trade_path(monkeypatch, tmp_path):
    now = datetime.now(UTC)
    cutoff = live.hour_open(now)
    item = news.NewsItem(news.FEEDER, "ETH update", "https://www.binance.com/en/square/post/123",
                         now - timedelta(minutes=5), now - timedelta(seconds=1), "ETH 直接事件")
    snapshot = news.NewsSnapshot(cutoff, (item,))
    monitor = live.LiveMonitor(tmp_path / "news.sqlite3")
    monitor.execute_orders = True
    checks = []

    def check_account(*_args, captured_market):
        captured_market["标的"] = "ETHUSDT"
        return {"positions": [], "results": {"ETHUSDT": {"assessments": [{"action": "开多"}]}}}

    def execute(_conn, _slot, report, _credentials, _cutoff):
        checks.append(report["results"]["ETHUSDT"]["assessments"][0]["action"])
        assert "review" not in report["news"]

    def extra_review(*_args):
        checks.append("新闻解读")
        raise DeepSeekError("新闻分析超时")

    monkeypatch.setattr(live, "check_account", check_account)
    monkeypatch.setattr(monitor, "_execute", execute)
    monkeypatch.setattr(live, "analyze_news", extra_review)
    monitor._tick(cutoff, live.BinanceCredentials("test", "test"), DeepSeekConfig("test"), news=snapshot)
    assert checks == ["开多", "新闻解读"]
    assert monitor.recent(1)[0][1]["news"]["review_error"] == "新闻分析超时"
