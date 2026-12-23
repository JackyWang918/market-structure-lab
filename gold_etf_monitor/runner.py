"""主调度与单次简报执行器（支持 --once 配合任务计划程序，也支持本机轻量常驻）。"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .ai_analyst import analyze_news_with_ai
from .analytics import analyze_price_position
from .config import BJ_TZ, GoldMonitorConfig
from .market_data import fetch_daily_bars, fetch_etf_quote, fetch_intl_gold_quotes
from .news import fetch_latest_news
from .notify import format_briefing_message, send_wecom_text
from .storage import GoldStorage
from .timing import evaluate_gold_timing, fetch_overnight_gold_volatility

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunOutcome:
    status: str  # sent / dry_run / skipped_holiday / skipped_duplicate / send_failed
    slot: str
    trade_date: str
    message: str = ""
    detail: str = ""


def infer_slot(now_bj: datetime) -> tuple[str, str]:
    """根据当前北京时间推断简报槽位。"""
    if now_bj.hour < 12 or (now_bj.hour == 12 and now_bj.minute < 30):
        return "morning", "午盘前简报"
    return "afternoon", "尾盘前简报"


def slot_display_name(slot: str) -> str:
    return {
        "morning": "午盘前简报",
        "afternoon": "尾盘前简报",
    }.get(slot, f"定时简报({slot})")


def run_once(
    cfg: GoldMonitorConfig,
    *,
    slot: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    no_ai: bool = False,
    now_bj: datetime | None = None,
) -> RunOutcome:
    """执行一次完整的行情采集 -> 日K落盘 -> 位置分析 -> 新闻抓取 -> AI解读 -> 简报归档 -> 企微推送。"""
    now = (now_bj or datetime.now(BJ_TZ)).astimezone(BJ_TZ)
    today_str = now.strftime("%Y-%m-%d")
    resolved_slot = slot or infer_slot(now)[0]
    slot_label = slot_display_name(resolved_slot)
    storage = GoldStorage(cfg.data_dir)

    quote = fetch_etf_quote(cfg.symbol, timeout=cfg.request_timeout_sec)

    # 非交易日（周末或 A 股法定节假日）检测：行情日期不是今天则跳过
    if quote.trade_date != today_str and not force:
        detail = f"今日 {today_str} 非交易日或尚未开盘（最新行情日期 {quote.trade_date}），跳过推送。"
        LOGGER.info(detail)
        return RunOutcome(
            status="skipped_holiday",
            slot=resolved_slot,
            trade_date=quote.trade_date,
            detail=detail,
        )

    # 同日同槽位防重复推送
    if not dry_run and not force and storage.is_slot_sent(quote.trade_date, resolved_slot):
        detail = f"{quote.trade_date} 的 {resolved_slot} 简报已推送过，跳过重复发送。"
        LOGGER.info(detail)
        return RunOutcome(
            status="skipped_duplicate",
            slot=resolved_slot,
            trade_date=quote.trade_date,
            detail=detail,
        )

    historical_bars = fetch_daily_bars(
        cfg.symbol,
        limit=max(cfg.lookback_days + 15, 80),
        timeout=cfg.request_timeout_sec,
    )
    kline_count = storage.upsert_kline_bars(historical_bars, quote=quote)
    merged_bars = storage.load_kline_bars() or historical_bars
    position = analyze_price_position(
        merged_bars,
        quote,
        lookback_days=cfg.lookback_days,
    )
    vol_snapshot = fetch_overnight_gold_volatility(
        quote.trade_date,
        timeout=cfg.request_timeout_sec,
    )
    timing = evaluate_gold_timing(merged_bars, quote, vol_snapshot)
    intl_quotes = fetch_intl_gold_quotes(timeout=cfg.request_timeout_sec)
    news_items = fetch_latest_news(
        now_bj=now,
        lookback_hours=cfg.news_lookback_hours,
        max_items=cfg.news_max_items_for_ai,
        timeout=cfg.request_timeout_sec,
    )
    ai_analysis = analyze_news_with_ai(
        cfg,
        quote,
        position,
        intl_quotes,
        news_items,
        force_disable_ai=no_ai,
    )

    message = format_briefing_message(
        slot_label=slot_label,
        quote=quote,
        position=position,
        intl_quotes=intl_quotes,
        ai_analysis=ai_analysis,
        timing=timing,
        now_bj=now,
    )

    sent_ok = False
    send_detail = "dry_run"
    if dry_run:
        status = "dry_run"
    else:
        sent_ok, send_detail = send_wecom_text(
            cfg.wecom_webhook_url,
            message,
            timeout=cfg.request_timeout_sec,
        )
        if sent_ok:
            storage.mark_slot_sent(quote.trade_date, resolved_slot, sent_at=now)
            status = "sent"
        else:
            status = "send_failed"

    briefing_record: dict[str, Any] = {
        "run_at": now.isoformat(timespec="seconds"),
        "trade_date": quote.trade_date,
        "slot": resolved_slot,
        "dry_run": dry_run,
        "status": status,
        "send_detail": send_detail,
        "kline_total_days": kline_count,
        "quote": quote.to_dict(),
        "position": position.to_dict(),
        "timing": timing.to_dict(),
        "intl_gold": [iq.to_dict() for iq in intl_quotes],
        "news_count": len(news_items),
        "raw_news": [item.to_dict() for item in news_items],
        "ai_analysis": ai_analysis.to_dict(),
        "message": message,
    }
    storage.append_briefing(briefing_record)

    return RunOutcome(
        status=status,
        slot=resolved_slot,
        trade_date=quote.trade_date,
        message=message,
        detail=send_detail,
    )


def compute_next_trigger(
    schedule_times: tuple[str, ...],
    now_bj: datetime,
) -> tuple[datetime, str]:
    """计算下一个工作日触发时间（北京时间）与对应槽位名。"""
    now = now_bj.astimezone(BJ_TZ)
    for day_offset in range(0, 8):
        cand_date = (now + timedelta(days=day_offset)).date()
        if cand_date.weekday() >= 5:  # 周六/周日跳过
            continue
        for hhmm in sorted(schedule_times):
            hh, mm = map(int, hhmm.split(":", 1))
            cand_dt = datetime(
                cand_date.year,
                cand_date.month,
                cand_date.day,
                hh,
                mm,
                0,
                tzinfo=BJ_TZ,
            )
            if cand_dt > now:
                slot = "morning" if hh < 12 or (hh == 12 and mm < 30) else "afternoon"
                return cand_dt, slot
    raise RuntimeError(f"无法计算下次触发时间: {schedule_times}")


def run_daemon(
    cfg: GoldMonitorConfig,
    *,
    dry_run: bool = False,
    no_ai: bool = False,
) -> None:
    """轻量常驻模式：平日只在设定时刻（默认 11:15、14:45）唤醒执行，其余时间休眠。"""
    LOGGER.info(
        "黄金ETF监测守护进程已启动 | 标的=%s | 定时=%s | AI=%s | 数据目录=%s",
        cfg.symbol,
        ",".join(cfg.schedule_times),
        "开启" if (cfg.ai_enabled and not no_ai) else "关闭",
        cfg.data_dir,
    )
    while True:
        now = datetime.now(BJ_TZ)
        next_dt, next_slot = compute_next_trigger(cfg.schedule_times, now)
        wait_sec = max(1.0, (next_dt - now).total_seconds())
        LOGGER.info(
            "下次触发：%s（%s），休眠 %.0f 秒...",
            next_dt.strftime("%Y-%m-%d %H:%M:%S"),
            next_slot,
            wait_sec,
        )
        # 分段休眠（每 30 秒醒一次校验系统时间），避免电脑休眠唤醒后长时间错位
        while True:
            remaining = (next_dt - datetime.now(BJ_TZ)).total_seconds()
            if remaining <= 0:
                break
            time.sleep(min(remaining, 30.0))

        try:
            outcome = run_once(
                cfg,
                slot=next_slot,
                dry_run=dry_run,
                no_ai=no_ai,
            )
            LOGGER.info("本次执行完成: status=%s detail=%s", outcome.status, outcome.detail)
        except Exception as exc:
            LOGGER.exception("本次简报执行异常: %s", exc)
        # 避免同一秒内重复命中
        time.sleep(2.0)
