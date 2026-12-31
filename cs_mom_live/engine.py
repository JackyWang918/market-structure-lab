"""方向 2（8h 截面动量轮动）DRY_RUN 模拟与 LIVE 主账户实盘统一引擎。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import json
from time import sleep
import uuid

from .config import (
    CLOSE_DELAY,
    DISPLAY_ZONE,
    POLL_INTERVAL_SECONDS,
    REBALANCE_UTC_HOURS,
    RuntimeConfig,
)
from .exchange import (
    CsMomFuturesClient,
    ExchangeApiError,
    fetch_max_leverage_map,
    fetch_premium_index_map,
    fetch_ranked_candidates,
    resolve_effective_leverage,
    round_qty_down,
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
    trim_leg_and_record,
    upsert_open_leg,
)
from .strategy import (
    calc_unrealized_pnl,
    compute_long_trim_qty,
    compute_stop_price,
    is_stop_triggered,
    select_rebalance_actions,
)


def _fmt_bj(dt: datetime) -> str:
    return dt.astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M:%S")


def _new_cid(prefix: str, symbol: str) -> str:
    sym_short = symbol.replace("USDT", "")[:8].lower()
    return f"csm_{prefix}_{sym_short}_{uuid.uuid4().hex[:8]}"[:32]


def _iso_to_ms(iso_str: str) -> int:
    try:
        return int(datetime.fromisoformat(iso_str).timestamp() * 1000)
    except Exception:
        return 0


def _persist_runtime_meta(cfg: RuntimeConfig, now_iso: str) -> None:
    meta = {
        "mode": cfg.mode,
        "rank_min": cfg.rank_min,
        "rank_max": cfg.rank_max,
        "pool_exit_rank_min": cfg.pool_exit_rank_min,
        "pool_exit_rank_max": cfg.pool_exit_rank_max,
        "k_legs": cfg.k_legs,
        "rank_buffer": cfg.rank_buffer,
        "leg_notional_usd": cfg.leg_notional_usd,
        "target_leverage": cfg.target_leverage,
        "margin_type": cfg.margin_type,
        "leg_stop_pct": cfg.leg_stop_pct,
        "max_long_entry_mom_14d": cfg.max_long_entry_mom_14d,
        "long_trim_trigger_mult": cfg.long_trim_trigger_mult,
        "min_avail_usdt": cfg.min_avail_usdt,
        "updated_at": now_iso,
    }
    set_state("runtime_meta", json.dumps(meta, ensure_ascii=False), path=cfg.db_path)


def _make_live_client(cfg: RuntimeConfig) -> CsMomFuturesClient:
    return CsMomFuturesClient(
        api_key=cfg.binance_api_key,
        api_secret=cfg.binance_api_secret,
        proxy=cfg.proxy,
    )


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


def _resolve_open_qty_dec(notional_usd: float, price: float, step_size: Decimal, min_qty: Decimal, min_notional: float) -> Decimal:
    """将目标名义规整为合法下单数量；若略低于 minNotional 允许向上补 1 步长（上限 1.25x 目标名义）。"""
    if price <= 0 or notional_usd <= 0:
        return Decimal("0")
    qty_dec = round_qty_down(notional_usd / price, step_size)
    if qty_dec < min_qty:
        qty_dec = min_qty
    if float(qty_dec) * price < min_notional:
        qty_up = qty_dec + step_size
        if float(qty_up) * price <= notional_usd * 1.25:
            qty_dec = qty_up
        else:
            return Decimal("0")
    return qty_dec


def _close_leg_live(
    cfg: RuntimeConfig,
    client: CsMomFuturesClient,
    leg: OpenLeg,
    exch_positions: dict[tuple[str, str], dict],
    fallback_price: float,
    now_iso: str,
    reason: str,
) -> tuple[bool, float, float]:
    """实盘平掉单腿：先撤 Algo 止损单，再市价平仓（若交易所已空仓则直接回查成交价记账）。"""
    if leg.sl_order_id:
        try:
            client.cancel_algo_order(leg.sl_order_id)
        except ExchangeApiError as exc:
            print(f"  [WARN][LIVE] 撤销旧止损单失败 {leg.symbol} ({leg.sl_order_id}): {exc}", flush=True)

    exch_pos = exch_positions.get((leg.symbol, leg.side))
    if exch_pos is None or Decimal(str(exch_pos["qty"])) <= 0:
        # 交易所端已无该侧持仓（如刚被止损或手动平掉）
        opened_ms = _iso_to_ms(leg.opened_at)
        exit_px = client.fetch_recent_close_price(leg.symbol, leg.side, opened_ms) or fallback_price
        net = close_leg_and_record(leg, exit_px, now_iso, cfg.taker_fee_rate, reason, path=cfg.db_path)
        return True, exit_px, net

    sf = client.get_symbol_filter(leg.symbol)
    exch_qty = Decimal(str(exch_pos["qty"]))
    # 若交易所仓位与策略记录基本一致（误差 <= 2 个步长）则直接全平该侧防碎渣；否则只平策略记录数量
    target_qty = exch_qty if abs(float(exch_qty) - leg.qty) <= float(sf.step_size) * 2.0 else Decimal(str(min(float(exch_qty), leg.qty)))
    qty_dec = round_qty_down(float(target_qty), sf.step_size)
    if qty_dec <= 0:
        qty_dec = exch_qty

    res = client.place_market_close(
        symbol=leg.symbol,
        side=leg.side,
        quantity=qty_dec,
        client_order_id=_new_cid("cl", leg.symbol),
    )
    exit_px = float(res["avg_price"]) or fallback_price
    net = close_leg_and_record(leg, exit_px, now_iso, cfg.taker_fee_rate, reason, path=cfg.db_path)
    exch_positions.pop((leg.symbol, leg.side), None)
    return True, exit_px, net


def _trim_long_leg_live(
    cfg: RuntimeConfig,
    client: CsMomFuturesClient,
    leg: OpenLeg,
    trim_qty: float,
    exch_positions: dict[tuple[str, str], dict],
    mark_price: float,
    now_iso: str,
    reason: str,
) -> tuple[bool, float, float, float]:
    """实盘多头利润抽离：撤旧止损 -> 市价减掉超额利润仓位 -> 按剩余底仓重挂 -20% Algo 止损单 -> 记账。"""
    exch_pos = exch_positions.get((leg.symbol, "LONG"))
    if exch_pos is None:
        return False, 0.0, mark_price, 0.0
    exch_qty = Decimal(str(exch_pos["qty"]))
    if exch_qty <= 0:
        return False, 0.0, mark_price, 0.0

    sf = client.get_symbol_filter(leg.symbol)
    trim_qty_dec = round_qty_down(min(trim_qty, float(exch_qty)), sf.step_size)
    rem_qty_dec = exch_qty - trim_qty_dec
    if (
        trim_qty_dec < sf.min_qty
        or rem_qty_dec < sf.min_qty
        or float(trim_qty_dec) * mark_price < sf.min_notional
    ):
        return False, 0.0, mark_price, 0.0

    if leg.sl_order_id:
        try:
            client.cancel_algo_order(leg.sl_order_id)
        except ExchangeApiError as exc:
            print(f"  [WARN][LIVE] 抽利前撤销旧止损单失败 {leg.symbol} ({leg.sl_order_id}): {exc}", flush=True)

    res = client.place_market_close(
        symbol=leg.symbol,
        side="LONG",
        quantity=trim_qty_dec,
        client_order_id=_new_cid("tr", leg.symbol),
    )
    exec_trim_qty = float(res.get("executed_qty") or trim_qty_dec)
    exit_px = float(res.get("avg_price") or mark_price)
    new_rem_dec = round_qty_down(max(0.0, float(exch_qty) - exec_trim_qty), sf.step_size)

    new_sl_oid = ""
    if new_rem_dec >= sf.min_qty and leg.stop_price > 0:
        try:
            sl_res = client.place_sl_stop_market(
                symbol=leg.symbol,
                side="LONG",
                quantity=new_rem_dec,
                stop_price=leg.stop_price,
                client_order_id=_new_cid("sl", leg.symbol),
            )
            new_sl_oid = str(sl_res.get("order_id") or "")
        except ExchangeApiError as sl_exc:
            print(f"  [WARN][LIVE] {leg.symbol} 抽利后重挂止损失败（将在 60s 轮询补挂）: {sl_exc}", flush=True)

    net = trim_leg_and_record(
        leg,
        exec_trim_qty,
        exit_px,
        now_iso,
        cfg.taker_fee_rate,
        reason=reason,
        new_sl_order_id=new_sl_oid,
        path=cfg.db_path,
    )
    exch_pos["qty"] = new_rem_dec
    return True, exec_trim_qty, exit_px, net


def run_rebalance_cycle(
    cfg: RuntimeConfig,
    force: bool = False,
    *,
    live_client: CsMomFuturesClient | None = None,
) -> dict:
    """执行一次 8h 调仓（或首次建仓），自动支持 DRY_RUN 与 LIVE 主账户实盘。"""
    now_utc = datetime.now(UTC)
    now_iso = now_utc.isoformat()
    slot = current_rebalance_slot(now_utc)
    last_slot = get_state("last_rebalance_slot", path=cfg.db_path)
    _persist_runtime_meta(cfg, now_iso)

    if not force and slot == last_slot:
        return {"skipped": True, "slot": slot}

    client = (live_client or _make_live_client(cfg)) if cfg.is_live else None

    # LIVE 调仓前先对账一次，及时清理交易所端已被 -20% Algo 止损平掉的腿
    if cfg.is_live and client is not None and load_open_legs(cfg.db_path):
        poll_once(cfg, live_client=client)

    mode_tag = "LIVE 实盘" if cfg.is_live else "DRY_RUN 模拟"
    print(
        f"[{_fmt_bj(now_utc)}] 开始执行 8h 截面动量轮动评估 [{mode_tag}] (slot={slot}, Rank {cfg.rank_min}~{cfg.rank_max}, "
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
        max_long_entry_mom_14d=cfg.max_long_entry_mom_14d,
    )

    prem_map = fetch_premium_index_map()
    max_lev_map = {} if cfg.is_live else fetch_max_leverage_map(cfg.binance_api_key, cfg.binance_api_secret)

    # 第一阶段：先平掉所有退出/换仓旧腿（释放保证金并避免反手对锁）
    closed_strs: list[str] = []
    failed_close_syms: set[str] = set()
    exch_positions: dict[tuple[str, str], dict] = {}
    if cfg.is_live and client is not None:
        exch_positions = client.get_all_positions()

    for sym, old_side, reason in decision.to_close:
        leg = open_legs.get(sym)
        if leg is None:
            continue
        fallback_px = (
            cand_map[sym].mark_price
            if sym in cand_map
            else prem_map.get(sym, (leg.last_mark_price or leg.entry_price, 0.0))[0]
        )
        if cfg.is_live and client is not None:
            try:
                _, exit_px, net = _close_leg_live(cfg, client, leg, exch_positions, fallback_px, now_iso, reason)
            except ExchangeApiError as exc:
                failed_close_syms.add(sym)
                print(f"  [ERROR][LIVE] 平仓失败 {sym} {old_side}: {exc}", flush=True)
                continue
        else:
            exit_px = fallback_px
            net = close_leg_and_record(leg, exit_px, now_iso, cfg.taker_fee_rate, reason, path=cfg.db_path)
        closed_strs.append(f"{sym}({old_side},{reason},{net:+.2f}U)")
        print(f"  [平仓] {sym:12s} {old_side:5s} @ {exit_px:.6g} | reason={reason} | net={net:+.2f} U", flush=True)

    # 1.5 阶段：多头利润抽离（TRIM：当前名义 >= trigger_mult * base_notional 时平掉超额利润仓位，留底仓继续跑）
    trimmed_strs: list[str] = []
    if cfg.long_trim_trigger_mult > 1.0:
        trim_reason = f"PROFIT_TRIM_{cfg.long_trim_trigger_mult:g}X"
        for sym, hold_side in decision.to_hold:
            if hold_side != "LONG":
                continue
            leg = open_legs.get(sym)
            if leg is None or leg.qty <= 0:
                continue
            mp = (
                cand_map[sym].mark_price
                if sym in cand_map and cand_map[sym].mark_price > 0
                else prem_map.get(sym, (leg.last_mark_price or leg.entry_price, 0.0))[0]
            )
            trim_qty = compute_long_trim_qty(
                "LONG", leg.qty, mp, cfg.leg_notional_usd, cfg.long_trim_trigger_mult
            )
            if trim_qty <= 0:
                continue
            cur_mult = (leg.qty * mp) / cfg.leg_notional_usd if cfg.leg_notional_usd > 0 else 0.0
            if cfg.is_live and client is not None:
                try:
                    ok, exec_trim, exit_px, net = _trim_long_leg_live(
                        cfg, client, leg, trim_qty, exch_positions, mp, now_iso, trim_reason
                    )
                    if not ok:
                        continue
                except ExchangeApiError as exc:
                    print(f"  [ERROR][LIVE] 抽利失败 {sym}: {exc}", flush=True)
                    continue
            else:
                exec_trim = trim_qty
                exit_px = mp
                net = trim_leg_and_record(
                    leg, exec_trim, exit_px, now_iso, cfg.taker_fee_rate, reason=trim_reason, path=cfg.db_path
                )
            trimmed_strs.append(f"{sym}({cur_mult:.2f}x->1.0x,{net:+.2f}U)")
            print(
                f"  [抽利] {sym:12s} LONG  @ {exit_px:.6g} | {cur_mult:.2f}x->1.0x | "
                f"减仓={exec_trim:g} 留底仓={leg.qty:g} | 落袋={net:+.2f} U",
                flush=True,
            )

    # 第二阶段：开新腿（LIVE 刷新真实持仓防撞 + 可用余额保护 + 自动挂交易所端 -20% Algo 止损单）
    opened_strs: list[str] = []
    skipped_collision: list[str] = []
    skipped_margin: list[str] = []
    skipped_errors: list[str] = []
    avail_usdt = 0.0
    if cfg.is_live and client is not None:
        if closed_strs or trimmed_strs:
            exch_positions = client.get_all_positions()
        acct = client.get_account_summary()
        avail_usdt = float(acct.get("available_balance", 0.0))

    for sym, new_side in decision.to_open:
        c = cand_map.get(sym)
        if c is None or c.mark_price <= 0:
            continue

        if cfg.is_live and client is not None:
            if sym in failed_close_syms or client.has_any_position(sym, exch_positions):
                skipped_collision.append(sym)
                print(f"  [SKIP][LIVE] 跳过 {sym} ({new_side})：主账户已存在该币种持仓，防与其他策略撞仓", flush=True)
                continue
            try:
                sf = client.get_symbol_filter(sym)
                qty_dec = _resolve_open_qty_dec(
                    cfg.leg_notional_usd, c.mark_price, sf.step_size, sf.min_qty, sf.min_notional
                )
                if qty_dec <= 0:
                    skipped_errors.append(f"{sym}(minNotional)")
                    print(f"  [SKIP][LIVE] 跳过 {sym}：目标名义 {cfg.leg_notional_usd:.0f}U 不满足最小下单量/名义约束", flush=True)
                    continue

                est_lev = max(1, min(cfg.target_leverage, client.get_max_leverage(sym, cfg.target_leverage)))
                est_notional = float(qty_dec) * c.mark_price
                est_margin = est_notional / est_lev
                if avail_usdt - est_margin < cfg.min_avail_usdt:
                    skipped_margin.append(sym)
                    print(
                        f"  [SKIP][LIVE] 跳过 {sym} ({new_side})：可用余额 {avail_usdt:.2f}U 扣保证金 {est_margin:.1f}U 后"
                        f"低于安全垫 {cfg.min_avail_usdt:.0f}U",
                        flush=True,
                    )
                    continue

                eff_lev = client.ensure_symbol_settings(sym, cfg.margin_type, cfg.target_leverage)
                open_res = client.place_market_open(
                    symbol=sym,
                    side=new_side,
                    quantity=qty_dec,
                    client_order_id=_new_cid("op", sym),
                )
                ep = float(open_res["avg_price"]) or c.mark_price
                exec_qty_dec = Decimal(str(open_res["executed_qty"]))
                exec_qty = float(exec_qty_dec)
                real_notional = ep * exec_qty
                margin_usd = real_notional / eff_lev
                sp = compute_stop_price(new_side, ep, cfg.leg_stop_pct)

                sl_oid = ""
                try:
                    sl_res = client.place_sl_stop_market(
                        symbol=sym,
                        side=new_side,
                        quantity=exec_qty_dec,
                        stop_price=sp,
                        client_order_id=_new_cid("sl", sym),
                    )
                    sl_oid = str(sl_res.get("order_id") or "")
                    sp = float(sl_res.get("stop_price") or sp)
                except ExchangeApiError as sl_exc:
                    print(f"  [WARN][LIVE] {sym} 开仓成功但挂 -20% Algo 止损失败（将在 60s 轮询补挂）: {sl_exc}", flush=True)

                leg = OpenLeg(
                    symbol=sym,
                    side=new_side,
                    entry_price=ep,
                    stop_price=sp,
                    notional_usd=real_notional,
                    qty=exec_qty,
                    opened_at=now_iso,
                    entry_mom_14d=c.mom_14d,
                    entry_vol_rank=c.vol_rank,
                    leverage=eff_lev,
                    margin_usd=margin_usd,
                    funding_pnl_usd=0.0,
                    last_mark_price=ep,
                    unrealized_pnl_usd=0.0,
                    entry_order_id=str(open_res.get("order_id") or ""),
                    sl_order_id=sl_oid,
                )
                upsert_open_leg(leg, path=cfg.db_path)
                exch_positions[(sym, new_side)] = {
                    "symbol": sym,
                    "side": new_side,
                    "qty": exec_qty_dec,
                    "entry_price": ep,
                    "mark_price": ep,
                    "unrealized_pnl": 0.0,
                }
                avail_usdt = max(0.0, avail_usdt - margin_usd)
                opened_strs.append(f"{sym}({new_side},{eff_lev}x,mom={c.mom_14d*100:+.1f}%)")
                print(
                    f"  [开仓][LIVE] {sym:12s} {new_side:5s} @ {ep:.6g} | qty={exec_qty:g} ({real_notional:.1f}U, "
                    f"{cfg.margin_type} {eff_lev}x 占{margin_usd:.1f}U) | SL={sp:.6g} (algo={sl_oid or 'PENDING'}) | "
                    f"Rank={c.vol_rank} | 14d={c.mom_14d*100:+.1f}%",
                    flush=True,
                )
            except ExchangeApiError as exc:
                skipped_errors.append(f"{sym}({exc.code})")
                print(f"  [ERROR][LIVE] 开仓失败 {sym} {new_side}: {exc}", flush=True)
                continue
        else:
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
    closed_detail_all = ", ".join(closed_strs + trimmed_strs)
    record_rebalance_log(
        run_at=now_iso,
        slot_key=slot,
        pool_size=entry_pool_size,
        opened_detail=", ".join(opened_strs),
        closed_detail=closed_detail_all,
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
        f"[{_fmt_bj(now_utc)}] 调仓完成 [{mode_tag}] | 池={entry_pool_size}币 | 开={len(opened_strs)} 平={len(closed_strs)} 抽利={len(trimmed_strs)} 持={len(decision.to_hold)} | "
        f"已实现={realized:+.2f}U | 浮动(含资费)={total_unreal:+.2f}U",
        flush=True,
    )
    notify_lines = [
        f"时间：`{_fmt_bj(now_utc)}`（slot `{slot}`，Rank `{cfg.rank_min}~{cfg.rank_max}` 池 `{entry_pool_size}` 币）",
        f"动作：开 `{len(opened_strs)}` / 平 `{len(closed_strs)}` / 抽利 `{len(trimmed_strs)}` / 持 `{len(decision.to_hold)}`",
        f"盈亏：已实现 `{realized:+.2f} U` | 浮动(含资费) `{total_unreal:+.2f} U` | 合计 **`{total_pnl:+.2f} U`**",
    ]
    if opened_strs:
        notify_lines.append(f"新开：{', '.join(opened_strs)}")
    if closed_strs:
        notify_lines.append(f"平仓：{', '.join(closed_strs)}")
    if trimmed_strs:
        notify_lines.append(f"抽利落袋：{', '.join(trimmed_strs)}")
    if decision.skipped_overheat_longs:
        notify_lines.append(f"过热屏蔽新多(>{cfg.max_long_entry_mom_14d*100:.0f}%)：{', '.join(decision.skipped_overheat_longs)}")
    if decision.skipped_funding_shorts:
        notify_lines.append(f"资费屏蔽空头：{', '.join(decision.skipped_funding_shorts)}")
    if skipped_collision:
        notify_lines.append(f"防撞跳过：{', '.join(skipped_collision)}")
    if skipped_margin:
        notify_lines.append(f"安全垫跳过：{', '.join(skipped_margin)}")
    if skipped_errors:
        notify_lines.append(f"下单跳过/异常：{', '.join(skipped_errors)}")
    send_wecom(cfg.wecom_webhook_url, "8h 截面轮动调仓完成", notify_lines, mode=cfg.mode)
    return {
        "skipped": False,
        "slot": slot,
        "opened": len(opened_strs),
        "closed": len(closed_strs),
        "trimmed": len(trimmed_strs),
        "held": len(decision.to_hold),
        "skipped_overheat": list(decision.skipped_overheat_longs),
        "skipped_collision": skipped_collision,
        "skipped_margin": skipped_margin,
        "skipped_errors": skipped_errors,
    }


def poll_once(
    cfg: RuntimeConfig,
    *,
    live_client: CsMomFuturesClient | None = None,
) -> None:
    """轻量轮询（每 60s）：更新实时浮盈、整点累计估算资费；LIVE 同步交易所端 -20% 止损成交并补挂缺失止损。"""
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

    if cfg.is_live:
        client = live_client or _make_live_client(cfg)
        exch_positions = client.get_all_positions()

        for leg in open_legs.values():
            mp, fr = prem_map.get(leg.symbol, (leg.last_mark_price or leg.entry_price, 0.0))
            exch_pos = exch_positions.get((leg.symbol, leg.side))

            if exch_pos is None or Decimal(str(exch_pos["qty"])) <= 0:
                # 交易所端已平仓（大概率 Algo -20% 硬止损成交或人工平仓）
                if leg.sl_order_id:
                    try:
                        client.cancel_algo_order(leg.sl_order_id)
                    except ExchangeApiError:
                        pass
                opened_ms = _iso_to_ms(leg.opened_at)
                exit_px = client.fetch_recent_close_price(leg.symbol, leg.side, opened_ms) or mp or leg.stop_price
                near_stop = (
                    (leg.side == "LONG" and exit_px <= leg.stop_price * 1.02)
                    or (leg.side == "SHORT" and exit_px >= leg.stop_price * 0.98)
                )
                reason = "STOP_LOSS_20PCT" if near_stop else "EXCHANGE_CLOSED"
                net = close_leg_and_record(leg, exit_px, now_iso, cfg.taker_fee_rate, reason, path=cfg.db_path)
                print(
                    f"[{_fmt_bj(now_utc)}] [LIVE 交易所已平仓] {leg.symbol} {leg.side} @ {exit_px:.6g} "
                    f"(SL={leg.stop_price:.6g}) | reason={reason} | net={net:+.2f} U",
                    flush=True,
                )
                send_wecom(
                    cfg.wecom_webhook_url,
                    f"单腿实盘平仓同步：{leg.symbol}",
                    [
                        f"时间：`{_fmt_bj(now_utc)}`",
                        f"仓位：`{leg.symbol}` `{leg.side}`（开仓 `{leg.entry_price:.6g}` → 平仓 `{exit_px:.6g}`，SL `{leg.stop_price:.6g}`）",
                        f"原因：`{reason}` | 本笔净盈亏：**`{net:+.2f} U`**",
                    ],
                    mode=cfg.mode,
                )
                continue

            # 交易所仍在持仓
            exch_mp = float(exch_pos.get("mark_price") or mp or leg.entry_price)
            if settle_funding and exch_mp > 0:
                notional_now = exch_mp * leg.qty
                fr_usd = (-notional_now * fr) if leg.side == "LONG" else (notional_now * fr)
                leg.funding_pnl_usd += fr_usd

            # 兜底 1：若缺失交易所端 Algo 止损单，自动补挂
            if not leg.sl_order_id and leg.stop_price > 0:
                try:
                    sf = client.get_symbol_filter(leg.symbol)
                    qty_dec = round_qty_down(float(exch_pos["qty"]), sf.step_size)
                    if qty_dec > 0:
                        sl_res = client.place_sl_stop_market(
                            symbol=leg.symbol,
                            side=leg.side,
                            quantity=qty_dec,
                            stop_price=leg.stop_price,
                            client_order_id=_new_cid("sl", leg.symbol),
                        )
                        leg.sl_order_id = str(sl_res.get("order_id") or "")
                        leg.stop_price = float(sl_res.get("stop_price") or leg.stop_price)
                        print(f"[{_fmt_bj(now_utc)}] [LIVE 补挂止损成功] {leg.symbol} SL={leg.stop_price:.6g} (algo={leg.sl_order_id})", flush=True)
                except ExchangeApiError as exc:
                    print(f"[{_fmt_bj(now_utc)}] [WARN][LIVE] 补挂止损失败 {leg.symbol}: {exc}", flush=True)

            # 兜底 2：若标记价穿破硬止损超 0.5% 且交易所端 Algo 未能成交，立即本地市价强平兜底
            fallback_breach = (
                (leg.side == "LONG" and exch_mp > 0 and exch_mp <= leg.stop_price * 0.995)
                or (leg.side == "SHORT" and exch_mp > 0 and exch_mp >= leg.stop_price * 1.005)
            )
            if fallback_breach:
                try:
                    _, exit_px, net = _close_leg_live(
                        cfg, client, leg, exch_positions, exch_mp, now_iso, "STOP_LOSS_FALLBACK"
                    )
                    print(
                        f"[{_fmt_bj(now_utc)}] [LIVE 本地兜底硬止损] {leg.symbol} {leg.side} @ {exit_px:.6g} "
                        f"(SL={leg.stop_price:.6g}) | net={net:+.2f} U",
                        flush=True,
                    )
                    send_wecom(
                        cfg.wecom_webhook_url,
                        f"单腿本地兜底硬止损：{leg.symbol}",
                        [
                            f"时间：`{_fmt_bj(now_utc)}`",
                            f"仓位：`{leg.symbol}` `{leg.side}`（开仓 `{leg.entry_price:.6g}` → 强平 `{exit_px:.6g}`，SL `{leg.stop_price:.6g}`）",
                            f"本笔净盈亏：**`{net:+.2f} U`**",
                        ],
                        mode=cfg.mode,
                    )
                    continue
                except ExchangeApiError as exc:
                    print(f"[{_fmt_bj(now_utc)}] [ERROR][LIVE] 兜底硬止损失败 {leg.symbol}: {exc}", flush=True)

            leg.last_mark_price = exch_mp
            leg.unrealized_pnl_usd = float(exch_pos.get("unrealized_pnl", calc_unrealized_pnl(leg.side, leg.entry_price, exch_mp, leg.qty)))
            upsert_open_leg(leg, path=cfg.db_path)
        return

    # DRY_RUN 模拟轮询逻辑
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
    """常驻运行循环（DRY_RUN 或 LIVE）：若尚无持仓立即初始化建仓，随后每 60s 盯盘、每 8h 自动调仓。"""
    mode_tag = f"LIVE 主账户实盘 ({cfg.margin_type})" if cfg.is_live else "DRY_RUN 模拟"
    print(
        f"=== cs_mom_live {mode_tag} 启动 ===\n"
        f"配置: Rank {cfg.rank_min}~{cfg.rank_max} (出池缓冲 {cfg.pool_exit_rank_min}~{cfg.pool_exit_rank_max}, 预筛Top{cfg.prefilter_top_n}) | "
        f"14d动量 | 多{cfg.k_legs}空{cfg.k_legs} | "
        f"缓冲buf={cfg.rank_buffer} | 每腿={cfg.leg_notional_usd:.0f}U | 目标杠杆={cfg.target_leverage}x(自动钳位) | "
        f"灾备硬损=-{cfg.leg_stop_pct*100:.0f}% | 新多过热上限=+{cfg.max_long_entry_mom_14d*100:.0f}% | "
        f"多头抽利={cfg.long_trim_trigger_mult:g}x | 安全垫={cfg.min_avail_usdt:.0f}U | 库={cfg.db_path}",
        flush=True,
    )
    _persist_runtime_meta(cfg, datetime.now(UTC).isoformat())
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
