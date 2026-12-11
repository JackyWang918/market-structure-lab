import json
from concurrent.futures import Future
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from zec_replay import live, news
from zec_replay.deepseek import DeepSeekConfig, DeepSeekError


def test_square_keeps_relevant_posts_and_maps_timestamp_and_summary(monkeypatch):
    now = datetime.now(UTC)
    date = int((now - timedelta(minutes=10)).timestamp())
    row = {"id": "123", "title": "Bitcoin falls amid warnings about cryptography", "date": date,
           "webLink": "https://www.binance.com/en/square/post/123?ref=reader", "subTitle": "A <b>market</b> warning."}
    payload = {"success": True, "code": "000000", "data": {"vos": [
        row,
        {**row, "webLink": "https://www.binance.com/en/square/post/bitcoin-warning-123"},
        {**row, "id": "124", "title": "ETH upgrade", "webLink": "https://example.com/cross-post"},
        {**row, "id": "125", "title": "Robotics startup acquires new team",
         "webLink": "https://www.binance.com/en/square/post/125"},
        {**row, "id": "126", "title": "ETH price rises", "date": True,
         "webLink": "https://www.binance.com/en/square/post/126"},
    ]}}
    monkeypatch.setattr(news, "download", lambda *args, **kwargs: json.dumps(payload).encode())
    items, status = news.read_source(news.BINANCE_SQUARE, news.BINANCE_SQUARE_URL)
    assert status == "已取得"
    (warning,) = items
    assert warning.category == "加密市场事件"
    assert warning.url == "https://www.binance.com/en/square/post/123"
    assert warning.summary == "A market warning."
    assert warning.published == datetime.fromtimestamp(date, UTC)
    assert warning.seen >= warning.published


@pytest.mark.parametrize("raw", [
    b"<html>verification</html>",
    b'{"success":false,"code":"503","data":{"vos":[]}}',
    b'{"success":true,"code":"000000","data":{}}',
    b'{"success":true,"code":"000000","data":{"vos":[{"headline":"ETH"}]}}',
])
def test_square_failure_does_not_prevent_fed_prefetch(monkeypatch, raw):
    rss = b"""<rss><channel><item><title>Fed policy update</title>
    <link>https://www.federalreserve.gov/newsevents/pressreleases/test.htm</link>
    <pubDate>Thu, 10 Dec 2026 01:00:00 GMT</pubDate>
    <description>Policy statement</description></item></channel></rss>"""

    def download(url, *, proxy, timeout):
        if url == news.BINANCE_SQUARE_URL:
            assert proxy == "test-proxy"
            return raw
        assert url == news.FED_RSS and proxy == ""
        return rss

    monkeypatch.setattr(news, "download", download)
    monkeypatch.setattr(news, "has_scheduled_fomc", lambda _: False)
    snapshot = news.prefetch_news(news.NewsConfig(enabled=True, binance_square_proxy="test-proxy"), datetime.now(UTC))
    assert snapshot.sources == {news.BINANCE_SQUARE: "新闻暂不可用（读取失败或格式无效）", news.FED: "已取得"}
    assert [item.source for item in snapshot.items] == [news.FED]


def test_square_empty_list_is_successful(monkeypatch):
    monkeypatch.setattr(news, "download", lambda *args, **kwargs: b'{"success":true,"code":"000000","data":{"vos":[]}}')
    assert news.read_source(news.BINANCE_SQUARE, news.BINANCE_SQUARE_URL) == ((), "已取得")


def test_news_freezes_by_availability_and_prefers_the_newest_version():
    hour = datetime(2026, 12, 9, 19, tzinfo=UTC)
    freeze = hour + timedelta(seconds=15)
    old = news.NewsItem(news.FED, "Federal Reserve issues FOMC statement", "https://fed.example/fomc", hour, hour,
                        "货币政策", "预览")
    updated = replace(old, seen=hour + timedelta(seconds=8), summary="最新声明")
    late = news.NewsItem(news.BINANCE_SQUARE, "ETH update", "https://www.binance.com/en/square/post/123", hour,
                         freeze + timedelta(seconds=1), "ETH 直接事件")
    snapshot = news.NewsSnapshot(hour, (old, updated, late), {news.FED: "已取得"}, scheduled_fomc=True)
    context = news.news_context(snapshot, freeze)
    assert [item["summary"] for item in context["items"]] == ["最新声明"]
    assert not context["pending_fomc"]
    assert news.news_context(news.NewsSnapshot(hour, scheduled_fomc=True), freeze)["pending_fomc"]


