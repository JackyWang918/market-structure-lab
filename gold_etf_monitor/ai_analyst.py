"""AI 新闻解读模块（复用 DeepSeek API，失败时优雅降级不阻断简报）。"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from typing import Any

import requests

from .analytics import PricePositionAnalysis
from .config import GoldMonitorConfig
from .market_data import EtfQuote, IntlGoldQuote
from .news import NewsItem

LOGGER = logging.getLogger(__name__)
DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"

SYSTEM_PROMPT = """你是一名克制、客观的黄金市场宏观研究员，服务于一位只做 A 股华安黄金ETF（518880，纯现货无杠杆）的个人投资者。
你会收到当前黄金价格位置和一批近期财经快讯原文。
请你：
1. 只筛选真正可能影响黄金价格的消息（如国际金价异动、美联储利率/通胀/就业、美元与美债收益率、央行购金、地缘风险、上金所/黄金ETF动态等），彻底忽略无关的 A 股个股、普通科技/消费板块消息和纯大盘流水账。
2. 给出客观的消息面倾向：只能从 "偏多"、"偏空"、"中性"、"暂无重大消息" 中四选一。
3. 用 1~2 句简洁中文概括当前消息面对黄金的核心影响（不要喊单，不要预测具体点位）。
4. 提取 0~4 条最值得关注的关键新闻要点（带简短时间如 HH:MM，每条不超过 45 字）。如果没有与黄金明显相关的新闻，key_points 返回空数组。

必须严格输出 JSON 对象，格式如下：
{
  "sentiment": "偏多|偏空|中性|暂无重大消息",
  "summary": "1~2句核心解读",
  "key_points": ["10:56 上金所发布...", "11:14 美联储官员..."]
}"""


@dataclass(frozen=True)
class NewsAiAnalysis:
    status: str  # ok / disabled / no_key / no_news / fallback_error
    model: str
    sentiment: str
    summary: str
    key_points: list[str]
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_json_object(content: str) -> dict[str, Any]:
    text = (content or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    return json.loads(text)


def _build_user_prompt(
    quote: EtfQuote,
    position: PricePositionAnalysis,
    intl_quotes: list[IntlGoldQuote],
    news_items: list[NewsItem],
) -> str:
    intl_lines = [
        f"- {q.name}({q.code}): {q.price:.2f} ({q.change_pct:+.2f}%)"
        for q in intl_quotes
    ]
    intl_block = "\n".join(intl_lines) if intl_lines else "- 暂无"
    news_lines = [
        f"[{idx}] {item.published_at} ({item.source}) {item.content}"
        for idx, item in enumerate(news_items, start=1)
    ]
    news_block = "\n".join(news_lines)
    return (
        f"当前行情背景：\n"
        f"- 华安黄金ETF(518880): {quote.price:.3f} 元 ({quote.change_pct:+.2f}%)，交易日 {quote.trade_date} {quote.quote_time}\n"
        f"- 阶段涨跌: 近3日 {position.change_3d_pct}% / 近5日 {position.change_5d_pct}% / 近10日 {position.change_10d_pct}%\n"
        f"- 近{position.lookback_days}日区间: {position.low_20d:.3f} ~ {position.high_20d:.3f}，当前分位 {position.range_pos_pct:.1f}%，距高点回撤 {position.drawdown_from_high_pct:.2f}%\n"
        f"国际金价：\n{intl_block}\n\n"
        f"近期财经快讯（共 {len(news_items)} 条）：\n{news_block}"
    )


def analyze_news_with_ai(
    cfg: GoldMonitorConfig,
    quote: EtfQuote,
    position: PricePositionAnalysis,
    intl_quotes: list[IntlGoldQuote],
    news_items: list[NewsItem],
    *,
    force_disable_ai: bool = False,
) -> NewsAiAnalysis:
    if force_disable_ai or not cfg.ai_enabled:
        return NewsAiAnalysis(
            status="disabled",
            model=cfg.deepseek_model,
            sentiment="未启用AI",
            summary="已关闭 AI 解读，仅归档原始快讯。",
            key_points=[],
        )

    if not cfg.deepseek_api_key:
        return NewsAiAnalysis(
            status="no_key",
            model=cfg.deepseek_model,
            sentiment="未配置Key",
            summary="未检测到 DEEPSEEK_API_KEY，跳过 AI 解读。",
            key_points=[],
        )

    if not news_items:
        return NewsAiAnalysis(
            status="no_news",
            model=cfg.deepseek_model,
            sentiment="暂无重大消息",
            summary="近期未拉取到可用财经快讯。",
            key_points=[],
        )

    payload = {
        "model": cfg.deepseek_model,
        "temperature": 0.2,
        "max_tokens": 800,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": _build_user_prompt(quote, position, intl_quotes, news_items),
            },
        ],
    }

    session = requests.Session()
    if cfg.deepseek_proxy_mode == "direct":
        session.trust_env = False

    try:
        resp = session.post(
            DEEPSEEK_API_URL,
            headers={
                "Authorization": f"Bearer {cfg.deepseek_api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=cfg.ai_timeout_sec,
        )
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        parsed = _extract_json_object(content)

        sentiment = str(parsed.get("sentiment") or "中性").strip()
        summary = str(parsed.get("summary") or "").strip() or "暂无明确方向性结论。"
        raw_points = parsed.get("key_points") or []
        key_points = [str(p).strip() for p in raw_points if str(p).strip()][:4]

        return NewsAiAnalysis(
            status="ok",
            model=cfg.deepseek_model,
            sentiment=sentiment,
            summary=summary,
            key_points=key_points,
        )
    except Exception as exc:
        LOGGER.warning("DeepSeek 新闻解读失败，将优雅降级: %s", exc)
        return NewsAiAnalysis(
            status="fallback_error",
            model=cfg.deepseek_model,
            sentiment="AI暂不可用",
            summary="AI 解读请求异常，请查看已归档的原始快讯。",
            key_points=[],
            error=str(exc),
        )
    finally:
        session.close()
