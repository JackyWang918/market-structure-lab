"""实盘/模拟整点执行引擎：拉取 1h+1m K线、新闻快照、评估策略并执行下单或模拟成交。"""

from __future__ import annotations

import logging
import os
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event

from .config import (
    CLOSE_DELAY,
    DB_PATH,
    DISPLAY_ZONE,
    LEVERAGE,
    LOCK_PATH,
    LOOKBACK_1H_BARS,
    MAKER_FEE_RATE,
    MIN_1M_BARS_PER_HOUR,
    PARTIAL_TP_FRACTION,
    PARTIAL_TP_MIN_QUANTITY,
    RuntimeConfig,
    SYMBOL,
    TAKER_FEE_RATE,
)
from .dvol_gate import collect_volatility_gate
from .exchange import (
    BinanceFuturesClient,
    ExchangeApiError,
    fetch_closed_1h_candles,
    fetch_hour_1m_candles,
    read_server_time,
)
from .news_feed import collect_hourly_news
from .notify import notify_error, notify_trade_event, send_wecom_safe
from .order_book import fetch_order_book_snapshot
from .storage import (
    get_dry_cash,
    has_evaluated,
    is_paused,
    load_active_position,
    load_ws_latest_book,
    query_ws_klines_1m,
    record_order,
    save_active_position,
    save_hourly_run,
    save_order_book_snapshot,
    set_dry_cash,
    set_state,
)
from .strategy import (
    ActivePosition,
    StrategyDecision,
    compute_disaster_stop_price,
    compute_partial_tp_price,
    compute_partial_tp_quantity,
    evaluate_hour,
    needs_prev_hour_1m_check,
)
from .ws_feed import fetch_one_ws_depth20, start_ws_feed_thread

LOGGER = logging.getLogger(__name__)


def latest_closed_hour(now_utc: datetime) -> datetime:
    return now_utc.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _client_order_id(cutoff_utc: datetime, suffix: str) -> str:
    return f"ep-{cutoff_utc.astimezone(UTC):%Y%m%d%H}-{suffix}"


