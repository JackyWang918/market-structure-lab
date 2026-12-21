"""免费财经快讯采集：新浪 7x24 + 金十公开快讯（只负责拉取与基础去重，解读交给 AI）。"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

import requests

from .config import BJ_TZ
from .market_data import DEFAULT_HEADERS, SINA_HEADERS

LOGGER = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
# 仅做轻量排序优先级（不丢弃其他潜在相关宏观消息，让 AI 最终筛选）
_PRIORITY_HINT_RE = re.compile(
    r"黄金|金价|伦敦金|现货金|纽约金|COMEX|贵金属|上金所|黄金ETF|央行购金|"
    r"美联储|降息|加息|鲍威尔|通胀|CPI|PCE|非农|美元|美债|避险|地缘|关税|战争|中东|俄乌"
)


@dataclass(frozen=True)
class NewsItem:
    published_at: str  # YYYY-MM-DD HH:MM:SS (Beijing time)
    source: str
    content: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clean_text(raw: str) -> str:
    text = _HTML_TAG_RE.sub("", raw or "")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def _parse_bj_time(raw: str) -> datetime | None:
    val = (raw or "").strip()
    if not val:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(val, fmt).replace(tzinfo=BJ_TZ)
        except ValueError:
            continue
    return None


def fetch_sina_7x24(page_size: int = 80, timeout: int = 12) -> list[NewsItem]:
    url = (
        "https://zhibo.sina.com.cn/api/zhibo/feed"
        f"?page=1&page_size={page_size}&zhibo_id=152&tag_id=0&dire=f&dpc=1"
    )
    resp = requests.get(url, headers=SINA_HEADERS, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    rows = (
        ((payload.get("result") or {}).get("data") or {}).get("feed") or {}
    ).get("list") or []
    items: list[NewsItem] = []
    for row in rows:
        text = _clean_text(str(row.get("rich_text") or ""))
        ts = str(row.get("create_time") or "").strip()
        if text and ts:
            items.append(NewsItem(published_at=ts, source="sina_7x24", content=text[:300]))
    return items


def fetch_jin10_flash(timeout: int = 12) -> list[NewsItem]:
    url = "https://flash-api.jin10.com/get_flash_list?channel=-8200&vip=1"
    headers = {
        **DEFAULT_HEADERS,
        "x-app-id": "bVBF4FyRTn5NJF5n",
        "x-version": "1.0.0",
    }
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    rows = payload.get("data") or []
    items: list[NewsItem] = []
    for row in rows:
        data_node = row.get("data") or {}
        if data_node.get("lock"):
            continue
        text = _clean_text(str(data_node.get("content") or ""))
        ts = str(row.get("time") or "").strip()
        if text and ts:
            items.append(NewsItem(published_at=ts, source="jin10", content=text[:300]))
    return items


def fetch_latest_news(
    *,
    now_bj: datetime | None = None,
    lookback_hours: int = 24,
    max_items: int = 40,
    timeout: int = 12,
) -> list[NewsItem]:
    """
    从新浪 7x24 与金十拉取近期快讯：
    - 保留 lookback_hours 小时内的快讯；
    - 轻量去重；
    - 若条数超过 max_items，优先保留含黄金/宏观提示词的条目再按时间补齐，交由 AI 做深度筛选与解读。
    """
    ref_now = (now_bj or datetime.now(BJ_TZ)).astimezone(BJ_TZ)
    cutoff = ref_now - timedelta(hours=lookback_hours)

    collected: list[NewsItem] = []
    for name, fn in (("sina_7x24", fetch_sina_7x24), ("jin10", fetch_jin10_flash)):
        try:
            collected.extend(fn(timeout=timeout))
        except Exception as exc:
            LOGGER.warning("快讯源 %s 拉取失败: %s", name, exc)

    # 按时间倒序 + 前缀去重
    deduped: list[NewsItem] = []
    seen_keys: set[str] = set()
    for item in sorted(collected, key=lambda x: x.published_at, reverse=True):
        dt = _parse_bj_time(item.published_at)
        if dt is not None and dt < cutoff:
            continue
        norm_key = re.sub(r"[\W_]+", "", item.content)[:28]
        if not norm_key or norm_key in seen_keys:
            continue
        seen_keys.add(norm_key)
        deduped.append(item)

    if len(deduped) <= max_items:
        return deduped

    priority = [item for item in deduped if _PRIORITY_HINT_RE.search(item.content)]
    others = [item for item in deduped if not _PRIORITY_HINT_RE.search(item.content)]
    selected = (priority + others)[:max_items]
    selected.sort(key=lambda x: x.published_at, reverse=True)
    return selected
