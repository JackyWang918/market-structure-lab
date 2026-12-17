"""企业微信通知模块（复用 WECOM_WEBHOOK_URL，支持 DRY_RUN / LIVE 标识与新闻附带）。"""

from __future__ import annotations

import logging
from datetime import datetime

from zec_replay.wecom import NotificationError, send_message, validate_webhook

from .config import DISPLAY_ZONE, LEVERAGE, MARGIN_TYPE, RuntimeConfig, SYMBOL
from .news_feed import news_brief_lines
from .order_book import format_order_book_line

LOGGER = logging.getLogger(__name__)


def _fmt_bj(dt: datetime) -> str:
    return dt.astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M")


def send_wecom_safe(cfg: RuntimeConfig, text: str) -> bool:
    if not cfg.wecom_webhook_url:
        return False
    try:
        validate_webhook(cfg.wecom_webhook_url)
        send_message(cfg.wecom_webhook_url, text)
        return True
    except NotificationError as exc:
        LOGGER.warning("企微推送失败: %s", exc)
        return False


def notify_trade_event(
    cfg: RuntimeConfig,
    *,
    cutoff_utc: datetime,
    action: str,
    decision_dict: dict,
    execution: dict,
    news: dict | None,
    order_book: dict | None = None,
) -> bool:
    tag = "[实盘 LIVE]" if cfg.is_live else "[模拟 DRY_RUN]"
    pulse = decision_dict["pulse"]
    pulse_str = (
        f"有脉冲 ⚡({pulse['max_body_pct']:.2f}%)"
        if pulse["has_pulse"]
        else f"无脉冲 ({pulse['max_body_pct']:.2f}%)"
    )

    lines = [
        f"{tag} {SYMBOL} 脉冲策略触发：{action}",
        f"收盘整点：{_fmt_bj(cutoff_utc)}（北京时间）",
        f"账户参数：{'全仓' if MARGIN_TYPE == 'CROSSED' else MARGIN_TYPE} · {LEVERAGE}x",
        f"信号当小时 1m：{pulse_str}",
    ]

    if execution.get("closed_order"):
        co = execution["closed_order"]
        pnl = co.get("realized_pnl")
        pnl_str = f"{pnl:+.2f} USDT" if pnl is not None else "—"
        lines.append(
            f"平仓：{co['side']} {co['quantity']} ETH @ {co['price']:.2f}｜净盈亏 {pnl_str}｜依据：{co['reason']}"
        )

    if execution.get("opened_order"):
        oo = execution["opened_order"]
        inv = decision_dict.get("open_invalidation")
        inv_str = f"{inv:.2f}" if inv is not None else "—"
        stop_info = execution.get("disaster_stop_order") or {}
        stop_str = ""
        if stop_info.get("stop_price") is not None:
            pct = stop_info.get("stop_pct")
            pct_label = f" (-{pct * 100:.1f}%)" if pct else ""
            stop_str = f"｜灾难止损 {stop_info['stop_price']:.2f}{pct_label}"
        tp_info = execution.get("partial_tp_order") or {}
        tp_str = ""
        if tp_info.get("tp_price") is not None:
            tp_pct = tp_info.get("tp_pct")
            tp_pct_label = f" (+{tp_pct * 100:.1f}%)" if tp_pct else ""
            tp_str = f"｜限价平半 {tp_info.get('quantity', '')} ETH @ {tp_info['tp_price']:.2f}{tp_pct_label}"
        lines.append(
            f"开仓：{oo['side']} {oo['quantity']} ETH @ {oo['price']:.2f}｜失效位 {inv_str}{stop_str}{tp_str}｜形态：{oo['reason']}"
        )

    book_line = format_order_book_line(order_book)
    if book_line:
        lines.append(book_line)

    news_lines = news_brief_lines(news)
    if news_lines:
        lines.append("")
        lines.extend(news_lines)

    return send_wecom_safe(cfg, "\n".join(lines))


def notify_error(cfg: RuntimeConfig, cutoff_utc: datetime, message: str) -> bool:
    tag = "[实盘 LIVE]" if cfg.is_live else "[模拟 DRY_RUN]"
    text = f"{tag} {SYMBOL} 脉冲策略异常告警\n时间：{_fmt_bj(cutoff_utc)}（北京时间）\n详情：{message}"
    return send_wecom_safe(cfg, text)