def _reconcile_live_position(
    client: BinanceFuturesClient,
    stored: ActivePosition | None,
    cutoff_utc: datetime,
    db_path: Path = DB_PATH,
    cfg: RuntimeConfig | None = None,
) -> ActivePosition | None:
    """LIVE 模式下启动/评估前以交易所真实持仓为准对账（含盘中灾难止损与限价平半成交同步）。"""
    live_positions = client.read_positions(SYMBOL)
    if not live_positions:
        if stored is not None:
            if stored.disaster_stop_order_id:
                try:
                    stop_order = client.query_order(order_id=stored.disaster_stop_order_id, symbol=SYMBOL, algo=True)
                    if stop_order and stop_order.get("status") == "FILLED":
                        fill_px = float(stop_order.get("avgPrice") or stored.disaster_stop_price or stored.entry_price)
                        exec_qty = Decimal(str(stop_order.get("executedQty") or stored.quantity))
                        fee = fill_px * float(exec_qty) * TAKER_FEE_RATE
                        direction = 1 if stored.side == "LONG" else -1
                        realized = direction * (fill_px - stored.entry_price) * float(exec_qty) - stored.entry_fee - fee
                        stop_reason = "余半保本止损触发" if stored.breakeven_armed else "盘中灾难硬止损触发"
                        record_order(
                            {
                                "cutoff_utc": cutoff_utc.isoformat(),
                                "mode": "LIVE",
                                "client_order_id": stop_order.get("clientOrderId") or f"stop-{stored.disaster_stop_order_id}",
                                "exchange_order_id": str(stop_order.get("orderId") or stored.disaster_stop_order_id),
                                "action": f"平{'多' if stored.side == 'LONG' else '空'}",
                                "side": "SELL" if stored.side == "LONG" else "BUY",
                                "quantity": str(exec_qty),
                                "price": fill_px,
                                "fee": fee,
                                "realized_pnl": realized,
                                "reason": stop_reason,
                                "status": "FILLED",
                            },
                            db_path,
                        )
                        LOGGER.warning(
                            "检测到%s已成交：%s %s ETH @ %.2f（净盈亏 %+.2f USDT）。",
                            stop_reason,
                            stored.side,
                            exec_qty,
                            fill_px,
                            realized,
                        )
                    else:
                        client.cancel_order(order_id=stored.disaster_stop_order_id, symbol=SYMBOL, algo=True)
                except ExchangeApiError as exc:
                    LOGGER.warning("对账查询/撤销止损单失败（忽略）: %s", exc)
            if stored.partial_tp_order_id and not stored.partial_tp_filled:
                try:
                    client.cancel_order(order_id=stored.partial_tp_order_id, symbol=SYMBOL)
                except ExchangeApiError as exc:
                    LOGGER.warning("对账撤销残留限价止盈单失败（忽略）: %s", exc)
            LOGGER.warning("交易所当前已无 %s 持仓，清除本地残留持仓记录。", SYMBOL)
            save_active_position("LIVE", None, db_path)
        return None
    if len(live_positions) > 1:
        raise ExchangeApiError("检测到多空双向持仓，当前策略仅支持单向持仓，暂停执行。")
    pos = live_positions[0]
    side = pos["side"]
    qty = Decimal(pos["quantity"])
    entry_px = float(pos["entry_price"])
    if stored is not None and stored.side == side and stored.quantity == qty:
        return stored

    # 检测方案 5：盘中限价平半止盈单是否已成交（持仓数量缩小）-> 记账并将余半止损移至保本
    if (
        stored is not None
        and stored.side == side
        and stored.partial_tp_order_id
        and not stored.partial_tp_filled
        and qty < stored.quantity
    ):
        try:
            tp_order = client.query_order(order_id=stored.partial_tp_order_id, symbol=SYMBOL)
        except ExchangeApiError as exc:
            LOGGER.warning("查询分批限价止盈单 %s 失败: %s", stored.partial_tp_order_id, exc)
            tp_order = None

        if tp_order and tp_order.get("status") == "FILLED":
            tp_qty = Decimal(str(tp_order.get("executedQty") or (stored.quantity - qty)))
            tp_fill_px = float(tp_order.get("avgPrice") or stored.partial_tp_price or entry_px)
            tp_fee = tp_fill_px * float(tp_qty) * MAKER_FEE_RATE
            ratio_closed = min(1.0, float(tp_qty) / float(stored.quantity)) if stored.quantity > 0 else 0.5
            closed_entry_fee = stored.entry_fee * ratio_closed
            rem_entry_fee = max(0.0, stored.entry_fee - closed_entry_fee)
            direction = 1 if stored.side == "LONG" else -1
            tp_realized = direction * (tp_fill_px - stored.entry_price) * float(tp_qty) - closed_entry_fee - tp_fee
            record_order(
                {
                    "cutoff_utc": cutoff_utc.isoformat(),
                    "mode": "LIVE",
                    "client_order_id": tp_order.get("clientOrderId") or f"tp-{stored.partial_tp_order_id}",
                    "exchange_order_id": str(tp_order.get("orderId") or stored.partial_tp_order_id),
                    "action": f"平{'多' if stored.side == 'LONG' else '空'}(半仓)",
                    "side": "SELL" if stored.side == "LONG" else "BUY",
                    "quantity": str(tp_qty),
                    "price": tp_fill_px,
                    "fee": tp_fee,
                    "realized_pnl": tp_realized,
                    "reason": "浮盈限价平半止盈",
                    "status": "FILLED",
                },
                db_path,
            )

            # 撤销旧的 -3% 止损单，为剩余半仓挂入场价保本止损单
            if stored.disaster_stop_order_id:
                try:
                    client.cancel_order(order_id=stored.disaster_stop_order_id, symbol=SYMBOL, algo=True)
                except ExchangeApiError as exc:
                    LOGGER.warning("移保本前撤销旧灾难止损单失败: %s", exc)

            be_px = round(stored.entry_price, 2)
            new_stop_oid: str | None = None
            be_armed = False
            try:
                be_resp = client.place_disaster_stop_order(
                    position_side=stored.side,
                    quantity=qty,
                    stop_price=be_px,
                    client_order_id=_client_order_id(cutoff_utc, "be"),
                    symbol=SYMBOL,
                )
                new_stop_oid = be_resp.get("order_id")
                be_armed = True
            except ExchangeApiError as exc:
                LOGGER.error("剩余半仓挂保本止损 (%.2f) 失败（请人工核对）: %s", be_px, exc)
                if cfg is not None:
                    notify_error(cfg, cutoff_utc, f"限价平半已成交，但余半 ({qty} ETH) 挂保本止损 {be_px:.2f} 失败：{exc}")

            updated = ActivePosition(
                side=side,
                quantity=qty,
                entry_price=stored.entry_price,
                opened_at=stored.opened_at,
                reason=stored.reason,
                invalidation=stored.invalidation,
                entry_fee=rem_entry_fee,
                disaster_stop_price=be_px if be_armed else None,
                disaster_stop_order_id=new_stop_oid,
                partial_tp_price=stored.partial_tp_price,
                partial_tp_order_id=None,
                partial_tp_quantity=tp_qty,
                partial_tp_filled=True,
                breakeven_armed=be_armed,
            )
            save_active_position("LIVE", updated, db_path)
            LOGGER.info(
                "方案 5 限价平半已成交：%s %s ETH @ %.2f（净盈亏 %+.2f U），余半 %s ETH 止损已移至保本 %.2f。",
                side,
                tp_qty,
                tp_fill_px,
                tp_realized,
                qty,
                be_px,
            )
            if cfg is not None:
                send_wecom_safe(
                    cfg,
                    f"[实盘 LIVE] {SYMBOL} 方案5分批止盈已成交\n"
                    f"平半：{tp_qty} ETH @ {tp_fill_px:.2f}｜净盈亏 {tp_realized:+.2f} USDT\n"
                    f"剩余仓位：{qty} ETH｜止损已移至保本价 {be_px:.2f}",
                )
            return updated

    # 如果交易所已有外部/手动开仓或数量变动，保留同步记录（失效位暂用开仓价兜底提示人工关注）
    LOGGER.warning("检测到交易所持仓与本地记录不一致，已按交易所同步：%s %s ETH @ %.2f", side, qty, entry_px)
    synced = ActivePosition(
        side=side,
        quantity=qty,
        entry_price=entry_px,
        opened_at=cutoff_utc - timedelta(hours=1),
        reason=stored.reason if (stored and stored.side == side) else "交易所同步持仓",
        invalidation=stored.invalidation if (stored and stored.side == side) else entry_px,
        entry_fee=stored.entry_fee if (stored and stored.side == side) else 0.0,
        disaster_stop_price=stored.disaster_stop_price if (stored and stored.side == side) else None,
        disaster_stop_order_id=stored.disaster_stop_order_id if (stored and stored.side == side) else None,
        partial_tp_price=stored.partial_tp_price if (stored and stored.side == side) else None,
        partial_tp_order_id=stored.partial_tp_order_id if (stored and stored.side == side) else None,
        partial_tp_quantity=stored.partial_tp_quantity if (stored and stored.side == side) else None,
        partial_tp_filled=stored.partial_tp_filled if (stored and stored.side == side) else False,
        breakeven_armed=stored.breakeven_armed if (stored and stored.side == side) else False,
    )
    save_active_position("LIVE", synced, db_path)
    return synced