def event_context():
    hour = datetime(2026, 12, 9, 19, tzinfo=UTC)
    event = news.NewsItem(news.BINANCE_SQUARE, "ETH address moves assets", "https://www.binance.com/en/square/post/123",
                          hour, hour, "ETH 直接事件", "Lookonchain reports the address moved 256.55 ETH about 9 hours ago.")
    duplicate = replace(event, title="Address transfers 256.55 ETH", url="https://www.binance.com/en/square/post/124")
    return news.news_context(news.NewsSnapshot(hour, (event, duplicate)), hour)


def transfer_event(event_time=None, status="媒体转述", source_ids=None):
    return {"title": "关联地址转移 ETH", "fact": "链上监测机构称地址转移了 256.55 ETH。",
            "status": status, "relevance": "直接", "why_eth": "转移涉及 ETH。",
            "follow_up": "接收地址是谁？", "event_time": event_time, "source_ids": source_ids or ["N1", "N2"]}


@pytest.mark.parametrize(("reported_time", "saved_time"), [("about 9 hours ago", "about 9 hours ago"), ("10:00 UTC", None)])
def test_news_only_merges_sources_and_keeps_supported_event_times(monkeypatch, reported_time, saved_time):
    context = event_context()
    context["K线"] = [10, 11, 9, 10]
    context["持仓"] = "仓位不发送"
    context["items"][0]["K线"] = "新闻条目也不能嵌入行情"

    def completion(config, payload, prompt, max_tokens):
        data = json.loads(payload)
        assert set(data) == {"新闻截止", "FOMC结果待确认", "新闻"}
        assert set(data["新闻"][0]) == {"id", "source", "title", "summary", "url", "published", "seen", "category"}
        event = {**transfer_event(reported_time), "event_time_zh": "約 9 小時前"}
        return {"summary": "兩篇新聞報導了同一筆 ETH 轉帳。", "events": [event], "cards": [
            {"id": "N1", "title": "地址轉移 ETH", "summary": "據報地址轉移了 256.55 ETH。"},
            {"id": "N2", "title": "地址转账 256.55 ETH", "summary": "链上监测机构报告了一笔转账。"},
            {"id": "N9", "title": "未引用的新闻", "summary": "来源不属于本轮。"},
        ]}

    monkeypatch.setattr(news, "request_completion", completion)
    review = news.analyze_news(DeepSeekConfig("test"), context)
    (event,) = review["events"]
    assert event["status"] == "媒体转述"
    assert event["event_time"] == saved_time
    assert event["event_time_zh"] == ("约 9 小时前" if saved_time else None)
    assert event["source_ids"] == ["N1", "N2"]
    assert set(review["cards"]) == {"N1", "N2"}
    assert review["cards"]["N1"] == {"title": "地址转移 ETH", "summary": "据报地址转移了 256.55 ETH。"}


def test_news_keeps_chinese_review_if_one_card_failed_translation(monkeypatch):
    monkeypatch.setattr(news, "request_completion", lambda *_: {
        "summary": "本轮没有需要合并的事件。", "events": [], "cards": [
            {"id": "N1", "title": "以太坊地址转出资金", "summary": "有报道提及一笔转账。"},
            {"id": "N2", "title": "Address moves ETH again", "summary": "This press report is still in English."},
        ],
    })
    review = news.analyze_news(DeepSeekConfig("test"), event_context())
    assert review["events"] == []
    assert set(review["cards"]) == {"N1"}


@pytest.mark.parametrize(("status", "source_ids"), [("官方已确认", ["N9"]), ("利多", ["N1"])])
def test_news_rejects_invalid_status_and_unknown_sources(monkeypatch, status, source_ids):
    monkeypatch.setattr(news, "request_completion", lambda *_: {
        "summary": "消息", "events": [transfer_event(status=status, source_ids=source_ids)],
    })
    with pytest.raises(DeepSeekError, match="来源核验"):
        news.analyze_news(DeepSeekConfig("test"), event_context())


