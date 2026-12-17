"""新闻模块：接管原 ETH 小时结构的新闻抓取、FOMC 检测与可选 AI 中文事件整理。"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.request import getproxies

from zec_replay.deepseek import DeepSeekError, read_config as read_deepseek_config
from zec_replay.news import (
    NewsConfig,
    analyze_news,
    news_context,
    prefetch_news,
)

from .config import ENV_PATH, RuntimeConfig


def collect_hourly_news(cfg: RuntimeConfig, cutoff_utc: datetime) -> dict:
    """抓取美联储 RSS + 币安广场 ETH/加密/宏观新闻，并按需调用 DeepSeek 整理中文事件。

    设计原则：新闻模块仅作为辅助情报与风险提示，任何网络/AI 异常都不会阻塞策略下单。
    """
    if not cfg.news_enabled:
        return {"enabled": False, "items": [], "sources": {}, "pending_fomc": False, "analysis": None, "error": None}

    proxy = cfg.binance_square_proxy or getproxies().get("https", "")
    news_cfg = NewsConfig(enabled=True, binance_square_proxy=proxy)
    try:
        cutoff = cutoff_utc.astimezone(UTC)
        snapshot = prefetch_news(news_cfg, cutoff)
        # 整点收盘后才抓取新闻，条目的 seen 为抓取当下时间；若直接传 cutoff 会导致 item.seen <= frozen 恒为 False
        frozen = max(cutoff, datetime.now(UTC))
        ctx = news_context(snapshot, frozen)
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "items": [],
            "sources": {},
            "pending_fomc": False,
            "analysis": None,
            "error": f"新闻抓取失败: {exc}",
        }

    analysis = None
    ai_error = None
    if cfg.news_ai_summary and ctx.get("items"):
        try:
            ds_cfg = read_deepseek_config(ENV_PATH)
            if ds_cfg.api_key:
                analysis = analyze_news(ds_cfg, ctx)
        except (DeepSeekError, Exception) as exc:  # noqa: BLE001
            ai_error = f"AI 新闻整理跳过: {exc}"

    return {
        "enabled": True,
        "frozen": ctx.get("frozen"),
        "sources": ctx.get("sources", {}),
        "pending_fomc": bool(ctx.get("pending_fomc", False)),
        "items": ctx.get("items", []),
        "analysis": analysis,
        "error": ai_error,
    }


def news_brief_lines(news: dict | None) -> list[str]:
    """生成适合企微通知的简短新闻摘要行。"""
    if not news or not news.get("enabled"):
        return []
    lines: list[str] = []
    if news.get("pending_fomc"):
        lines.append("⚠️ 宏观提醒：本小时处于 FOMC 决议公布窗口（待确认）")
    analysis = news.get("analysis")
    if isinstance(analysis, dict) and analysis.get("summary"):
        lines.append(f"📰 新闻要点：{analysis['summary']}")
        events = analysis.get("events") or []
        for ev in events[:2]:
            lines.append(f"  · [{ev.get('relevance', '')}/{ev.get('status', '')}] {ev.get('title', '')}")
    else:
        items = news.get("items") or []
        if items:
            lines.append(f"📰 最新新闻（{len(items)} 条）：")
            for it in items[:2]:
                lines.append(f"  · [{it.get('source', '')}/{it.get('category', '')}] {it.get('title', '')[:60]}")
    return lines