def _check_dry_run_disaster_stop(
    active: ActivePosition | None,
    candles_1m: list[dict],
    cutoff_utc: datetime,
    db_path: Path = DB_PATH,
) -> tuple[ActivePosition | None, dict | None]:
    """DRY_RUN 模式下按该小时 1m K 线核验盘中灾难/保本止损及方案 5 限价平半（整点移保本）。"""
    if active is None:
        return None, None
    side = 1 if active.side == "LONG" else -1
    cur = active

    for bar in candles_1m:
        o = float(bar["open"])
        fav = float(bar["high"]) if side == 1 else float(bar["low"])
        adv = float(bar["low"]) if side == 1 else float(bar["high"])

        # 1. 盘中止损检查（-3% 灾难止损 或 上一整点已激活的保本止损）
        if cur.disaster_stop_price is not None and side * (adv - cur.disaster_stop_price) <= 0:
            triggered_px = o if side * (o - cur.disaster_stop_price) < 0 else cur.disaster_stop_price
            exec_qty = cur.quantity
            fee = triggered_px * float(exec_qty) * TAKER_FEE_RATE
            gross = side * (triggered_px - cur.entry_price) * float(exec_qty)
            realized = gross - cur.entry_fee - fee
            set_dry_cash(get_dry_cash(db_path) + gross - fee, db_path)
            stop_reason = "余半保本止损触发" if cur.breakeven_armed else "盘中灾难硬止损触发"
            order_rec = {
                "cutoff_utc": cutoff_utc.isoformat(),
                "mode": "DRY_RUN",
                "client_order_id": _client_order_id(cutoff_utc, "dstop"),
                "exchange_order_id": "SIM_STOP",
                "action": f"平{'多' if cur.side == 'LONG' else '空'}",
                "side": "SELL" if cur.side == "LONG" else "BUY",
                "quantity": str(exec_qty),
                "price": triggered_px,
                "fee": fee,
                "realized_pnl": realized,
                "reason": stop_reason,
                "status": "SIMULATED",
            }
            record_order(order_rec, db_path)
            save_active_position("DRY_RUN", None, db_path)
            LOGGER.warning(
                "[DRY_RUN] 盘中触发%s：%s %s ETH @ %.2f（净盈亏 %+.2f USDT）。",
                stop_reason,
                cur.side,
                exec_qty,
                triggered_px,
                realized,
            )
            return None, order_rec

        # 2. 方案 5：盘中限价平半检查
        if (
            not cur.partial_tp_filled
            and cur.partial_tp_price is not None
            and cur.partial_tp_quantity is not None
            and side * (fav - cur.partial_tp_price) >= 0
        ):
            tp_px = o if side * (o - cur.partial_tp_price) > 0 else cur.partial_tp_price
            tp_qty = cur.partial_tp_quantity
            rem_qty = (cur.quantity - tp_qty).normalize()
            tp_fee = tp_px * float(tp_qty) * MAKER_FEE_RATE
            gross_part = side * (tp_px - cur.entry_price) * float(tp_qty)
            ratio_closed = float(tp_qty) / float(cur.quantity)
            closed_entry_fee = cur.entry_fee * ratio_closed
            rem_entry_fee = max(0.0, cur.entry_fee - closed_entry_fee)
            tp_realized = gross_part - closed_entry_fee - tp_fee
            set_dry_cash(get_dry_cash(db_path) + gross_part - tp_fee, db_path)
            record_order(
                {
                    "cutoff_utc": cutoff_utc.isoformat(),
                    "mode": "DRY_RUN",
                    "client_order_id": _client_order_id(cutoff_utc, "tp"),
                    "exchange_order_id": "SIM_TP",
                    "action": f"平{'多' if cur.side == 'LONG' else '空'}(半仓)",
                    "side": "SELL" if cur.side == "LONG" else "BUY",
                    "quantity": str(tp_qty),
                    "price": tp_px,
                    "fee": tp_fee,
                    "realized_pnl": tp_realized,
                    "reason": "浮盈限价平半止盈",
                    "status": "SIMULATED",
                },
                db_path,
            )
            cur = ActivePosition(
                side=cur.side,
                quantity=rem_qty,
                entry_price=cur.entry_price,
                opened_at=cur.opened_at,
                reason=cur.reason,
                invalidation=cur.invalidation,
                entry_fee=rem_entry_fee,
                disaster_stop_price=cur.disaster_stop_price,
                disaster_stop_order_id=cur.disaster_stop_order_id,
                partial_tp_price=cur.partial_tp_price,
                partial_tp_order_id=None,
                partial_tp_quantity=tp_qty,
                partial_tp_filled=True,
                breakeven_armed=cur.breakeven_armed,
            )

    # 整点收盘后，若本小时内触发了平半，则将剩余半仓的止损移至入场价（保本）
    if cur.partial_tp_filled and not cur.breakeven_armed:
        cur = ActivePosition(
            side=cur.side,
            quantity=cur.quantity,
            entry_price=cur.entry_price,
            opened_at=cur.opened_at,
            reason=cur.reason,
            invalidation=cur.invalidation,
            entry_fee=cur.entry_fee,
            disaster_stop_price=round(cur.entry_price, 2),
            disaster_stop_order_id=cur.disaster_stop_order_id,
            partial_tp_price=cur.partial_tp_price,
            partial_tp_order_id=None,
            partial_tp_quantity=cur.partial_tp_quantity,
            partial_tp_filled=True,
            breakeven_armed=True,
        )
        save_active_position("DRY_RUN", cur, db_path)
    return cur, None


