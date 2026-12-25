"""1h 山寨破位纯空轻量模拟观察引擎（整点 +35s 扫描信号 + 每 60s 盯盘追踪移动止损与资费）。"""

from __future__ import annotations

from datetime import UTC, datetime
from time import sleep

from .config import CLOSE_DELAY, DISPLAY_ZONE, POLL_INTERVAL_SECONDS, RuntimeConfig
from .exchange import (
    _make_session,
    evaluate_eth_macro_vol_gate,
    fetch_closed_1h_bars,
    fetch_closed_4h_closes,
    fetch_premium_index_map,
    fetch_top_universe_symbols,
)
from .notify import send_wecom
from .storage import (
    OpenPosition,
    close_position_and_record,
    get_realized_summary,
    get_state,
    load_open_positions,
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

    # 1. 先检查已有持仓在刚收盘 1h K 线上的止损 / 移动止损 / 72h 超时（先损后更新移动止损，与回测严格一致）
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

        # 未触发止损 -> 先更新最低价与移动止损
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
    """常驻轻量模拟观察循环：启动后若本小时未扫则先扫一次，随后每 60s 盯盘、每小时整点 +35s 扫描。"""
    print(
        f"=== donchian_short_live 轻量模拟观察启动 ===\n"
        f"配置: Top {cfg.top_n} (剔4实盘币) | {cfg.donchian_len}h 破位纯空 | vol>={cfg.vol_mult}x | "
        f"TBR<={cfg.tbr_max_short*100:.0f}% | 4h EMA{cfg.ema_4h_span} | "
        f"SL={cfg.sl_atr}x / Trail={cfg.trail_atr}x ATR | 最多{cfg.max_slots}槽×{cfg.slot_notional_usd:.0f}U | "
        f"ETH DVOL双排雷={'开' if cfg.dvol_gate_enabled else '关'}\n"
        f"数据库: {cfg.db_path}",
        flush=True,
    )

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
