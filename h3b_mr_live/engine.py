"""H3b 4h 顺势回调均值回归核心执行引擎（支持 DRY_RUN 完整模拟与 LIVE 实盘双单闭环）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import time

from .config import (
    CLOSE_DELAY,
    DISPLAY_ZONE,
    MAKER_FEE_RATE,
    MAX_HOLD_HOURS,
    POLL_INTERVAL_SECONDS,
    RuntimeConfig,
    TAKER_FEE_RATE,
)
from .exchange import BinanceFuturesClient, ExchangeApiError
from .notify import send_wecom
from .storage import ManagedPosition, Storage
from .strategy import compute_order_quantity, evaluate_4h_bars

STEP_4H_MS = 4 * 3_600_000


def _fmt_bj(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=UTC).astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M")


def _next_4h_trigger_utc(now_utc: datetime) -> datetime:
    epoch = int(now_utc.timestamp())
    step = 4 * 3600
    next_boundary = ((epoch // step) + 1) * step
    return datetime.fromtimestamp(next_boundary, tz=UTC) + CLOSE_DELAY


class H3bEngine:
    def __init__(self, cfg: RuntimeConfig, storage: Storage | None = None, client: BinanceFuturesClient | None = None) -> None:
        self.cfg = cfg
        self.storage = storage or Storage()
        self.client = client or BinanceFuturesClient(cfg.binance_api_key, cfg.binance_api_secret)
        self._active_symbols: tuple[str, ...] = cfg.symbols
        self._pool_refreshed_at_ms: int = 0

    def resolve_active_symbols(self, force_refresh: bool = False) -> tuple[str, ...]:
        """获取当前生效的标的池（动态 Top N 模式每 24h 刷新并持久化；异常时回退上次缓存或兜底池）。"""
        if self.cfg.dynamic_top_n <= 0:
            self._active_symbols = self.cfg.symbols
            return self._active_symbols

        now_ms = int(time.time() * 1000)
        ttl_ms = self.cfg.pool_refresh_hours * 3_600_000

        if not force_refresh and self._pool_refreshed_at_ms > 0 and (now_ms - self._pool_refreshed_at_ms) < ttl_ms:
            return self._active_symbols

        if not force_refresh and self._pool_refreshed_at_ms == 0:
            cached = self.storage.get_kv("active_pool")
            if (
                isinstance(cached, dict)
                and cached.get("top_n") == self.cfg.dynamic_top_n
                and float(cached.get("min_daily_vol_usd", -1)) == self.cfg.min_daily_vol_usd
                and isinstance(cached.get("symbols"), list)
                and len(cached["symbols"]) > 0
                and (now_ms - int(cached.get("refreshed_at_ms", 0))) < ttl_ms
            ):
                self._active_symbols = tuple(str(s) for s in cached["symbols"])
                self._pool_refreshed_at_ms = int(cached["refreshed_at_ms"])
                return self._active_symbols

        try:
            ranked = self.client.fetch_dynamic_top_symbols(
                top_n=self.cfg.dynamic_top_n,
                min_daily_vol_usd=self.cfg.min_daily_vol_usd,
                min_listing_days=self.cfg.min_listing_days,
                exclude_symbols=self.cfg.exclude_symbols,
            )
            if ranked:
                syms = tuple(sym for sym, _ in ranked)
                self._active_symbols = syms
                self._pool_refreshed_at_ms = now_ms
                self.storage.set_kv(
                    "active_pool",
                    {
                        "symbols": list(syms),
                        "top_n": self.cfg.dynamic_top_n,
                        "min_daily_vol_usd": self.cfg.min_daily_vol_usd,
                        "refreshed_at_ms": now_ms,
                        "refreshed_at_bj": _fmt_bj(now_ms),
                        "avg_daily_vol_m": {sym: round(vol / 1e6, 1) for sym, vol in ranked},
                    },
                )
                self._log(
                    f"刷新动态币池 Top {len(syms)} (30d日均>={self.cfg.min_daily_vol_usd/1e8:.1f}亿U): {','.join(syms)}"
                )
            else:
                self._log("动态币池刷新返回空列表，继续沿用当前币池")
        except Exception as exc:
            self._log(f"动态币池刷新失败({exc})，继续沿用当前币池: {','.join(self._active_symbols)}")

        return self._active_symbols

    def _log(self, msg: str) -> None:
        now_bj = datetime.now(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{now_bj}] [{self.cfg.mode}] {msg}", flush=True)

    def _calc_pnl_usd(self, pos: ManagedPosition, exit_price: float, reason: str) -> float:
        qty = float(Decimal(pos.quantity))
        gross = (exit_price - pos.entry_price) * qty if pos.side == "LONG" else (pos.entry_price - exit_price) * qty
        exit_fee_rate = MAKER_FEE_RATE if reason == "tp" else TAKER_FEE_RATE
        fee = pos.entry_price * qty * TAKER_FEE_RATE + exit_price * qty * exit_fee_rate
        return gross - fee

    def reconcile_positions(self) -> None:
        """每 60s 检查已有持仓：止盈/止损成交对账、残留挂单清理、72h 超时强平。"""
        now_ms = int(time.time() * 1000)
        for pos in self.storage.list_open_positions():
            try:
                latest_px = self.client.fetch_latest_price(pos.symbol)
            except ExchangeApiError as exc:
                self._log(f"{pos.symbol} 对账拉价失败: {exc}")
                continue

            if self.cfg.is_live:
                try:
                    ex_pos = self.client.get_exchange_position(pos.symbol)
                except ExchangeApiError as exc:
                    self._log(f"{pos.symbol} 查询交易所持仓失败: {exc}")
                    continue

                if ex_pos is None:
                    # 已被交易所止盈单或止损单平仓，撤销残留的另一张单
                    self.client.cancel_order(symbol=pos.symbol, order_id=pos.tp_order_id, algo=False)
                    self.client.cancel_order(symbol=pos.symbol, order_id=pos.sl_order_id, algo=True)
                    dist_tp = abs(latest_px - pos.tp_price)
                    dist_sl = abs(latest_px - pos.sl_price)
                    reason = "tp" if dist_tp <= dist_sl else "sl"
                    est_exit = pos.tp_price if reason == "tp" else pos.sl_price
                    pnl_usd = self._calc_pnl_usd(pos, est_exit, reason)
                    self.storage.close_position_record(pos, est_exit, pnl_usd, reason, now_ms)
                    self._log(f"{pos.symbol} 交易所已平仓({reason}) 估算价={est_exit:.4g} 净盈亏={pnl_usd:+.2f}U")
                    send_wecom(
                        self.cfg.wecom_webhook_url,
                        f"{pos.symbol} 平仓完成（{'止盈' if reason == 'tp' else '硬止损'}）",
                        [
                            f"方向：{pos.side} | 数量：{pos.quantity}",
                            f"开仓：{pos.entry_price:.4g} -> 平仓：{est_exit:.4g}",
                            f"估算净盈亏：{pnl_usd:+.2f} U",
                        ],
                    )
                    continue

                if now_ms >= pos.deadline_ms:
                    self.client.cancel_order(symbol=pos.symbol, order_id=pos.tp_order_id, algo=False)
                    self.client.cancel_order(symbol=pos.symbol, order_id=pos.sl_order_id, algo=True)
                    close_side = "SELL" if pos.side == "LONG" else "BUY"
                    cid = f"h3b_to_{pos.symbol}_{now_ms // 1000}"[:32]
                    res = self.client.place_market_order(
                        symbol=pos.symbol,
                        side=close_side,
                        position_side=pos.side,
                        quantity=ex_pos["qty"],
                        reduce_only=True,
                        client_order_id=cid,
                    )
                    exit_px = res["avg_price"]
                    pnl_usd = self._calc_pnl_usd(pos, exit_px, "timeout")
                    self.storage.close_position_record(pos, exit_px, pnl_usd, "timeout", now_ms)
                    self._log(f"{pos.symbol} 满 72h 超时市价平仓 exit={exit_px:.4g} 净盈亏={pnl_usd:+.2f}U")
                    send_wecom(
                        self.cfg.wecom_webhook_url,
                        f"{pos.symbol} 满 {MAX_HOLD_HOURS}h 超时平仓",
                        [
                            f"方向：{pos.side} | 数量：{pos.quantity}",
                            f"开仓：{pos.entry_price:.4g} -> 平仓：{exit_px:.4g}",
                            f"净盈亏：{pnl_usd:+.2f} U",
                        ],
                    )
            else:
                # DRY_RUN 模拟止盈、硬止损、72h 超时
                hit_sl = (pos.side == "LONG" and latest_px <= pos.sl_price) or (
                    pos.side == "SHORT" and latest_px >= pos.sl_price
                )
                hit_tp = (pos.side == "LONG" and latest_px >= pos.tp_price) or (
                    pos.side == "SHORT" and latest_px <= pos.tp_price
                )
                reason = "sl" if hit_sl else ("tp" if hit_tp else ("timeout" if now_ms >= pos.deadline_ms else None))
                if reason is not None:
                    exit_px = pos.sl_price if reason == "sl" else (pos.tp_price if reason == "tp" else latest_px)
                    pnl_usd = self._calc_pnl_usd(pos, exit_px, reason)
                    self.storage.close_position_record(pos, exit_px, pnl_usd, reason, now_ms)
                    self._log(f"[DRY_RUN] {pos.symbol} 模拟平仓({reason}) exit={exit_px:.4g} 净盈亏={pnl_usd:+.2f}U")

    def evaluate_once(self) -> list[dict]:
        """两阶段评估最新已收盘 4h K 线：先全池计算信号，再按 |Z-Score| 降序择优开仓（含单边槽位风控）。"""
        self.reconcile_positions()
        active_symbols = self.resolve_active_symbols()
        results: list[dict] = []
        triggered: list[tuple[int, str, object]] = []

        # Phase 1: 全池拉取 4h K 线并计算信号
        for idx, sym in enumerate(active_symbols):
            try:
                bars = self.client.fetch_closed_4h_bars(sym)
                ev = evaluate_4h_bars(sym, bars)
            except Exception as exc:
                self._log(f"{sym} 评估异常: {exc}")
                results.append({"symbol": sym, "action": "ERROR", "note": str(exc)})
                continue

            if self.storage.has_evaluated_bar(ev.bar_close_ms, sym):
                self._log(f"{sym} 该 4h K 线({_fmt_bj(ev.bar_close_ms)})已评估过，跳过重复执行")
                results.append({"symbol": sym, "action": "ALREADY_EVALUATED", "z": ev.z_score, "note": ev.note})
                continue

            if ev.side is not None and ev.sl_pct is not None and ev.sl_price is not None and ev.tp_price is not None:
                triggered.append((idx, sym, ev))
            else:
                self.storage.log_eval(
                    ev.bar_close_ms, sym, ev.close, ev.ema60, ev.ma20, ev.z_score, ev.atr14, "NO_SIGNAL", ev.note
                )
                self._log(f"{sym:<12} close={ev.close:.4g} EMA60={ev.ema60:.4g} MA20={ev.ma20:.4g} Z={ev.z_score:+.2f} -> NO_SIGNAL | {ev.note}")
                results.append({"symbol": sym, "action": "NO_SIGNAL", "z": ev.z_score, "note": ev.note})

        # Phase 2: 触发信号按 |Z-Score| 降序择优（同 |Z| 时按币池原顺序决胜）
        triggered.sort(key=lambda item: (-abs(item[2].z_score), item[0]))

        for _idx, sym, ev in triggered:
            open_positions = self.storage.list_open_positions()
            same_side_cnt = sum(1 for p in open_positions if p.side == ev.side)
            if any(p.symbol == sym for p in open_positions):
                action = "SKIP_ALREADY_OPEN"
                note = f"{ev.note} | 已有持仓跳过"
            elif len(open_positions) >= self.cfg.max_slots:
                action = "SKIP_MAX_SLOTS"
                note = f"{ev.note} | 持仓已达总上限 max_slots={self.cfg.max_slots}，跳过"
            elif self.cfg.max_per_side > 0 and same_side_cnt >= self.cfg.max_per_side:
                action = "SKIP_MAX_PER_SIDE"
                note = f"{ev.note} | {ev.side} 单边持仓已达上限 max_per_side={self.cfg.max_per_side}，跳过"
            else:
                filt = self.client.get_symbol_filter(sym)
                qty, notional, q_note = compute_order_quantity(
                    ev.close, ev.sl_pct, self.cfg.risk_usd, self.cfg.max_notional_usd, filt
                )
                if qty is None:
                    action = "SKIP_SIZE"
                    note = f"{ev.note} | {q_note}"
                else:
                    action, note = self._open_position(
                        sym, ev.side, qty, ev.close, notional, ev.sl_pct, ev.sl_price, ev.tp_price, ev.note
                    )

            self.storage.log_eval(
                ev.bar_close_ms, sym, ev.close, ev.ema60, ev.ma20, ev.z_score, ev.atr14, action, note
            )
            self._log(f"{sym:<12} close={ev.close:.4g} EMA60={ev.ema60:.4g} MA20={ev.ma20:.4g} Z={ev.z_score:+.2f} -> {action} | {note}")
            results.append({"symbol": sym, "action": action, "z": ev.z_score, "note": note})

        return results

    def _open_position(
        self,
        symbol: str,
        side: str,
        qty: Decimal,
        ref_price: float,
        notional: float,
        sl_pct: float,
        sl_price: float,
        tp_price: float,
        signal_note: str,
    ) -> tuple[str, str]:
        now_ms = int(time.time() * 1000)
        deadline_ms = now_ms + MAX_HOLD_HOURS * 3_600_000

        if not self.cfg.is_live:
            pos = ManagedPosition(
                symbol=symbol, side=side, quantity=str(qty), entry_price=ref_price,
                notional_usd=notional, sl_pct=sl_pct, sl_price=sl_price, tp_price=tp_price,
                opened_at_ms=now_ms, deadline_ms=deadline_ms, mode="DRY_RUN",
            )
            self.storage.save_open_position(pos)
            return f"DRY_OPEN_{side}", f"{signal_note} | 模拟开仓 qty={qty} 名义={notional:.1f}U TP={tp_price:.4g} SL={sl_price:.4g}"

        # LIVE 模式安全检查 1：若交易所已有非本策略持仓，绝不撞单
        ex_pos = self.client.get_exchange_position(symbol)
        if ex_pos is not None:
            msg = f"交易所 {symbol} 已存在外部持仓({ex_pos['side']} {ex_pos['qty']})，为防冲突已跳过"
            send_wecom(self.cfg.wecom_webhook_url, f"{symbol} 跳过开仓（外部持仓冲突）", [msg])
            return "SKIP_EXTERNAL_POS", msg

        # LIVE 模式安全检查 2：可用余额安全垫（防止吃穿主账户公共保证金池）
        if self.cfg.min_avail_usdt > 0:
            avail_usdt = self.client.get_available_balance("USDT")
            est_margin = notional / max(1, self.cfg.leverage)
            if avail_usdt - est_margin < self.cfg.min_avail_usdt:
                msg = (
                    f"可用余额 {avail_usdt:.2f}U 扣预计保证金 {est_margin:.1f}U 后"
                    f"低于安全垫 {self.cfg.min_avail_usdt:.0f}U，已跳过 {symbol} {side}"
                )
                send_wecom(self.cfg.wecom_webhook_url, f"{symbol} 跳过开仓（可用余额不足）", [msg])
                return "SKIP_LOW_AVAIL", msg

        # 每次实盘开仓前重新确保保证金模式与杠杆（防止空仓期间被其他策略如 funding_snipe 改为逐仓 5x）
        self.client.ensure_symbol_settings(symbol, self.cfg.margin_type, self.cfg.leverage)

        order_side = "BUY" if side == "LONG" else "SELL"
        ts_sec = now_ms // 1000
        open_res = self.client.place_market_order(
            symbol=symbol, side=order_side, position_side=side, quantity=qty,
            reduce_only=False, client_order_id=f"h3b_op_{symbol}_{ts_sec}"[:32],
        )
        fill_px = open_res["avg_price"]
        exec_qty = open_res["executed_qty"]
        actual_sl = fill_px * (1.0 - sl_pct) if side == "LONG" else fill_px * (1.0 + sl_pct)

        tp_res = self.client.place_tp_limit_order(
            symbol=symbol, position_side=side, quantity=exec_qty, tp_price=tp_price,
            client_order_id=f"h3b_tp_{symbol}_{ts_sec}"[:32],
        )
        sl_res = self.client.place_sl_stop_market(
            symbol=symbol, position_side=side, quantity=exec_qty, stop_price=actual_sl,
            client_order_id=f"h3b_sl_{symbol}_{ts_sec}"[:32],
        )

        pos = ManagedPosition(
            symbol=symbol, side=side, quantity=str(exec_qty.normalize()), entry_price=fill_px,
            notional_usd=float(exec_qty) * fill_px, sl_pct=sl_pct,
            sl_price=sl_res["stop_price"], tp_price=tp_res["tp_price"],
            opened_at_ms=now_ms, deadline_ms=deadline_ms,
            tp_order_id=tp_res["order_id"], sl_order_id=sl_res["order_id"], mode="LIVE",
        )
        self.storage.save_open_position(pos)
        send_wecom(
            self.cfg.wecom_webhook_url,
            f"实盘开仓 {symbol} {side}",
            [
                f"成交价：{fill_px:.4g} | 数量：{pos.quantity}（名义 {pos.notional_usd:.1f} U）",
                f"限价止盈(MA20)：{pos.tp_price:.4g} | 原生硬止损({sl_pct*100:.2f}%)：{pos.sl_price:.4g}",
                f"风险预算：{self.cfg.risk_usd:.1f} U | 最迟平仓：{_fmt_bj(deadline_ms)}",
            ],
        )
        return f"LIVE_OPEN_{side}", f"实盘已开仓 fill={fill_px:.4g} qty={pos.quantity} TP={pos.tp_price:.4g} SL={pos.sl_price:.4g}"

    def run_forever(self) -> None:
        active_symbols = self.resolve_active_symbols()
        side_desc = f"单边<={self.cfg.max_per_side}" if self.cfg.max_per_side > 0 else "单边不限"
        pool_mode = (
            f"动态Top{self.cfg.dynamic_top_n}(30d日均>={self.cfg.min_daily_vol_usd/1e8:.1f}亿U)"
            if self.cfg.dynamic_top_n > 0
            else "静态池"
        )
        self._log(
            f"启动 H3b 守护进程 | {pool_mode} 标的={','.join(active_symbols)} | "
            f"R={self.cfg.risk_usd}U 上限={self.cfg.max_notional_usd}U max_slots={self.cfg.max_slots} ({side_desc}) "
            f"{self.cfg.margin_type} {self.cfg.leverage}x 留底={self.cfg.min_avail_usdt:.0f}U"
        )
        send_wecom(
            self.cfg.wecom_webhook_url,
            f"服务已启动（{self.cfg.mode}）",
            [
                f"标的池（{pool_mode}）：{', '.join(active_symbols)}",
                f"仓位：R={self.cfg.risk_usd}U | 名义上限={self.cfg.max_notional_usd}U | 总槽位 {self.cfg.max_slots}（{side_desc}）| {self.cfg.margin_type} {self.cfg.leverage}x | 留底 {self.cfg.min_avail_usdt:.0f}U",
            ],
        )
        # 启动时先评估一次最新已收盘 4h K 线
        self.evaluate_once()
        next_trigger = _next_4h_trigger_utc(datetime.now(UTC))
        self._log(f"下次 4h 收盘评估时间：{next_trigger.astimezone(DISPLAY_ZONE).strftime('%Y-%m-%d %H:%M:%S')} (北京时间)")

        while True:
            now_utc = datetime.now(UTC)
            if now_utc >= next_trigger:
                self.evaluate_once()
                next_trigger = _next_4h_trigger_utc(datetime.now(UTC))
                self._log(f"下次 4h 收盘评估时间：{next_trigger.astimezone(DISPLAY_ZONE).strftime('%Y-%m-%d %H:%M:%S')} (北京时间)")
            else:
                self.reconcile_positions()
            sleep_sec = min(POLL_INTERVAL_SECONDS, max(1.0, (next_trigger - datetime.now(UTC)).total_seconds()))
            time.sleep(sleep_sec)