def _execute_decision(
    cfg: RuntimeConfig,
    client: BinanceFuturesClient | None,
    cutoff_utc: datetime,
    close_price: float,
    active_before: ActivePosition | None,
    decision: StrategyDecision,
    db_path: Path = DB_PATH,
) -> tuple[ActivePosition | None, dict]:
    mode = cfg.mode
    execution: dict = {
        "mode": mode,
        "closed_order": None,
        "opened_order": None,
        "disaster_stop_order": None,
        "partial_tp_order": None,
    }
    current_pos = active_before

    if decision.action in ("HOLD_FLAT", "HOLD_POSITION"):
        return current_pos, execution

    # 1. 需要先平仓（CLOSE / REVERSE_LONG / REVERSE_SHORT）
    if decision.action in ("CLOSE", "REVERSE_LONG", "REVERSE_SHORT") and current_pos is not None:
        close_side = "SELL" if current_pos.side == "LONG" else "BUY"
        cid = _client_order_id(cutoff_utc, "close")
        if cfg.is_live:
            assert client is not None
            resp = client.place_market_order(
                side=close_side,
                position_side=current_pos.side,
                quantity=current_pos.quantity,
                client_order_id=cid,
                reduce_only=True,
                symbol=SYMBOL,
            )
            fill_px = resp["average_price"] or close_price
            exec_qty = Decimal(str(resp["executed_quantity"] or current_pos.quantity))
            fee = fill_px * float(exec_qty) * TAKER_FEE_RATE
            direction = 1 if current_pos.side == "LONG" else -1
            realized = direction * (fill_px - current_pos.entry_price) * float(exec_qty) - current_pos.entry_fee - fee
            order_rec = {
                "cutoff_utc": cutoff_utc.isoformat(),
                "mode": mode,
                "client_order_id": cid,
                "exchange_order_id": resp.get("order_id"),
                "action": f"平{'多' if current_pos.side == 'LONG' else '空'}",
                "side": close_side,
                "quantity": str(exec_qty),
                "price": fill_px,
                "fee": fee,
                "realized_pnl": realized,
                "reason": decision.exit_note or "规则平仓",
                "status": resp.get("status") or "FILLED",
            }
        else:
            fill_px = close_price
            exec_qty = current_pos.quantity
            fee = fill_px * float(exec_qty) * TAKER_FEE_RATE
            direction = 1 if current_pos.side == "LONG" else -1
            gross = direction * (fill_px - current_pos.entry_price) * float(exec_qty)
            realized = gross - current_pos.entry_fee - fee
            set_dry_cash(get_dry_cash(db_path) + gross - fee, db_path)
            order_rec = {
                "cutoff_utc": cutoff_utc.isoformat(),
                "mode": mode,
                "client_order_id": cid,
                "exchange_order_id": "SIM",
                "action": f"平{'多' if current_pos.side == 'LONG' else '空'}",
                "side": close_side,
                "quantity": str(exec_qty),
                "price": fill_px,
                "fee": fee,
                "realized_pnl": realized,
                "reason": decision.exit_note or "规则平仓",
                "status": "SIMULATED",
            }
        record_order(order_rec, db_path)
        execution["closed_order"] = order_rec
        if cfg.is_live and current_pos.disaster_stop_order_id:
            assert client is not None
            try:
                client.cancel_order(order_id=current_pos.disaster_stop_order_id, symbol=SYMBOL, algo=True)
            except ExchangeApiError as exc:
                LOGGER.warning("平仓后撤销旧止损单 %s 失败（请人工核对）: %s", current_pos.disaster_stop_order_id, exc)
        if cfg.is_live and current_pos.partial_tp_order_id and not current_pos.partial_tp_filled:
            assert client is not None
            try:
                client.cancel_order(order_id=current_pos.partial_tp_order_id, symbol=SYMBOL)
            except ExchangeApiError as exc:
                LOGGER.warning("平仓后撤销旧限价止盈单 %s 失败（请人工核对）: %s", current_pos.partial_tp_order_id, exc)
        current_pos = None
        save_active_position(mode, None, db_path)

    # 2. 需要开仓（OPEN_LONG / OPEN_SHORT / REVERSE_LONG / REVERSE_SHORT）
    if decision.action in ("OPEN_LONG", "OPEN_SHORT", "REVERSE_LONG", "REVERSE_SHORT"):
        assert decision.open_side and decision.open_quantity and decision.open_reason
        assert decision.open_invalidation is not None
        open_order_side = "BUY" if decision.open_side == "LONG" else "SELL"
        suffix = "rev" if decision.action.startswith("REVERSE") else "open"
        cid = _client_order_id(cutoff_utc, suffix)

        if cfg.is_live:
            assert client is not None
            if cfg.min_avail_usdt > 0:
                bal = client.read_usdt_balance()
                avail_usdt = float(bal.get("available", 0.0))
                est_margin = float(decision.open_quantity) * close_price / max(1, LEVERAGE)
                if avail_usdt - est_margin < cfg.min_avail_usdt:
                    msg = (
                        f"可用余额 {avail_usdt:.2f}U 扣预计保证金 {est_margin:.1f}U 后"
                        f"低于留底线 {cfg.min_avail_usdt:.0f}U（P4 优先级），已跳过 {SYMBOL} {decision.open_side} 开仓"
                    )
                    LOGGER.warning(msg)
                    notify_error(cfg, cutoff_utc, msg)
                    execution["skipped_low_avail"] = msg
                    return current_pos, execution
            client.ensure_account_settings(SYMBOL)
            resp = client.place_market_order(
                side=open_order_side,
                position_side=decision.open_side,
                quantity=decision.open_quantity,
                client_order_id=cid,
                reduce_only=False,
                symbol=SYMBOL,
            )
            fill_px = resp["average_price"] or close_price
            exec_qty = Decimal(str(resp["executed_quantity"] or decision.open_quantity))
            fee = fill_px * float(exec_qty) * TAKER_FEE_RATE
            order_rec = {
                "cutoff_utc": cutoff_utc.isoformat(),
                "mode": mode,
                "client_order_id": cid,
                "exchange_order_id": resp.get("order_id"),
                "action": f"开{'多' if decision.open_side == 'LONG' else '空'}",
                "side": open_order_side,
                "quantity": str(exec_qty),
                "price": fill_px,
                "fee": fee,
                "realized_pnl": None,
                "reason": decision.open_reason,
                "status": resp.get("status") or "FILLED",
            }
        else:
            fill_px = close_price
            exec_qty = decision.open_quantity
            fee = fill_px * float(exec_qty) * TAKER_FEE_RATE
            set_dry_cash(get_dry_cash(db_path) - fee, db_path)
            order_rec = {
                "cutoff_utc": cutoff_utc.isoformat(),
                "mode": mode,
                "client_order_id": cid,
                "exchange_order_id": "SIM",
                "action": f"开{'多' if decision.open_side == 'LONG' else '空'}",
                "side": open_order_side,
                "quantity": str(exec_qty),
                "price": fill_px,
                "fee": fee,
                "realized_pnl": None,
                "reason": decision.open_reason,
                "status": "SIMULATED",
            }

        record_order(order_rec, db_path)
        execution["opened_order"] = order_rec

        stop_px = compute_disaster_stop_price(decision.open_side, fill_px, cfg.disaster_stop_pct)
        stop_oid: str | None = None
        if stop_px is not None:
            stop_cid = _client_order_id(cutoff_utc, "stop")
            if cfg.is_live:
                assert client is not None
                try:
                    stop_resp = client.place_disaster_stop_order(
                        position_side=decision.open_side,
                        quantity=exec_qty,
                        stop_price=stop_px,
                        client_order_id=stop_cid,
                        symbol=SYMBOL,
                    )
                    stop_oid = stop_resp.get("order_id")
                    execution["disaster_stop_order"] = {
                        **stop_resp,
                        "stop_pct": cfg.disaster_stop_pct,
                    }
                except ExchangeApiError as exc:
                    LOGGER.error("挂盘中灾难硬止损单失败（开仓已成交，请手动挂止损 %.2f）: %s", stop_px, exc)
                    notify_error(cfg, cutoff_utc, f"开仓已成交，但挂盘中灾难硬止损 ({stop_px:.2f}) 失败：{exc}")
                    execution["disaster_stop_order"] = {
                        "status": "FAILED",
                        "stop_price": stop_px,
                        "stop_pct": cfg.disaster_stop_pct,
                        "error": str(exc),
                    }
            else:
                execution["disaster_stop_order"] = {
                    "status": "SIMULATED",
                    "stop_price": stop_px,
                    "stop_pct": cfg.disaster_stop_pct,
                    "client_order_id": stop_cid,
                }

        # 方案 5 稳健均衡版：仅对普通仓 (>= 0.25 ETH，即 0.3 ETH) 挂 +2.0% 限价平半单
        tp_px = compute_partial_tp_price(decision.open_side, fill_px, cfg.partial_tp_pct)
        tp_qty = compute_partial_tp_quantity(exec_qty, PARTIAL_TP_FRACTION, PARTIAL_TP_MIN_QUANTITY)
        tp_oid: str | None = None
        if tp_px is not None and tp_qty is not None:
            tp_cid = _client_order_id(cutoff_utc, "tp")
            if cfg.is_live:
                assert client is not None
                try:
                    tp_resp = client.place_partial_tp_limit_order(
                        position_side=decision.open_side,
                        quantity=tp_qty,
                        tp_price=tp_px,
                        client_order_id=tp_cid,
                        symbol=SYMBOL,
                    )
                    tp_oid = tp_resp.get("order_id")
                    execution["partial_tp_order"] = {
                        **tp_resp,
                        "tp_pct": cfg.partial_tp_pct,
                    }
                except ExchangeApiError as exc:
                    LOGGER.error("挂限价平半止盈单失败（开仓已成交，目标价 %.2f）: %s", tp_px, exc)
                    notify_error(cfg, cutoff_utc, f"开仓已成交，但挂限价平半止盈 ({tp_qty} ETH @ {tp_px:.2f}) 失败：{exc}")
                    execution["partial_tp_order"] = {
                        "status": "FAILED",
                        "tp_price": tp_px,
                        "quantity": str(tp_qty),
                        "tp_pct": cfg.partial_tp_pct,
                        "error": str(exc),
                    }
            else:
                execution["partial_tp_order"] = {
                    "status": "SIMULATED",
                    "tp_price": tp_px,
                    "quantity": str(tp_qty),
                    "tp_pct": cfg.partial_tp_pct,
                    "client_order_id": tp_cid,
                }

        current_pos = ActivePosition(
            side=decision.open_side,
            quantity=exec_qty,
            entry_price=fill_px,
            opened_at=cutoff_utc,
            reason=decision.open_reason,
            invalidation=decision.open_invalidation,
            entry_fee=fee,
            disaster_stop_price=stop_px,
            disaster_stop_order_id=stop_oid,
            partial_tp_price=tp_px if tp_qty is not None else None,
            partial_tp_order_id=tp_oid,
            partial_tp_quantity=tp_qty,
            partial_tp_filled=False,
            breakeven_armed=False,
        )
        save_active_position(mode, current_pos, db_path)

    return current_pos, execution


