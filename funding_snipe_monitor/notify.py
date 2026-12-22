"""企业微信实时推送（复用项目 WECOM_WEBHOOK_URL，支持 FS_WECOM_WEBHOOK_URL 独立覆盖）。"""

from __future__ import annotations

from datetime import UTC, datetime
import logging

from zec_replay.wecom import NotificationError, send_message, validate_webhook

from .config import DISPLAY_ZONE, MonitorConfig

LOGGER = logging.getLogger(__name__)


def _fmt_bj(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=UTC).astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M:%S")


def send_wecom(cfg: MonitorConfig, text: str) -> bool:
    if not cfg.wecom_webhook_url:
        return False
    try:
        validate_webhook(cfg.wecom_webhook_url)
        send_message(cfg.wecom_webhook_url, text)
        return True
    except NotificationError as exc:
        LOGGER.warning("企微推送失败: %s", exc)
        return False


def notify_startup(cfg: MonitorConfig, ts_ms: int, wallet_usdt: float | None = None) -> bool:
    if not cfg.is_live:
        return False
    bal_line = f"合约钱包余额：{wallet_usdt:.2f} U" if wallet_usdt is not None else "合约钱包余额：待刷新"
    text = (
        f"[实盘 LIVE] 极端资费反空策略已启动\n"
        f"时间：{_fmt_bj(ts_ms)}（北京时间）\n"
        f"{bal_line}\n"
        f"参数：单笔固定 {cfg.live_notional_usdt:.0f} U｜逐仓 {cfg.live_leverage}x（占 {cfg.live_notional_usdt/cfg.live_leverage:.0f} U）｜"
        f"服务端 +{cfg.stop_loss_pct*100:.0f}% 硬损｜结后 {cfg.hold_after_settle_sec//60}m 平\n"
        f"风控：资费 ≤ {cfg.trigger_neg_fr*100:.2f}% & 30m量 ≥ {cfg.min_vol_30m_usdt/1e6:.0f}M U｜"
        f"最多 {cfg.max_concurrent_positions} 笔｜主线留底 {cfg.live_min_avail_usdt:.0f} U"
    )
    return send_wecom(cfg, text)


def notify_open(
    cfg: MonitorConfig,
    *,
    ts_ms: int,
    symbol: str,
    trigger_fr: float,
    vol_30m: float,
    bid1: float,
    fill_price: float,
    notional: float,
    sl_price: float,
    sl_algo_id: str | None,
    avail_usdt: float | None = None,
) -> bool:
    if not cfg.is_live:
        return False
    slip_bps = ((bid1 - fill_price) / bid1 * 10000) if bid1 > 0 else 0.0
    sl_tag = f"已挂服务端单 ({sl_algo_id})" if sl_algo_id else "⚠️ 服务端止损挂单失败，本地2s兜底"
    avail_line = f"\n开仓前可用余额：{avail_usdt:.2f} U" if avail_usdt is not None else ""
    text = (
        f"[实盘 LIVE] 极速开空 {symbol}\n"
        f"时间：{_fmt_bj(ts_ms)}\n"
        f"预测资费：{trigger_fr*100:+.3f}%｜30m量：{vol_30m/1e6:.2f}M U\n"
        f"成交均价：{fill_price:.6g}（参考买一 {bid1:.6g}，滑点 {slip_bps:+.1f} bps）\n"
        f"名义仓位：{notional:.1f} U（逐仓 {cfg.live_leverage}x）｜止损价：{sl_price:.6g}（{sl_tag}）"
        f"{avail_line}"
    )
    return send_wecom(cfg, text)


def notify_close(
    cfg: MonitorConfig,
    *,
    ts_ms: int,
    symbol: str,
    exit_reason: str,
    entry_price: float,
    exit_price: float,
    settled_fr: float,
    price_pnl: float,
    funding_pnl: float,
    fee: float,
    net_pnl: float,
    net_ret: float,
    wallet_usdt: float | None = None,
) -> bool:
    if not cfg.is_live:
        return False
    bal_line = f"\n当前钱包余额：{wallet_usdt:.2f} U" if wallet_usdt is not None else ""
    text = (
        f"[实盘 LIVE] 平空结算 {symbol} [{exit_reason}]\n"
        f"时间：{_fmt_bj(ts_ms)}\n"
        f"开空：{entry_price:.6g} → 平空：{exit_price:.6g}｜实结资费：{settled_fr*100:+.3f}%\n"
        f"价格PnL：{price_pnl:+.2f} U｜资费：{funding_pnl:+.2f} U｜手续费：-{fee:.2f} U\n"
        f"估算净盈亏：{net_pnl:+.2f} U（名义 {net_ret*100:+.2f}%）"
        f"{bal_line}"
    )
    return send_wecom(cfg, text)


def notify_error(cfg: MonitorConfig, ts_ms: int, symbol: str | None, message: str) -> bool:
    if not cfg.is_live:
        return False
    sym_str = f" {symbol}" if symbol else ""
    text = f"[实盘 LIVE] ⚠️ 资费策略异常{sym_str}\n时间：{_fmt_bj(ts_ms)}\n详情：{message}"
    return send_wecom(cfg, text)
