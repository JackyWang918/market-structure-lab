"""方向 2（8h 截面动量轮动）本地 DRY_RUN 模拟引擎。"""

from __future__ import annotations

from datetime import UTC, datetime
from time import sleep

from .config import (
    CLOSE_DELAY,
    DISPLAY_ZONE,
    POLL_INTERVAL_SECONDS,
    REBALANCE_UTC_HOURS,
    RuntimeConfig,
)
from .exchange import (
    fetch_max_leverage_map,
    fetch_premium_index_map,
    fetch_ranked_candidates,
    resolve_effective_leverage,
)
from .notify import send_wecom
from .storage import (
    OpenLeg,
    close_leg_and_record,
    get_realized_summary,
    get_state,
    load_open_legs,
    record_rebalance_log,
    set_state,
    upsert_open_leg,
)
from .strategy import (
    calc_unrealized_pnl,
    compute_stop_price,
    is_stop_triggered,
    select_rebalance_actions,
)


def _fmt_bj(dt: datetime) -> str:
    return dt.astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M:%S")


def current_rebalance_slot(now_utc: datetime) -> str:
    slot_hour = max(h for h in REBALANCE_UTC_HOURS if h <= now_utc.hour)
    return now_utc.strftime(f"%Y-%m-%dT{slot_hour:02d}Z")


def is_rebalance_due(now_utc: datetime, last_slot: str) -> tuple[bool, str]:
    slot = current_rebalance_slot(now_utc)
    if slot == last_slot:
        return False, slot
    slot_hour = max(h for h in REBALANCE_UTC_HOURS if h <= now_utc.hour)
    slot_dt = now_utc.replace(hour=slot_hour, minute=0, second=0, microsecond=0)
    return (now_utc >= slot_dt + CLOSE_DELAY), slot