def run_once(
    cfg: RuntimeConfig,
    *,
    cutoff_utc: datetime | None = None,
    force: bool = False,
    db_path: Path = DB_PATH,
) -> dict:
    """对指定整点（默认刚收盘的最新整点）执行一次完整评估与交易。"""
    _, server_now = read_server_time()
    cutoff = (cutoff_utc or latest_closed_hour(server_now)).astimezone(UTC)

    if not force and has_evaluated(cutoff, db_path):
        LOGGER.info("整点 %s 已评估过，跳过。", cutoff.isoformat())
        return {"skipped": True, "cutoff_utc": cutoff.isoformat()}

    if is_paused(db_path):
        LOGGER.info("系统处于暂停状态，跳过整点 %s。", cutoff.isoformat())
        return {"skipped": True, "paused": True, "cutoff_utc": cutoff.isoformat()}

    client = BinanceFuturesClient(cfg.binance_api_key, cfg.binance_api_secret) if cfg.is_live else None
    signal_hour_start = cutoff - timedelta(hours=1)

    try:
        candles_1h = fetch_closed_1h_candles(cutoff, bars=LOOKBACK_1H_BARS, symbol=SYMBOL)

        # 1m K 线：若启用 WS 优先读本地已收齐数据，不足或关闭 WS 时直接走 REST（不落库 1m）
        sig_start_ms = int(signal_hour_start.timestamp() * 1000)
        sig_end_ms = int(cutoff.timestamp() * 1000)
        if cfg.ws_enabled:
            candles_1m = query_ws_klines_1m(sig_start_ms, sig_end_ms, closed_only=True, path=db_path)
            if len(candles_1m) < MIN_1M_BARS_PER_HOUR:
                LOGGER.info("本地 WS 1m K 线不足（%d 根），降级使用 REST 补齐该小时 1m 数据。", len(candles_1m))
                candles_1m = fetch_hour_1m_candles(signal_hour_start, symbol=SYMBOL)
        else:
            candles_1m = fetch_hour_1m_candles(signal_hour_start, symbol=SYMBOL)
        if len(candles_1m) < MIN_1M_BARS_PER_HOUR:
            raise ExchangeApiError(
                f"信号小时 1m K 线不完整（仅 {len(candles_1m)} 根，至少需要 {MIN_1M_BARS_PER_HOUR} 根）。"
            )

        # 为 COMBO_B2「脉冲回踩确认」按需获取上一小时 (cutoff - 2h ~ cutoff - 1h) 的 1m K 线
        prev_hour_start = signal_hour_start - timedelta(hours=1)
        prev_start_ms = int(prev_hour_start.timestamp() * 1000)
        candles_1m_prev = (
            query_ws_klines_1m(prev_start_ms, sig_start_ms, closed_only=True, path=db_path)
            if cfg.ws_enabled
            else []
        )
        if len(candles_1m_prev) < MIN_1M_BARS_PER_HOUR and needs_prev_hour_1m_check(candles_1h):
            LOGGER.info("满足脉冲回踩几何条件，走 REST 获取上小时 1m 数据。")
            candles_1m_prev = fetch_hour_1m_candles(prev_hour_start, symbol=SYMBOL)

        active_before = load_active_position(cfg.mode, db_path)
        dry_stop_order: dict | None = None
        if cfg.is_live:
            assert client is not None
            active_before = _reconcile_live_position(client, active_before, cutoff, db_path=db_path, cfg=cfg)
        else:
            active_before, dry_stop_order = _check_dry_run_disaster_stop(
                active_before, candles_1m, cutoff, db_path=db_path
            )

        vol_gate = collect_volatility_gate(
            cutoff,
            candles_1h,
            enabled=cfg.dvol_gate_enabled,
            currency="ETH",
            symbol=SYMBOL,
            proxy=cfg.dvol_proxy,
        )
        decision = evaluate_hour(
            candles_1h,
            candles_1m,
            active_before,
            candles_1m_prev_hour=candles_1m_prev,
            vol_gate=vol_gate,
        )
        news = collect_hourly_news(cfg, cutoff)
        order_book = None
        if cfg.orderbook_enabled:
            try:
                ws_book = load_ws_latest_book(db_path) if cfg.ws_enabled else None
                if ws_book and ws_book.get("timestamp_utc"):
                    age = (datetime.now(UTC) - datetime.fromisoformat(ws_book["timestamp_utc"])).total_seconds()
                    if age <= 30:
                        order_book = ws_book
                if order_book is None:
                    import asyncio
                    try:
                        order_book = asyncio.run(fetch_one_ws_depth20(symbol=SYMBOL, timeout=6.0))
                    except Exception:  # noqa: BLE001
                        order_book = fetch_order_book_snapshot(SYMBOL)
                save_order_book_snapshot(order_book, cutoff_utc=cutoff.isoformat(), path=db_path)
            except Exception as ob_exc:  # noqa: BLE001
                LOGGER.warning("盘口快照抓取跳过（不阻塞交易）: %s", ob_exc)
        close_price = candles_1h[-1].close

        active_after, execution = _execute_decision(
            cfg, client, cutoff, close_price, active_before, decision, db_path=db_path
        )
        if dry_stop_order is not None and execution.get("closed_order") is None:
            execution["closed_order"] = dry_stop_order

        record = {
            "cutoff_utc": cutoff.isoformat(),
            "mode": cfg.mode,
            "evaluated_at": datetime.now(UTC).isoformat(),
            "close_price": close_price,
            "daily_direction": decision.daily_direction,
            "raw_signal_reason": decision.raw_signal.reason if decision.raw_signal else None,
            "max_1m_body_pct": decision.pulse.max_body_pct,
            "max_1m_range_pct": decision.pulse.max_range_pct,
            "has_pulse": decision.pulse.has_pulse,
            "action": decision.action,
            "filter_note": decision.filter_note,
            "exit_note": decision.exit_note,
            "decision": decision.to_dict(),
            "position_before": active_before.to_dict() if active_before else None,
            "position_after": active_after.to_dict() if active_after else None,
            "execution": execution,
            "news": news,
            "error": None,
        }
        save_hourly_run(record, db_path)
        set_state("last_heartbeat", {"time": datetime.now(UTC).isoformat(), "mode": cfg.mode, "cutoff": cutoff.isoformat()}, db_path)

        if decision.action not in ("HOLD_FLAT", "HOLD_POSITION"):
            notify_trade_event(
                cfg,
                cutoff_utc=cutoff,
                action=decision.action,
                decision_dict=decision.to_dict(),
                execution=execution,
                news=news,
                order_book=order_book,
            )

        vol_tag = ""
        if vol_gate.enabled:
            if vol_gate.dvol is not None and vol_gate.rv7 is not None and vol_gate.dvol_pct_60d is not None:
                vol_tag = (
                    f" | DVOL={vol_gate.dvol:.1f}(P{vol_gate.dvol_pct_60d * 100:.0f}) "
                    f"RV7={vol_gate.rv7:.1f} {'PASS' if vol_gate.allow_entry else 'BLOCK'}"
                )
            elif vol_gate.rv7 is not None and vol_gate.rv7_pct_60d is not None:
                vol_tag = (
                    f" | RV7降级={vol_gate.rv7:.1f}(P{vol_gate.rv7_pct_60d * 100:.0f}) "
                    f"{'PASS' if vol_gate.allow_entry else 'BLOCK'}"
                )

        LOGGER.info(
            "[%s] %s | 收盘 %.2f | 1m最大实体 %.2f%%%s | 动作=%s | %s",
            cfg.mode,
            cutoff.astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M"),
            close_price,
            decision.pulse.max_body_pct,
            vol_tag,
            decision.action,
            decision.filter_note,
        )
        return record

    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("整点 %s 评估失败: %s", cutoff.isoformat(), exc)
        notify_error(cfg, cutoff, str(exc))
        raise