@pytest.mark.parametrize("fomc", [False, True])
def test_news_is_sent_before_the_hour_check(monkeypatch, tmp_path, fomc):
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
        item = news.NewsItem(news.BINANCE_SQUARE, "ETH transfer", "https://www.binance.com/en/square/post/123",
                             now, now, "ETH 直接事件")
        return news.NewsSnapshot(cutoff, (item,), scheduled_fomc=fomc)

    def refresh(snapshot, *, timeout):
        steps.append(("fed refresh", now))
        return snapshot

    class NewsWorker:
        def __init__(self, *, thread_name_prefix, **_):
            self.name = thread_name_prefix

        def submit(self, analyze, *args):
            if self.name == "entry-review":
                assert analyze == monitor._review_external_entries
                return Future()
            _, context = args
            steps.append(("news review submitted", now))
            assert analyze is live.analyze_news and len(context["items"]) == 1
            return Future()

        def shutdown(self, **_):
            pass

    def tick(cutoff, *_args, news, review):
        if cutoff == hour:
            steps.append(("hour check", now))
            assert news["items"][0]["title"] == "ETH transfer" and not review.done()
            monitor.pause()

    monkeypatch.setattr(live, "datetime", Clock)
    monkeypatch.setattr(monitor._stop, "wait", advance_clock)
    monkeypatch.setattr(live, "read_credentials", lambda: live.BinanceCredentials("test", "test"))
    monkeypatch.setattr(live, "read_config", lambda: DeepSeekConfig("test"))
    monkeypatch.setattr(live, "read_news_config", lambda: news.NewsConfig(enabled=True))
    monkeypatch.setattr(live, "ThreadPoolExecutor", NewsWorker)
    monkeypatch.setattr(live, "prefetch_news", prefetch)
    monkeypatch.setattr(live, "refresh_fomc", refresh)
    monkeypatch.setattr(monitor, "_tick", tick)
    monitor._monitor()
    expected = [("prefetch", hour - timedelta(minutes=3))]
    if fomc:
        expected.append(("fed refresh", hour + timedelta(seconds=2)))
    expected.append(("news review submitted", expected[-1][1]))
    assert steps == [*expected, ("hour check", hour + timedelta(seconds=15))]


@pytest.mark.parametrize("fails", [False, True])
def test_pending_news_is_saved_without_delaying_or_influencing_trade(monkeypatch, tmp_path, fails):
    cutoff = live.hour_open(datetime.now(UTC))
    context = event_context()
    review = Future()
    monitor = live.LiveMonitor(tmp_path / "news.sqlite3")
    monitor.execute_orders = True
    checks = []

    def check_account(*_args, **kwargs):
        assert not kwargs
        checks.append("行情检查")
        return {"positions": [], "results": {"ETHUSDT": {"assessments": [{"action": "开多"}]}}}

    def execute(_conn, _slot, report, _credentials, _cutoff):
        checks.append(report["results"]["ETHUSDT"]["assessments"][0]["action"])
        assert "news" not in report
        report["order"] = {"status": "UNKNOWN", "client_id": "test-order"}

    monkeypatch.setattr(live, "check_account", check_account)
    monkeypatch.setattr(monitor, "_execute", execute)
    credentials = live.BinanceCredentials("test", "test")
    monitor._tick(cutoff, credentials, DeepSeekConfig("test"), news=context, review=review)
    assert checks == ["行情检查", "开多"]
    assert monitor.recent(1)[0][1]["news"]["review_pending"]

    def query_order(*_args):
        # Complete the news after reconciliation reads the old order and before it saves.
        if fails:
            review.set_exception(DeepSeekError("新闻分析超时"))
        else:
            review.set_result({"summary": "新闻已归纳", "events": []})
        return {"status": "FILLED"}

    monkeypatch.setattr(live, "query_order", query_order)
    with closing(monitor._connect()) as conn:
        monitor._reconcile_orders(conn, credentials)
    report = monitor.recent(1)[0][1]
    assert report["order"]["status"] == "FILLED" and "review_pending" not in report["news"]
    if fails:
        assert report["news"]["review_error"] == "新闻分析超时"
    else:
        assert report["news"]["review"]["summary"] == "新闻已归纳"


def test_previous_news_is_excluded_from_the_next_price_analysis(monkeypatch, tmp_path):
    monitor = live.LiveMonitor(tmp_path / "news.sqlite3")
    cutoff = live.hour_open(datetime.now(UTC))
    history = []

    def check_account(*_args, previous_report=None):
        history.append(previous_report)
        return {"positions": [], "results": {}}

    monkeypatch.setattr(live, "check_account", check_account)
    credentials, config = live.BinanceCredentials("test", "test"), DeepSeekConfig("test")
    monitor._tick(cutoff, credentials, config, news=event_context())
    monitor._tick(cutoff + timedelta(hours=1), credentials, config)
    assert history == [None, {"positions": [], "results": {}}]
    assert monitor.recent(2)[-1][1]["news"]["items"]