def run_rebalance_cycle(cfg: RuntimeConfig, force: bool = False) -> dict:
    """执行一次 8h 调仓模拟（或首次建仓）。"""
    now_utc = datetime.now(UTC)
    now_iso = now_utc.isoformat()
    slot = current_rebalance_slot(now_utc)
    last_slot = get_state("last_rebalance_slot", path=cfg.db_path)

    if not force and slot == last_slot:
        return {"skipped": True, "slot": slot}

    print(
        f"[{_fmt_bj(now_utc)}] 开始执行 8h 截面动量轮动评估 (slot={slot}, Rank {cfg.rank_min}~{cfg.rank_max}, "
        f"出池缓冲 {cfg.pool_exit_rank_min}~{cfg.pool_exit_rank_max}, 预筛Top{cfg.prefilter_top_n})...",
        flush=True,
    )
    open_legs = load_open_legs(cfg.db_path)
    active_map = {sym: leg.side for sym, leg in open_legs.items()}
    candidates = fetch_ranked_candidates(cfg, active_symbols=set(active_map))
    cand_map = {c.symbol: c for c in candidates}
    entry_pool_size = sum(1 for c in candidates if c.in_entry_pool)

    decision = select_rebalance_actions(
        candidates=candidates,
        active_positions=active_map,
        k_legs=cfg.k_legs,
        rank_buffer=cfg.rank_buffer,
        short_min_funding_8h=cfg.short_min_funding_8h,
    )

    # 需要平掉不在新池里的老腿时，从全市场拿最新 mark_price；同时获取各币种杠杆上限
    prem_map = fetch_premium_index_map()
    max_lev_map = fetch_max_leverage_map(cfg.binance_api_key, cfg.binance_api_secret)

    closed_strs: list[str] = []
    for sym, old_side, reason in decision.to_close:
        leg = open_legs.get(sym)
        if leg is None:
            continue
        exit_px = cand_map[sym].mark_price if sym in cand_map else prem_map.get(sym, (leg.last_mark_price or leg.entry_price, 0.0))[0]
        net = close_leg_and_record(leg, exit_px, now_iso, cfg.taker_fee_rate, reason, path=cfg.db_path)
        closed_strs.append(f"{sym}({old_side},{reason},{net:+.2f}U)")
        print(f"  [平仓] {sym:12s} {old_side:5s} @ {exit_px:.6g} | reason={reason} | net={net:+.2f} U", flush=True)

    opened_strs: list[str] = []
    for sym, new_side in decision.to_open:
        c = cand_map.get(sym)
        if c is None or c.mark_price <= 0:
            continue
        ep = c.mark_price
        qty = cfg.leg_notional_usd / ep
        sp = compute_stop_price(new_side, ep, cfg.leg_stop_pct)
        eff_lev = resolve_effective_leverage(cfg.target_leverage, max_lev_map, sym)
        margin_usd = cfg.leg_notional_usd / eff_lev
        leg = OpenLeg(
            symbol=sym,
            side=new_side,
            entry_price=ep,
            stop_price=sp,
            notional_usd=cfg.leg_notional_usd,
            qty=qty,
            opened_at=now_iso,
            entry_mom_14d=c.mom_14d,
            entry_vol_rank=c.vol_rank,
            leverage=eff_lev,
            margin_usd=margin_usd,
            funding_pnl_usd=0.0,
            last_mark_price=ep,
            unrealized_pnl_usd=0.0,
        )
        upsert_open_leg(leg, path=cfg.db_path)
        opened_strs.append(f"{sym}({new_side},{eff_lev}x,mom={c.mom_14d*100:+.1f}%)")
        print(
            f"  [开仓] {sym:12s} {new_side:5s} @ {ep:.6g} | {cfg.leg_notional_usd:.0f}U ({eff_lev}x 占{margin_usd:.1f}U) | "
            f"SL={sp:.6g} | Rank={c.vol_rank} | 14d={c.mom_14d*100:+.1f}% | fr={c.last_funding_rate*100:+.3f}%",
            flush=True,
        )

    # 更新当前全部持仓浮盈并记录日志
    refreshed = load_open_legs(cfg.db_path)
    total_unreal = 0.0
    for leg in refreshed.values():
        mp = prem_map.get(leg.symbol, (leg.entry_price, 0.0))[0]
        leg.last_mark_price = mp
        leg.unrealized_pnl_usd = calc_unrealized_pnl(leg.side, leg.entry_price, mp, leg.qty)
        upsert_open_leg(leg, path=cfg.db_path)
        total_unreal += leg.unrealized_pnl_usd + leg.funding_pnl_usd

    realized = get_realized_summary(cfg.db_path)["net"]
    record_rebalance_log(
        run_at=now_iso,
        slot_key=slot,
        pool_size=entry_pool_size,
        opened_detail=", ".join(opened_strs),
        closed_detail=", ".join(closed_strs),
        opened_count=len(opened_strs),
        closed_count=len(closed_strs),
        held_count=len(decision.to_hold),
        skipped_funding=", ".join(decision.skipped_funding_shorts),
        realized_pnl_usd=realized,
        unrealized_pnl_usd=total_unreal,
        path=cfg.db_path,
    )
    set_state("last_rebalance_slot", slot, path=cfg.db_path)
    total_pnl = realized + total_unreal
    print(
        f"[{_fmt_bj(now_utc)}] 调仓完成 | 池={entry_pool_size}币 | 开={len(opened_strs)} 平={len(closed_strs)} 持={len(decision.to_hold)} | "
        f"已实现={realized:+.2f}U | 浮动(含资费)={total_unreal:+.2f}U",
        flush=True,
    )
    notify_lines = [
        f"时间：`{_fmt_bj(now_utc)}`（slot `{slot}`，Rank `{cfg.rank_min}~{cfg.rank_max}` 池 `{entry_pool_size}` 币）",
        f"动作：开 `{len(opened_strs)}` / 平 `{len(closed_strs)}` / 持 `{len(decision.to_hold)}`",
        f"盈亏：已实现 `{realized:+.2f} U` | 浮动(含资费) `{total_unreal:+.2f} U` | 合计 **`{total_pnl:+.2f} U`**",
    ]
    if opened_strs:
        notify_lines.append(f"新开：{', '.join(opened_strs)}")
    if closed_strs:
        notify_lines.append(f"平仓：{', '.join(closed_strs)}")
    if decision.skipped_funding_shorts:
        notify_lines.append(f"资费屏蔽空头：{', '.join(decision.skipped_funding_shorts)}")
    send_wecom(cfg.wecom_webhook_url, "8h 截面轮动调仓完成", notify_lines, mode=cfg.mode)
    return {
        "skipped": False,
        "slot": slot,
        "opened": len(opened_strs),
        "closed": len(closed_strs),
        "held": len(decision.to_hold),
    }


