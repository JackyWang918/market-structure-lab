"""1h 山寨破位纯空引擎（支持 DRY_RUN 模拟与 LIVE 实盘：整点 +35s 扫描信号 + 每 60s 对账与移动止损）。"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from time import sleep
import time

from .config import CLOSE_DELAY, DISPLAY_ZONE, POLL_INTERVAL_SECONDS, RuntimeConfig
from .exchange import (
    DonchianFuturesClient,
    ExchangeApiError,
    _make_session,
    evaluate_eth_macro_vol_gate,
    fetch_closed_1h_bars,
    fetch_closed_4h_closes,
    fetch_premium_index_map,
    fetch_top_universe_symbols,
    round_qty_down,
)
from .notify import send_wecom
from .storage import (
    OpenPosition,
    close_position_and_record,
    get_realized_summary,
    get_state,
    load_open_positions,
    open_db,
    record_scan_log,
    set_state,
    upsert_open_position,
)
from .strategy import (
    ShortSignal,
    calc_short_unrealized_pnl,
    compute_initial_short_stop,
    evaluate_short_signal,
    is_short_stop_hit,
    select_entries,
    update_short_trailing_stop,
)


def _persist_runtime_meta(cfg: RuntimeConfig) -> None:
    meta = {
        "mode": cfg.mode,
        "initial_capital_usd": cfg.initial_capital_usd,
        "slot_notional_usd": cfg.slot_notional_usd,
        "max_slots": cfg.max_slots,
        "same_bar_max_entries": cfg.same_bar_max_entries,
        "target_leverage": cfg.target_leverage,
        "margin_type": cfg.margin_type,
        "top_n": cfg.top_n,
        "donchian_len": cfg.donchian_len,
        "trail_atr": cfg.trail_atr,
        "sl_atr": cfg.sl_atr,
        "exclude_count": len(cfg.exclude_symbols),
    }
    set_state("runtime_meta", json.dumps(meta, ensure_ascii=False), path=cfg.db_path)


def _fmt_bj(dt: datetime) -> str:
    return dt.astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M:%S")


def current_hour_key(now_utc: datetime) -> str:
    return now_utc.strftime("%Y-%m-%dT%H:00Z")


def current_funding_slot(now_utc: datetime) -> str:
    slot_hour = (now_utc.hour // 8) * 8
    return now_utc.strftime(f"%Y-%m-%dT{slot_hour:02d}Z")


def is_hourly_scan_due(now_utc: datetime, last_hour_key: str) -> tuple[bool, str]:
    hk = current_hour_key(now_utc)
    if hk == last_hour_key:
        return False, hk
    hour_dt = now_utc.replace(minute=0, second=0, microsecond=0)
    return (now_utc >= hour_dt + CLOSE_DELAY), hk


def _calc_hold_hours(opened_at_iso: str, now_utc: datetime) -> float:
    try:
        dt = datetime.fromisoformat(opened_at_iso)
        return max(0.0, (now_utc - dt).total_seconds() / 3600.0)
    except Exception:
        return 0.0


def _iso_to_ms(iso_str: str, fallback_ms: int) -> int:
    try:
        return int(datetime.fromisoformat(iso_str).timestamp() * 1000)
    except Exception:
        return fallback_ms


def _record_live_equity_state(client: DonchianFuturesClient, now_iso: str, db_path) -> float | None:
    try:
        acc = client.get_account_summary()
        mb = float(acc.get("margin_balance", 0.0))
        if mb > 0:
            set_state("live_equity_usd", f"{mb:.8f}", path=db_path)
            set_state("live_equity_at", now_iso, path=db_path)
            return mb
    except ExchangeApiError:
        pass
    return None


def _make_live_client(cfg: RuntimeConfig) -> DonchianFuturesClient:
    if not cfg.binance_api_key or not cfg.binance_api_secret:
        raise RuntimeError("LIVE 模式缺少 DONCHIAN_BINANCE_API_KEY / HONEY_BINANCE_API_KEY 配置")
    return DonchianFuturesClient(cfg.binance_api_key, cfg.binance_api_secret, proxy=cfg.proxy)


def _cid(prefix: str, symbol: str) -> str:
    clean_sym = "".join(ch for ch in symbol if ch.isalnum())[:12]
    return f"dc_{prefix}_{clean_sym}_{int(time.time() * 1000) % 10_000_000}"


def _reconcile_live_positions(
    cfg: RuntimeConfig,
    client: DonchianFuturesClient,
    open_positions: dict[str, OpenPosition],
    prem_map: dict[str, tuple[float, float]],
    now_utc: datetime,
    now_iso: str,
    *,
    settle_funding: bool = False,
    sync_funding: bool = False,
    send_notify: bool = True,
) -> list[str]:
    """实盘持仓对账：检测服务端止损成交、执行 72h 超时市价平仓、推进移动止损条件单与真实资费同步。"""
    if not open_positions:
        return []

    ex_positions = client.get_all_short_positions()
    closed_strs: list[str] = []
    now_ms = int(now_utc.timestamp() * 1000)
    want_funding_sync = sync_funding or settle_funding

    for sym, pos in list(open_positions.items()):
        hold_h = _calc_hold_hours(pos.opened_at, now_utc)
        opened_ms = _iso_to_ms(pos.opened_at, pos.opened_bar_ms)
        mp, fr = prem_map.get(sym, (pos.last_mark_price or pos.entry_price, 0.0))
        ex_pos = ex_positions.get(sym)

        # 1. 交易所已无空头持仓 -> 服务端硬止损/移动止损已成交（或人工已平）
        if ex_pos is None or ex_pos["side"] != "SHORT":
            exit_px = client.fetch_recent_buy_close_price(sym, pos.opened_bar_ms)
            if exit_px is None or exit_px <= 0:
                exit_px = pos.stop_price if pos.stop_price > 0 else mp
            if hasattr(client, "fetch_funding_fee_sum"):
                real_fr = client.fetch_funding_fee_sum(sym, opened_ms, now_ms)
                if real_fr is not None:
                    pos.funding_pnl_usd = real_fr
            if pos.sl_order_id:
                try:
                    client.cancel_algo_order(pos.sl_order_id)
                except ExchangeApiError:
                    pass
            is_trailed = pos.stop_price < pos.entry_price
            reason = "TRAIL_STOP" if is_trailed else "HARD_STOP"
            net = close_position_and_record(
                pos,
                exit_price=exit_px,
                closed_at=now_iso,
                hold_hours=hold_h,
                taker_fee_rate=cfg.taker_fee_rate,
                reason=reason,
                path=cfg.db_path,
            )
            closed_strs.append(f"{sym}({reason},{net:+.2f}U)")
            print(
                f"[{_fmt_bj(now_utc)}] [实盘平空·{reason}] {sym:12s} @ {exit_px:.6g} "
                f"(SL={pos.stop_price:.6g}) | net={net:+.2f} U",
                flush=True,
            )
            if send_notify:
                send_wecom(
                    cfg.wecom_webhook_url,
                    f"实盘止损已成交：{sym} ({reason})",
                    [
                        f"时间：`{_fmt_bj(now_utc)}`（持仓 `{hold_h:.1f}h`）",
                        f"空单：`{sym}` 入场 `{pos.entry_price:.6g}` → 平仓 `{exit_px:.6g}`（SL `{pos.stop_price:.6g}`）",
                        f"本笔预估净盈亏：**`{net:+.2f} U`**",
                    ],
                    mode=cfg.mode,
                )
            open_positions.pop(sym, None)
            continue

        # 2. 仍在仓 -> 更新标的价格与真实资费流水（兼容 1h/4h/8h 任意结算周期）
        if ex_pos["mark_price"] > 0:
            mp = ex_pos["mark_price"]
        if want_funding_sync:
            real_fr = (
                client.fetch_funding_fee_sum(sym, opened_ms, now_ms)
                if hasattr(client, "fetch_funding_fee_sum")
                else None
            )
            if real_fr is not None:
                pos.funding_pnl_usd = real_fr
            elif settle_funding:
                pos.funding_pnl_usd += (mp * float(ex_pos["qty"])) * fr

        # 3. 检查 72h 超时强平
        if hold_h >= cfg.max_hold_hours:
            if pos.sl_order_id:
                try:
                    client.cancel_algo_order(pos.sl_order_id)
                except ExchangeApiError:
                    pass
            try:
                close_res = client.close_market_short(
                    symbol=sym,
                    quantity=ex_pos["qty"],
                    client_order_id=_cid("to", sym),
                )
                exit_px = close_res["avg_price"]
                if hasattr(client, "fetch_funding_fee_sum"):
                    real_fr = client.fetch_funding_fee_sum(sym, opened_ms, now_ms + 60_000)
                    if real_fr is not None:
                        pos.funding_pnl_usd = real_fr
                net = close_position_and_record(
                    pos,
                    exit_price=exit_px,
                    closed_at=now_iso,
                    hold_hours=hold_h,
                    taker_fee_rate=cfg.taker_fee_rate,
                    reason="TIMEOUT_72H",
                    path=cfg.db_path,
                )
                closed_strs.append(f"{sym}(TIMEOUT,{net:+.2f}U)")
                print(f"[{_fmt_bj(now_utc)}] [实盘平空·超时72h] {sym:12s} @ {exit_px:.6g} | net={net:+.2f} U", flush=True)
                open_positions.pop(sym, None)
                continue
            except ExchangeApiError as exc:
                print(f"[{_fmt_bj(now_utc)}] [实盘超时平仓失败] {sym}: {exc}", flush=True)

        # 4. 推进移动止损（先挂新单再撤旧单，确保任何时刻都不裸奔）
        new_stop, new_low = update_short_trailing_stop(
            current_stop=pos.stop_price,
            lowest_price=pos.lowest_price,
            new_low=mp,
            atr14=pos.atr14,
            trail_atr=cfg.trail_atr,
        )
        pos.lowest_price = new_low
        need_new_sl = (not pos.sl_order_id) or (new_stop < pos.stop_price * (1.0 - cfg.trail_modify_min_pct))
        if need_new_sl:
            target_sl = new_stop if new_stop < pos.stop_price else pos.stop_price
            if target_sl > mp * 1.001:
                try:
                    sl_res = client.place_short_sl_stop_market(
                        symbol=sym,
                        quantity=ex_pos["qty"],
                        stop_price=target_sl,
                        client_order_id=_cid("sl", sym),
                    )
                    old_sl_id = pos.sl_order_id
                    pos.sl_order_id = sl_res["order_id"]
                    pos.stop_price = sl_res["stop_price"]
                    if old_sl_id and old_sl_id != pos.sl_order_id:
                        try:
                            client.cancel_algo_order(old_sl_id)
                        except ExchangeApiError:
                            pass
                    print(
                        f"[{_fmt_bj(now_utc)}] [实盘改挂移动止损] {sym:12s} SL -> {pos.stop_price:.6g} "
                        f"(low={pos.lowest_price:.6g}, algoId={pos.sl_order_id})",
                        flush=True,
                    )
                except ExchangeApiError as exc:
                    print(f"[{_fmt_bj(now_utc)}] [实盘挂/改止损失败] {sym}: {exc}", flush=True)

        pos.last_mark_price = mp
        pos.unrealized_pnl_usd = float(ex_pos["unrealized_pnl"])
        upsert_open_position(pos, path=cfg.db_path)

    return closed_strs


def run_hourly_cycle(cfg: RuntimeConfig, *, force: bool = False, send_notify: bool = True) -> dict:
    """执行一次整点 1h 扫描：先校验现有持仓（止损/移动止损/72h超时），再按 ETH DVOL 门控筛新空单。"""
    now_utc = datetime.now(UTC)
    now_iso = now_utc.isoformat()
    now_ms = int(now_utc.timestamp() * 1000)
    hk = current_hour_key(now_utc)
    last_hk = get_state("last_scan_hour", path=cfg.db_path)

    if not force and hk == last_hk:
        return {"skipped": True, "hour_key": hk}

    session = _make_session(cfg.proxy)
    prem_map = fetch_premium_index_map(cfg.proxy)
    open_positions = load_open_positions(cfg.db_path)
    closed_strs: list[str] = []
    live_client = _make_live_client(cfg) if cfg.mode == "LIVE" else None

    # 1. 先检查已有持仓：LIVE 模式对账交易所持仓与条件单；DRY_RUN 模式按 1h K 线模拟止损/移动止损/超时
    if live_client is not None:
        closed_strs.extend(
            _reconcile_live_positions(
                cfg,
                live_client,
                open_positions,
                prem_map,
                now_utc,
                now_iso,
                settle_funding=False,
                sync_funding=True,
                send_notify=send_notify,
            )
        )
    else:
        for sym, pos in list(open_positions.items()):
            hold_h = _calc_hold_hours(pos.opened_at, now_utc)
            mp = prem_map.get(sym, (pos.last_mark_price or pos.entry_price, 0.0))[0]
            try:
                bars_1h = fetch_closed_1h_bars(session, sym, limit=4, now_ms=now_ms)
                sleep(0.03)
            except Exception:
                bars_1h = []

            last_bar = bars_1h[-1] if bars_1h else None
            bar_high = max(last_bar.high, mp) if last_bar else mp
            bar_low = min(last_bar.low, mp) if last_bar else mp
            is_trailed = pos.stop_price < pos.entry_price

            if is_short_stop_hit(bar_high, pos.stop_price):
                exit_px = pos.stop_price * (1.0 + cfg.stop_slippage)
                reason = "TRAIL_STOP" if is_trailed else "HARD_STOP"
                net = close_position_and_record(
                    pos,
                    exit_price=exit_px,
                    closed_at=now_iso,
                    hold_hours=hold_h,
                    taker_fee_rate=cfg.taker_fee_rate,
                    reason=reason,
                    path=cfg.db_path,
                )
                closed_strs.append(f"{sym}({reason},{net:+.2f}U)")
                print(f"  [平空·{reason}] {sym:12s} @ {exit_px:.6g} (SL={pos.stop_price:.6g}) | net={net:+.2f} U", flush=True)
                open_positions.pop(sym, None)
                continue

            new_stop, new_low = update_short_trailing_stop(
                current_stop=pos.stop_price,
                lowest_price=pos.lowest_price,
                new_low=bar_low,
                atr14=pos.atr14,
                trail_atr=cfg.trail_atr,
            )
            pos.stop_price = new_stop
            pos.lowest_price = new_low

            if hold_h >= cfg.max_hold_hours:
                net = close_position_and_record(
                    pos,
                    exit_price=mp,
                    closed_at=now_iso,
                    hold_hours=hold_h,
                    taker_fee_rate=cfg.taker_fee_rate,
                    reason="TIMEOUT_72H",
                    path=cfg.db_path,
                )
                closed_strs.append(f"{sym}(TIMEOUT,{net:+.2f}U)")
                print(f"  [平空·超时72h] {sym:12s} @ {mp:.6g} | net={net:+.2f} U", flush=True)
                open_positions.pop(sym, None)
                continue

            pos.last_mark_price = mp
            pos.unrealized_pnl_usd = calc_short_unrealized_pnl(pos.entry_price, mp, pos.qty)
            upsert_open_position(pos, path=cfg.db_path)

    # 2. 评估 ETH 宏观波动率双排雷门控（每小时记录状态，门控拦截时跳过新开仓扫描以省流量）
    gate = evaluate_eth_macro_vol_gate(cfg, now_utc)
    pool = fetch_top_universe_symbols(cfg)

    signals: list[ShortSignal] = []
    opened_strs: list[str] = []

    if gate.allow_entry and len(open_positions) < cfg.max_slots:
        need_1h_limit = max(cfg.donchian_len + 10, 80)
        for sym, rank_1 in pool:
            if sym in open_positions:
                continue
            try:
                bars_1h = fetch_closed_1h_bars(session, sym, limit=need_1h_limit, now_ms=now_ms)
                closes_4h = fetch_closed_4h_closes(session, sym, limit=max(cfg.ema_4h_span * 2, 120), now_ms=now_ms)
                sleep(0.04)
            except Exception:
                continue
            sig = evaluate_short_signal(
                symbol=sym,
                vol_rank=rank_1,
                closed_1h=bars_1h,
                closed_4h_closes=closes_4h,
                donchian_len=cfg.donchian_len,
                vol_mult=cfg.vol_mult,
                tbr_max_short=cfg.tbr_max_short,
                ema_4h_span=cfg.ema_4h_span,
            )
            if sig is not None:
                signals.append(sig)

        chosen = select_entries(
            signals,
            active_symbols=set(open_positions),
            max_slots=cfg.max_slots,
            same_bar_max_entries=cfg.same_bar_max_entries,
        )
        if live_client is not None and chosen:
            acc = live_client.get_account_summary()
            avail_usdt = acc["available_balance"]
            ex_pos_map = live_client.get_all_short_positions()
            for sig in chosen:
                if sig.symbol in ex_pos_map:
                    print(f"  [实盘跳过] {sig.symbol} 交易所已有持仓，避免重复开仓", flush=True)
                    continue
                ep_est = prem_map.get(sig.symbol, (sig.close_price, 0.0))[0]
                if ep_est <= 0:
                    continue
                try:
                    filt = live_client.get_symbol_filter(sig.symbol)
                    qty_dec = round_qty_down(cfg.slot_notional_usd / ep_est, filt.step_size)
                    est_notional = float(qty_dec) * ep_est
                    if qty_dec < filt.min_qty or est_notional < filt.min_notional:
                        print(
                            f"  [实盘跳过] {sig.symbol} 下单量 {qty_dec} ({est_notional:.1f}U) 低于最小门槛 "
                            f"(min_qty={filt.min_qty}, min_notional={filt.min_notional})",
                            flush=True,
                        )
                        continue
                    eff_lev = live_client.ensure_symbol_settings(sig.symbol, cfg.margin_type, cfg.target_leverage)
                    need_margin = est_notional / eff_lev
                    if avail_usdt - need_margin < cfg.min_avail_usdt:
                        print(
                            f"  [实盘余额保护] 可用余额 {avail_usdt:.2f}U，开 {sig.symbol} 需 {need_margin:.2f}U "
                            f"(底线 {cfg.min_avail_usdt:.0f}U)，停止本小时新增开仓",
                            flush=True,
                        )
                        break

                    order = live_client.place_market_short(
                        symbol=sig.symbol,
                        quantity=qty_dec,
                        client_order_id=_cid("op", sig.symbol),
                    )
                    ep = order["avg_price"]
                    exec_qty = order["executed_qty"]
                    sl_target = max(compute_initial_short_stop(ep, sig.atr14, cfg.sl_atr), ep * 1.005)
                    try:
                        sl_res = live_client.place_short_sl_stop_market(
                            symbol=sig.symbol,
                            quantity=exec_qty,
                            stop_price=sl_target,
                            client_order_id=_cid("sl", sig.symbol),
                        )
                    except ExchangeApiError as sl_exc:
                        # 绝不允许裸奔空单：挂止损失败立刻市价平仓回滚
                        print(f"  [严重告警] {sig.symbol} 挂止损失败({sl_exc})，立刻市价平仓回滚！", flush=True)
                        try:
                            live_client.close_market_short(
                                symbol=sig.symbol,
                                quantity=exec_qty,
                                client_order_id=_cid("rb", sig.symbol),
                            )
                        except ExchangeApiError as rb_exc:
                            print(f"  [紧急告警] {sig.symbol} 回滚平仓也失败: {rb_exc}", flush=True)
                        if send_notify:
                            send_wecom(
                                cfg.wecom_webhook_url,
                                f"实盘挂止损失败已紧急平仓：{sig.symbol}",
                                [f"原因：`{sl_exc}`"],
                                mode=cfg.mode,
                            )
                        continue

                    real_notional = float(exec_qty) * ep
                    real_margin = real_notional / eff_lev
                    avail_usdt -= real_margin
                    pos = OpenPosition(
                        symbol=sig.symbol,
                        entry_price=ep,
                        stop_price=sl_res["stop_price"],
                        initial_stop_price=sl_res["stop_price"],
                        lowest_price=ep,
                        atr14=sig.atr14,
                        notional_usd=real_notional,
                        qty=float(exec_qty),
                        leverage=eff_lev,
                        margin_usd=real_margin,
                        opened_at=now_iso,
                        opened_bar_ms=sig.bar_open_ms,
                        entry_vol_rank=sig.vol_rank,
                        entry_vol_ratio=sig.vol_ratio,
                        entry_tbr=sig.tbr,
                        funding_pnl_usd=0.0,
                        last_mark_price=ep,
                        unrealized_pnl_usd=0.0,
                        sl_order_id=sl_res["order_id"],
                    )
                    upsert_open_position(pos, path=cfg.db_path)
                    open_positions[sig.symbol] = pos
                    opened_strs.append(
                        f"{sig.symbol}(@{ep:.6g},SL={pos.stop_price:.6g},{eff_lev}x,vol={sig.vol_ratio:.1f}x)"
                    )
                    print(
                        f"  [实盘开空] {sig.symbol:12s} @ {ep:.6g} | {real_notional:.1f}U ({eff_lev}x {cfg.margin_type}) | "
                        f"SL={pos.stop_price:.6g} (algoId={pos.sl_order_id}) | Rank={sig.vol_rank} | vol={sig.vol_ratio:.2f}x",
                        flush=True,
                    )
                except ExchangeApiError as exc:
                    print(f"  [实盘开空失败] {sig.symbol}: {exc}", flush=True)
        else:
            for sig in chosen:
                ep = prem_map.get(sig.symbol, (sig.close_price, 0.0))[0]
                if ep <= 0:
                    continue
                qty = cfg.slot_notional_usd / ep
                sl = compute_initial_short_stop(ep, sig.atr14, cfg.sl_atr)
                margin_usd = cfg.slot_notional_usd / cfg.target_leverage
                pos = OpenPosition(
                    symbol=sig.symbol,
                    entry_price=ep,
                    stop_price=sl,
                    initial_stop_price=sl,
                    lowest_price=ep,
                    atr14=sig.atr14,
                    notional_usd=cfg.slot_notional_usd,
                    qty=qty,
                    leverage=cfg.target_leverage,
                    margin_usd=margin_usd,
                    opened_at=now_iso,
                    opened_bar_ms=sig.bar_open_ms,
                    entry_vol_rank=sig.vol_rank,
                    entry_vol_ratio=sig.vol_ratio,
                    entry_tbr=sig.tbr,
                    funding_pnl_usd=0.0,
                    last_mark_price=ep,
                    unrealized_pnl_usd=0.0,
                )
                upsert_open_position(pos, path=cfg.db_path)
                open_positions[sig.symbol] = pos
                opened_strs.append(
                    f"{sig.symbol}(@{ep:.6g},SL={sl:.6g},vol={sig.vol_ratio:.1f}x,tbr={sig.tbr*100:.0f}%)"
                )
                print(
                    f"  [开空] {sig.symbol:12s} @ {ep:.6g} | {cfg.slot_notional_usd:.0f}U ({cfg.target_leverage}x) | "
                    f"SL={sl:.6g} | Rank={sig.vol_rank} | vol={sig.vol_ratio:.2f}x | tbr={sig.tbr*100:.1f}%",
                    flush=True,
                )

    # 3. 汇总净值并记录小时扫描日志
    refreshed = load_open_positions(cfg.db_path)
    tot_unreal = sum(p.unrealized_pnl_usd + p.funding_pnl_usd for p in refreshed.values())
    est_open_fee = sum(p.notional_usd for p in refreshed.values()) * cfg.taker_fee_rate
    realized = get_realized_summary(cfg.db_path)["net"]
    equity_usd = cfg.initial_capital_usd + realized + tot_unreal - est_open_fee
    if live_client is not None:
        live_eq = _record_live_equity_state(live_client, now_iso, cfg.db_path)
        if live_eq is not None:
            equity_usd = live_eq
    signal_detail = ", ".join(f"{s.symbol}(v{s.vol_ratio:.1f}x,tbr{s.tbr*100:.0f}%)" for s in signals)

    record_scan_log(
        run_at=now_iso,
        hour_key=hk,
        pool_size=len(pool),
        vol_gate_allow=gate.allow_entry,
        vol_gate_source=gate.source,
        vol_gate_reason=gate.reason,
        dvol=gate.dvol,
        rv7=gate.rv7,
        signals_found=len(signals),
        opened_count=len(opened_strs),
        closed_count=len(closed_strs),
        open_count=len(refreshed),
        opened_detail=", ".join(opened_strs),
        closed_detail=", ".join(closed_strs),
        signal_detail=signal_detail,
        realized_pnl_usd=realized,
        unrealized_pnl_usd=tot_unreal,
        equity_usd=equity_usd,
        path=cfg.db_path,
    )
    set_state("last_scan_hour", hk, path=cfg.db_path)
    _persist_runtime_meta(cfg)

    gate_tag = "🟢放行" if gate.allow_entry else "🛑拦截"
    print(
        f"[{_fmt_bj(now_utc)}] 1h 扫描完成 ({hk}) | 池={len(pool)}币 | 门控={gate_tag}({gate.source}) | "
        f"信号={len(signals)} 开={len(opened_strs)} 平={len(closed_strs)} 持={len(refreshed)}/{cfg.max_slots} | "
        f"净值={equity_usd:.2f}U ({equity_usd - cfg.initial_capital_usd:+.2f}U)",
        flush=True,
    )

    # 仅在发生开仓或平仓时推送企微，避免每小时空刷屏
    if send_notify and (opened_strs or closed_strs):
        lines = [
            f"时间：`{_fmt_bj(now_utc)}`（`{hk}`）",
            f"门控：{gate_tag} {gate.reason}",
            f"持仓：`{len(refreshed)}/{cfg.max_slots}` 槽 | 净值 **`{equity_usd:.2f} U`**（累计 `{equity_usd - cfg.initial_capital_usd:+.2f} U`）",
        ]
        if opened_strs:
            lines.append(f"新开空：{', '.join(opened_strs)}")
        if closed_strs:
            lines.append(f"平仓：{', '.join(closed_strs)}")
        send_wecom(cfg.wecom_webhook_url, "1h 破位纯空调仓通知", lines, mode=cfg.mode)

    return {
        "skipped": False,
        "hour_key": hk,
        "vol_gate_allow": gate.allow_entry,
        "signals": len(signals),
        "opened": len(opened_strs),
        "closed": len(closed_strs),
        "open_count": len(refreshed),
        "equity_usd": equity_usd,
    }


def poll_once(cfg: RuntimeConfig, *, send_notify: bool = True) -> None:
    """每 60s 轻量轮询（单次 premiumIndex 请求）：更新实时浮盈、推进移动止损、检查盘中硬损/超时及 8h 资费。"""
    positions = load_open_positions(cfg.db_path)
    if not positions:
        return

    now_utc = datetime.now(UTC)
    now_iso = now_utc.isoformat()
    prem_map = fetch_premium_index_map(cfg.proxy)

    fr_slot = current_funding_slot(now_utc)
    last_fr_slot = get_state("last_funding_slot", path=cfg.db_path)
    settle_funding = False
    if not last_fr_slot:
        set_state("last_funding_slot", fr_slot, path=cfg.db_path)
    elif fr_slot != last_fr_slot:
        settle_funding = True
        set_state("last_funding_slot", fr_slot, path=cfg.db_path)

    if cfg.mode == "LIVE":
        live_client = _make_live_client(cfg)
        hk = current_hour_key(now_utc)
        last_sync_hk = get_state("last_funding_sync_hour", path=cfg.db_path)
        # 币安 1h/4h/8h 资金费率在整点结算，过整点 1 分钟后同步一次真实 /fapi/v1/income 流水
        need_hourly_sync = (now_utc.minute >= 1 and hk != last_sync_hk) or settle_funding
        _reconcile_live_positions(
            cfg,
            live_client,
            positions,
            prem_map,
            now_utc,
            now_iso,
            settle_funding=settle_funding,
            sync_funding=need_hourly_sync,
            send_notify=send_notify,
        )
        if need_hourly_sync:
            set_state("last_funding_sync_hour", hk, path=cfg.db_path)
        _record_live_equity_state(live_client, now_iso, cfg.db_path)
        return

    for pos in positions.values():
        if pos.symbol not in prem_map:
            continue
        mp, fr = prem_map[pos.symbol]
        hold_h = _calc_hold_hours(pos.opened_at, now_utc)

        if settle_funding:
            # 空头在正资金费率时收租，负资金费率时付费
            pos.funding_pnl_usd += (mp * pos.qty) * fr

        is_trailed = pos.stop_price < pos.entry_price
        if is_short_stop_hit(mp, pos.stop_price):
            exit_px = pos.stop_price * (1.0 + cfg.stop_slippage)
            reason = "TRAIL_STOP" if is_trailed else "HARD_STOP"
            net = close_position_and_record(
                pos,
                exit_price=exit_px,
                closed_at=now_iso,
                hold_hours=hold_h,
                taker_fee_rate=cfg.taker_fee_rate,
                reason=reason,
                path=cfg.db_path,
            )
            print(
                f"[{_fmt_bj(now_utc)}] [盘中{reason}] {pos.symbol} @ {exit_px:.6g} "
                f"(mark={mp:.6g}, SL={pos.stop_price:.6g}) | net={net:+.2f} U",
                flush=True,
            )
            if send_notify:
                send_wecom(
                    cfg.wecom_webhook_url,
                    f"盘中止损触发：{pos.symbol} ({reason})",
                    [
                        f"时间：`{_fmt_bj(now_utc)}`（持仓 `{hold_h:.1f}h`）",
                        f"空单：`{pos.symbol}` 入场 `{pos.entry_price:.6g}` → 止损 `{exit_px:.6g}`（SL `{pos.stop_price:.6g}`）",
                        f"本笔净盈亏：**`{net:+.2f} U`**",
                    ],
                    mode=cfg.mode,
                )
            continue

        new_stop, new_low = update_short_trailing_stop(
            current_stop=pos.stop_price,
            lowest_price=pos.lowest_price,
            new_low=mp,
            atr14=pos.atr14,
            trail_atr=cfg.trail_atr,
        )
        pos.stop_price = new_stop
        pos.lowest_price = new_low
        pos.last_mark_price = mp
        pos.unrealized_pnl_usd = calc_short_unrealized_pnl(pos.entry_price, mp, pos.qty)
        upsert_open_position(pos, path=cfg.db_path)


def run_daemon(cfg: RuntimeConfig) -> None:
    """常驻循环：启动后若本小时未扫则先扫一次，随后每 60s 盯盘/对账、每小时整点 +35s 扫描。"""
    mode_label = "实盘 LIVE" if cfg.mode == "LIVE" else "轻量模拟观察 DRY_RUN"
    print(
        f"=== donchian_short_live [{mode_label}] 启动 ===\n"
        f"配置: Top {cfg.top_n} (排除{len(cfg.exclude_symbols)}币) | {cfg.donchian_len}h 破位纯空 | vol>={cfg.vol_mult}x | "
        f"TBR<={cfg.tbr_max_short*100:.0f}% | 4h EMA{cfg.ema_4h_span} | "
        f"SL={cfg.sl_atr}x / Trail={cfg.trail_atr}x ATR | 最多{cfg.max_slots}槽×{cfg.slot_notional_usd:.0f}U "
        f"({cfg.target_leverage}x {cfg.margin_type}) | ETH DVOL双排雷={'开' if cfg.dvol_gate_enabled else '关'}\n"
        f"数据库: {cfg.db_path}",
        flush=True,
    )

    _persist_runtime_meta(cfg)
    try:
        run_hourly_cycle(cfg, force=False)
    except Exception as exc:
        print(f"[启动扫描异常] {exc}", flush=True)

    while True:
        try:
            now_utc = datetime.now(UTC)
            last_hk = get_state("last_scan_hour", path=cfg.db_path)
            due, _ = is_hourly_scan_due(now_utc, last_hk)
            if due:
                run_hourly_cycle(cfg, force=False)
            else:
                poll_once(cfg)
        except Exception as exc:
            print(f"[{_fmt_bj(datetime.now(UTC))}] [轮询异常] {exc}", flush=True)
        sleep(POLL_INTERVAL_SECONDS)


def sync_live_funding_history(
    cfg: RuntimeConfig,
    *,
    client: DonchianFuturesClient | None = None,
) -> dict:
    """从币安 /fapi/v1/income 回填所有已平仓记录与当前持仓的真实资金费率，并重算净盈亏。"""
    live_client = client or _make_live_client(cfg)
    now_utc = datetime.now(UTC)
    now_iso = now_utc.isoformat()
    now_ms = int(now_utc.timestamp() * 1000)

    closed_updates: list[dict] = []
    open_updates: list[dict] = []

    with closing(open_db(cfg.db_path)) as db:
        rows = db.execute("SELECT * FROM closed_trades ORDER BY id ASC").fetchall()
        for r in rows:
            sym = str(r["symbol"])
            opened_ms = _iso_to_ms(str(r["opened_at"]), 0)
            closed_ms = _iso_to_ms(str(r["closed_at"]), now_ms)
            if opened_ms <= 0:
                continue
            real_fr = live_client.fetch_funding_fee_sum(sym, opened_ms, closed_ms + 60_000)
            if real_fr is None:
                continue
            old_fr = float(r["funding_pnl_usd"])
            gross = float(r["gross_pnl_usd"])
            fee = float(r["fee_usd"])
            notl = float(r["notional_usd"])
            new_net = gross + real_fr - fee
            new_pct = new_net / notl if notl > 0 else 0.0
            db.execute(
                """
                UPDATE closed_trades
                SET funding_pnl_usd = ?, net_pnl_usd = ?, net_pnl_pct = ?
                WHERE id = ?
                """,
                (real_fr, new_net, new_pct, int(r["id"])),
            )
            closed_updates.append(
                {
                    "id": int(r["id"]),
                    "symbol": sym,
                    "old_funding": old_fr,
                    "new_funding": real_fr,
                    "old_net": float(r["net_pnl_usd"]),
                    "new_net": new_net,
                }
            )
        db.commit()

    positions = load_open_positions(cfg.db_path)
    for sym, pos in positions.items():
        opened_ms = _iso_to_ms(pos.opened_at, pos.opened_bar_ms)
        real_fr = live_client.fetch_funding_fee_sum(sym, opened_ms, now_ms)
        if real_fr is None:
            continue
        old_fr = pos.funding_pnl_usd
        pos.funding_pnl_usd = real_fr
        upsert_open_position(pos, path=cfg.db_path)
        open_updates.append(
            {
                "symbol": sym,
                "old_funding": old_fr,
                "new_funding": real_fr,
            }
        )

    live_eq = _record_live_equity_state(live_client, now_iso, cfg.db_path)
    return {
        "closed_updates": closed_updates,
        "open_updates": open_updates,
        "live_equity_usd": live_eq,
    }
