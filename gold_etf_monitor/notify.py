"""企业微信消息排版与推送（完全独立，不依赖 eth_pulse_live）。"""

from __future__ import annotations

import logging
from datetime import datetime

import requests

from .ai_analyst import NewsAiAnalysis
from .analytics import PricePositionAnalysis
from .config import BJ_TZ
from .market_data import EtfQuote, IntlGoldQuote

LOGGER = logging.getLogger(__name__)


def format_briefing_message(
    *,
    slot_label: str,
    quote: EtfQuote,
    position: PricePositionAnalysis,
    intl_quotes: list[IntlGoldQuote],
    ai_analysis: NewsAiAnalysis,
    now_bj: datetime | None = None,
) -> str:
    now = (now_bj or datetime.now(BJ_TZ)).astimezone(BJ_TZ)
    trend_parts: list[str] = []
    if position.change_3d_pct is not None:
        trend_parts.append(f"近3日 {position.change_3d_pct:+.2f}%")
    if position.change_5d_pct is not None:
        trend_parts.append(f"近5日 {position.change_5d_pct:+.2f}%")
    if position.change_10d_pct is not None:
        trend_parts.append(f"近10日 {position.change_10d_pct:+.2f}%")
    streak_str = ""
    if position.streak_days >= 2:
        streak_str = f"（连涨{position.streak_days}日）"
    elif position.streak_days <= -2:
        streak_str = f"（连跌{abs(position.streak_days)}日）"

    recent_path = " → ".join(
        f"{'今日' if item['date'] == quote.trade_date else item['date'][5:]} {item['close']:.3f}"
        for item in position.recent_5d
    )

    lines = [
        f"【黄金ETF 518880 · {slot_label}】",
        f"时间：{now.strftime('%Y-%m-%d %H:%M')}（行情 {quote.quote_time}）",
        "",
        "一、价格与位置",
        f"现价：{quote.price:.3f} 元（当日 {quote.change_pct:+.2f}%｜高 {quote.high:.3f} / 低 {quote.low:.3f}）",
        f"阶段涨跌：{'｜'.join(trend_parts)}{streak_str}" if trend_parts else f"阶段涨跌：暂无{streak_str}",
        f"近5日走势：{recent_path}" if recent_path else "近5日走势：暂无",
        f"近{position.lookback_days}日区间：{position.low_20d:.3f} ~ {position.high_20d:.3f}（当前分位 {position.range_pos_pct:.1f}%）",
        f"距20日高点回撤：{position.drawdown_from_high_pct:+.2f}%｜MA5 {position.ma5:.3f} / MA20 {position.ma20:.3f}（偏离MA20 {position.bias_ma20_pct:+.2f}%）",
        f"位置判断：{position.zone_label}",
        f"参考提示：{position.zone_hint}",
    ]

    if intl_quotes:
        lines.append("")
        lines.append("二、国际金价参考")
        for iq in intl_quotes:
            lines.append(f"- {iq.name}：{iq.price:.2f}（{iq.change_pct:+.2f}%）")

    lines.append("")
    lines.append(f"三、AI 消息面解读（{ai_analysis.sentiment}）")
    lines.append(ai_analysis.summary)
    if ai_analysis.key_points:
        for point in ai_analysis.key_points:
            lines.append(f"· {point}")

    return "\n".join(lines)


def send_wecom_text(webhook_url: str, text: str, timeout: int = 12) -> tuple[bool, str]:
    url = (webhook_url or "").strip()
    if not url:
        return False, "未配置 GOLD_WECOM_WEBHOOK_URL / WECOM_WEBHOOK_URL"
    if not url.startswith(("https://", "http://")):
        return False, "Webhook URL 格式无效"

    try:
        resp = requests.post(
            url,
            json={"msgtype": "text", "text": {"content": text}},
            timeout=timeout,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("errcode") == 0:
            return True, "ok"
        return False, f"企微返回错误: {body}"
    except Exception as exc:
        LOGGER.warning("企微推送异常: %s", exc)
        return False, str(exc)