def poll_once(cfg: RuntimeConfig) -> None:
    """轻量轮询（每 60s 单次请求）：更新实时浮盈、检测 -20% 灾备硬止损、整点累计模拟资金费率。"""
    open_legs = load_open_legs(cfg.db_path)
    if not open_legs:
        return

    now_utc = datetime.now(UTC)
    now_iso = now_utc.isoformat()
    prem_map = fetch_premium_index_map()

    # 检测是否跨过 8h 整点资金费率结算（UTC 00 / 08 / 16）
    fr_slot = current_rebalance_slot(now_utc)
    last_fr_slot = get_state("last_funding_slot", path=cfg.db_path)
    settle_funding = False
    if last_fr_slot == "":
        set_state("last_funding_slot", fr_slot, path=cfg.db_path)
    elif fr_slot != last_fr_slot:
        settle_funding = True
        set_state("last_funding_slot", fr_slot, path=cfg.db_path)

    for leg in open_legs.values():
        if leg.symbol not in prem_map:
            continue
        mp, fr = prem_map[leg.symbol]

        if settle_funding:
            # 多头付正费率，空头收正费率
            notional_now = mp * leg.qty
            fr_usd = (-notional_now * fr) if leg.side == "LONG" else (notional_now * fr)
            leg.funding_pnl_usd += fr_usd

        if is_stop_triggered(leg.side, mp, leg.stop_price):
            net = close_leg_and_record(
                leg, mp, now_iso, cfg.taker_fee_rate, "STOP_LOSS_20PCT", path=cfg.db_path
            )
            print(
                f"[{_fmt_bj(now_utc)}] [灾备止损触发] {leg.symbol} {leg.side} @ {mp:.6g} "
                f"(SL={leg.stop_price:.6g}) | net={net:+.2f} U",
                flush=True,
            )
            send_wecom(
                cfg.wecom_webhook_url,
                f"单腿灾备止损触发：{leg.symbol}",
                [
                    f"时间：`{_fmt_bj(now_utc)}`",
                    f"仓位：`{leg.symbol}` `{leg.side}`（开仓 `{leg.entry_price:.6g}` → 触发 `{mp:.6g}`，SL `{leg.stop_price:.6g}`）",
                    f"本笔净盈亏：**`{net:+.2f} U`**（将在下个 8h 整点自动补仓）",
                ],
                mode=cfg.mode,
            )
            continue

        leg.last_mark_price = mp
        leg.unrealized_pnl_usd = calc_unrealized_pnl(leg.side, leg.entry_price, mp, leg.qty)
        upsert_open_leg(leg, path=cfg.db_path)


def run_daemon(cfg: RuntimeConfig) -> None:
    """常驻本地模拟循环：若尚无持仓立即初始化建仓，随后每 60s 盯盘、每 8h 自动调仓。"""
    print(
        f"=== cs_mom_live 本地 DRY_RUN 模拟启动 ===\n"
        f"配置: Rank {cfg.rank_min}~{cfg.rank_max} (出池缓冲 {cfg.pool_exit_rank_min}~{cfg.pool_exit_rank_max}, 预筛Top{cfg.prefilter_top_n}) | "
        f"14d动量 | 多{cfg.k_legs}空{cfg.k_legs} | "
        f"缓冲buf={cfg.rank_buffer} | 每腿={cfg.leg_notional_usd:.0f}U | 目标杠杆={cfg.target_leverage}x(自动钳位) | "
        f"灾备硬损=-{cfg.leg_stop_pct*100:.0f}% | 库={cfg.db_path}",
        flush=True,
    )
    if not load_open_legs(cfg.db_path):
        run_rebalance_cycle(cfg, force=True)

    while True:
        try:
            now_utc = datetime.now(UTC)
            last_slot = get_state("last_rebalance_slot", path=cfg.db_path)
            due, _ = is_rebalance_due(now_utc, last_slot)
            if due:
                run_rebalance_cycle(cfg, force=False)
            else:
                poll_once(cfg)
        except Exception as exc:
            print(f"[{_fmt_bj(datetime.now(UTC))}] [WARN] 轮询异常: {exc}", flush=True)
        sleep(POLL_INTERVAL_SECONDS)