def _acquire_lock(lock_path: Path = LOCK_PATH):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import msvcrt

        fh = open(lock_path, "a+", encoding="utf-8")
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            fh.close()
            raise RuntimeError("已有 eth_pulse_live 守护进程正在运行，拒绝重复启动。") from None
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    else:
        import fcntl

        fh = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise RuntimeError("已有 eth_pulse_live 守护进程正在运行，拒绝重复启动。") from None
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        return fh


def run_loop(cfg: RuntimeConfig, stop_event: Event | None = None) -> None:
    """常驻主循环：每小时整点后 CLOSE_DELAY 秒自动执行一次评估。"""
    lock_handle = _acquire_lock()
    stop = stop_event or Event()
    LOGGER.info("eth_pulse_live 启动成功 | 模式=%s | 标的=%s", cfg.mode, SYMBOL)
    set_state(
        "worker_info",
        {"mode": cfg.mode, "pid": os.getpid(), "started_at": datetime.now(UTC).isoformat()},
    )

    if cfg.ws_enabled:
        # 启动后台 WebSocket 采集线程（实时接收 1m K 线 + 20 档盘口，0 REST 权重，不受 REST 418 影响）
        start_ws_feed_thread(stop, symbol=SYMBOL)
    else:
        LOGGER.info("精简模式：已关闭后台 WebSocket 1m/盘口采集（整点按需走 REST 拉取 1m 脉冲）。")

    if cfg.is_live:
        try:
            client = BinanceFuturesClient(cfg.binance_api_key, cfg.binance_api_secret)
            sym_cfg = client.ensure_account_settings(SYMBOL)
            mode_label = "双向持仓" if sym_cfg.get("hedge_mode") else "单向持仓"
            LOGGER.info("币安账户校验通过：%s · %s · %dx", mode_label, sym_cfg["margin_type"], sym_cfg["leverage"])
            set_state("account_check", {"ok": True, "config": sym_cfg, "checked_at": datetime.now(UTC).isoformat()})
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("启动时币安账户自检失败（守护进程继续运行，开仓前会再次校验）: %s", exc)
            set_state("account_check", {"ok": False, "error": str(exc), "checked_at": datetime.now(UTC).isoformat()})

    try:
        while not stop.is_set():
            now = datetime.now(UTC)
            current_hour = latest_closed_hour(now)
            trigger_at = current_hour + CLOSE_DELAY

            if now >= trigger_at and not has_evaluated(current_hour):
                try:
                    run_once(cfg, cutoff_utc=current_hour)
                except Exception:  # noqa: BLE001
                    # 单次失败等待 30 秒重试，最多重试至该小时第 10 分钟
                    if now < current_hour + timedelta(minutes=10):
                        stop.wait(30)
                        continue
            next_hour = current_hour + timedelta(hours=1)
            wait_sec = max(5.0, min(60.0, (next_hour + CLOSE_DELAY - datetime.now(UTC)).total_seconds()))
            stop.wait(wait_sec)
    finally:
        lock_handle.close()
