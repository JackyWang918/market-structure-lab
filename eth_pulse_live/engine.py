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
    LOCK_PATH,
    LOOKBACK_1H_BARS,
    MIN_1M_BARS_PER_HOUR,
    RuntimeConfig,
    SYMBOL,
    TAKER_FEE_RATE,
)
from .exchange import (
    BinanceFuturesClient,
    ExchangeApiError,
    fetch_closed_1h_candles,
    fetch_hour_1m_candles,
    read_server_time,
)
from .news_feed import collect_hourly_news
from .notify import notify_error, notify_trade_event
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
from .strategy import ActivePosition, StrategyDecision, evaluate_hour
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
) -> ActivePosition | None:
    """LIVE 模式下启动/评估前以交易所真实持仓为准对账。"""
    live_positions = client.read_positions(SYMBOL)
    if not live_positions:
        if stored is not None:
            LOGGER.warning("交易所当前已无 %s 持仓，清除本地残留持仓记录。", SYMBOL)
            save_active_position("LIVE", None)
        return None
    if len(live_positions) > 1:
        raise ExchangeApiError("检测到多空双向持仓，当前策略仅支持单向持仓，暂停执行。")
    pos = live_positions[0]
    side = pos["side"]
    qty = Decimal(pos["quantity"])
    entry_px = float(pos["entry_price"])
    if stored is not None and stored.side == side and stored.quantity == qty:
        return stored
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
    )
    save_active_position("LIVE", synced)
    return synced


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
    execution: dict = {"mode": mode, "closed_order": None, "opened_order": None}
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
        current_pos = ActivePosition(
            side=decision.open_side,
            quantity=exec_qty,
            entry_price=fill_px,
            opened_at=cutoff_utc,
            reason=decision.open_reason,
            invalidation=decision.open_invalidation,
            entry_fee=fee,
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

        # 1m K 线优先读本地 WebSocket 已收齐数据，不足时再降级走 REST
        sig_start_ms = int(signal_hour_start.timestamp() * 1000)
        sig_end_ms = int(cutoff.timestamp() * 1000)
        candles_1m = query_ws_klines_1m(sig_start_ms, sig_end_ms, closed_only=True, path=db_path)
        if len(candles_1m) < MIN_1M_BARS_PER_HOUR:
            LOGGER.info("本地 WS 1m K 线不足（%d 根），降级使用 REST 补齐该小时 1m 数据。", len(candles_1m))
            candles_1m = fetch_hour_1m_candles(signal_hour_start, symbol=SYMBOL)
        if len(candles_1m) < MIN_1M_BARS_PER_HOUR:
            raise ExchangeApiError(
                f"信号小时 1m K 线不完整（仅 {len(candles_1m)} 根，至少需要 {MIN_1M_BARS_PER_HOUR} 根）。"
            )

        active_before = load_active_position(cfg.mode, db_path)
        if cfg.is_live:
            assert client is not None
            active_before = _reconcile_live_position(client, active_before, cutoff)

        decision = evaluate_hour(candles_1h, candles_1m, active_before)
        news = collect_hourly_news(cfg, cutoff)
        order_book = None
        try:
            ws_book = load_ws_latest_book(db_path)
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

        LOGGER.info(
            "[%s] %s | 收盘 %.2f | 1m最大实体 %.2f%% | 动作=%s | %s",
            cfg.mode,
            cutoff.astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M"),
            close_price,
            decision.pulse.max_body_pct,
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

    # 先启动后台 WebSocket 采集线程（实时接收 1m K 线 + 20 档盘口，0 REST 权重，不受 REST 418 影响）
    start_ws_feed_thread(stop, symbol=SYMBOL)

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
