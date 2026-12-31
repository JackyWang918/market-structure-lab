"""命令行入口：uv run python -m donchian_short_live [once|run|status]"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime

from .config import DISPLAY_ZONE, load_config
from .engine import _make_live_client, poll_once, run_daemon, run_hourly_cycle, sync_live_funding_history
from .storage import get_realized_summary, load_open_positions, open_db


def _fmt_ts(iso_str: str) -> str:
    try:
        return datetime.fromisoformat(iso_str).astimezone(DISPLAY_ZONE).strftime("%m-%d %H:%M")
    except Exception:
        return iso_str


def cmd_status(refresh: bool = True) -> None:
    cfg = load_config()
    if refresh:
        try:
            poll_once(cfg, send_notify=False)
        except Exception as exc:
            print(f"[提示] 实时行情刷新失败，展示上次缓存: {exc}")

    positions = load_open_positions(cfg.db_path)
    real = get_realized_summary(cfg.db_path)

    tot_unreal = sum(p.unrealized_pnl_usd for p in positions.values())
    tot_open_fr = sum(p.funding_pnl_usd for p in positions.values())
    tot_notional = sum(p.notional_usd for p in positions.values())
    tot_margin = sum(p.margin_usd for p in positions.values())
    est_open_fee = tot_notional * cfg.taker_fee_rate
    net_total = real["net"] + tot_unreal + tot_open_fr - est_open_fee
    equity = cfg.initial_capital_usd + net_total
    wr = (real["wins"] / real["count"] * 100.0) if real["count"] > 0 else 0.0

    print("=" * 98)
    print(
        f"1h 山寨破位纯空（donchian_short_live · {cfg.mode}）状态总览 | Top {cfg.top_n} | "
        f"{cfg.donchian_len}h 破位 | {cfg.max_slots}槽×{cfg.slot_notional_usd:.0f}U ({cfg.target_leverage}x {cfg.margin_type}) | ETH DVOL双排雷"
    )
    print("=" * 98)
    print(
        f"账户净值: {equity:.2f} U (本金 {cfg.initial_capital_usd:.0f} U, 累计 {net_total:+.2f} U / {net_total / cfg.initial_capital_usd * 100:+.2f}%)\n"
        f"当前空单: {len(positions)}/{cfg.max_slots} 槽 (总名义 {tot_notional:.0f} U / 保证金 {tot_margin:.0f} U) | "
        f"已平仓: {int(real['count'])} 笔 (胜率 {wr:.1f}%, PF {real['pf']:.2f})\n"
        f"已实现净利: {real['net']:+.2f} U (毛利 {real['gross']:+.2f} / 资费 {real['funding']:+.2f} / 手续费 -{real['fee']:.2f}) | "
        f"当前浮盈: {tot_unreal:+.2f} U (资费 {tot_open_fr:+.2f} U)"
    )

    if positions:
        print("\n--- 当前模拟空单 ---")
        print(
            f"{'币种':12s} {'Rank':>4s} {'开仓价':>10s} {'现价':>10s} {'最低价':>10s} "
            f"{'当前SL':>10s} {'浮盈U':>8s} {'涨跌%':>7s} {'开仓时间':>11s}"
        )
        for p in sorted(positions.values(), key=lambda x: -x.unrealized_pnl_usd):
            pct = p.unrealized_pnl_usd / p.notional_usd * 100 if p.notional_usd > 0 else 0.0
            print(
                f"{p.symbol:12s} {p.entry_vol_rank:4d} {p.entry_price:10.5g} {p.last_mark_price:10.5g} "
                f"{p.lowest_price:10.5g} {p.stop_price:10.5g} {p.unrealized_pnl_usd:+8.2f} "
                f"{pct:+6.2f}% {_fmt_ts(p.opened_at):>11s}"
            )

    with closing(open_db(cfg.db_path)) as db:
        trades = db.execute("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 15").fetchall()
        logs = db.execute("SELECT * FROM scan_logs ORDER BY id DESC LIMIT 8").fetchall()

    if trades:
        print("\n--- 最近已平仓记录（最多 15 笔）---")
        print(f"{'平仓时间':11s} {'币种':12s} {'开仓价':>10s} {'平仓价':>10s} {'持仓h':>6s} {'净盈亏U':>8s} {'净%':>7s} {'原因':12s}")
        for t in trades:
            print(
                f"{_fmt_ts(t['closed_at']):11s} {t['symbol']:12s} {t['entry_price']:10.5g} "
                f"{t['exit_price']:10.5g} {t['hold_hours']:6.1f} {t['net_pnl_usd']:+8.2f} "
                f"{t['net_pnl_pct']*100:+6.2f}% {t['reason']:12s}"
            )

    if logs:
        print("\n--- 最近 1h 扫描日志 ---")
        for g in logs:
            gate_s = "🟢放行" if g["vol_gate_allow"] else "🛑拦截"
            dv_s = f"DVOL={g['dvol']:.1f}" if g["dvol"] is not None else "DVOL=—"
            rv_s = f"RV7={g['rv7']:.1f}" if g["rv7"] is not None else "RV7=—"
            print(
                f"  [{_fmt_ts(g['run_at'])}] {g['hour_key']} | {gate_s}({dv_s},{rv_s}) | "
                f"池={g['pool_size']} 信号={g['signals_found']} 开={g['opened_count']} 平={g['closed_count']} 持={g['open_count']} | "
                f"净值={g['equity_usd']:.2f}U"
            )
            if g["signal_detail"]:
                print(f"    信号: {g['signal_detail']}")
            if g["opened_detail"]:
                print(f"    +开:  {g['opened_detail']}")
            if g["closed_detail"]:
                print(f"    -平:  {g['closed_detail']}")


def cmd_check() -> None:
    cfg = load_config()
    client = _make_live_client(cfg)
    acc = client.get_account_summary()
    hedge = client.read_hedge_mode()
    positions = client.get_all_short_positions()
    print(
        f"OK | mode={cfg.mode} | hedge_mode={hedge} | "
        f"wallet={acc['wallet_balance']:.2f}U | avail={acc['available_balance']:.2f}U | "
        f"equity={acc['margin_balance']:.2f}U | open_positions={len(positions)}"
    )


def cmd_sync_funding() -> None:
    cfg = load_config()
    res = sync_live_funding_history(cfg)
    print(f"已校准已平仓 {len(res['closed_updates'])} 笔、当前持仓 {len(res['open_updates'])} 笔：")
    for item in res["closed_updates"]:
        print(
            f"  [CLOSED #{item['id']}] {item['symbol']:10s} | 资费 {item['old_funding']:+.3f} -> {item['new_funding']:+.3f} U "
            f"| 净盈亏 {item['old_net']:+.2f} -> {item['new_net']:+.2f} U"
        )
    for item in res["open_updates"]:
        print(
            f"  [OPEN]      {item['symbol']:10s} | 资费 {item['old_funding']:+.3f} -> {item['new_funding']:+.3f} U"
        )
    if res["live_equity_usd"] is not None:
        print(f"最新实盘净值: {res['live_equity_usd']:.2f} U")


def main() -> None:
    parser = argparse.ArgumentParser(description="1h 山寨破位纯空（Donchian Short + DVOL双排雷）服务")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_once = sub.add_parser("once", help="立即执行一次 1h 门控检查与破位扫描")
    p_once.add_argument("--force", action="store_true", help="忽略当前小时去重强制执行")
    p_once.add_argument("--no-notify", action="store_true", help="本次不发送企业微信推送")
    sub.add_parser("run", help="启动常驻运行循环（按 DONCHIAN_MODE 决定 DRY_RUN/LIVE）")
    p_st = sub.add_parser("status", help="查看当前空单持仓、历史流水、门控状态与净值")
    p_st.add_argument("--no-refresh", action="store_true", help="不拉实时价格，直接读本地库")
    sub.add_parser("check", help="校验实盘子账户 API 连通性、余额与持仓模式（只读不下单）")
    sub.add_parser("sync-funding", help="从币安 /fapi/v1/income 回填所有平仓与持仓的真实资金费率")

    args = parser.parse_args()
    cfg = load_config()
    if args.cmd == "once":
        run_hourly_cycle(cfg, force=args.force, send_notify=not args.no_notify)
    elif args.cmd == "run":
        run_daemon(cfg)
    elif args.cmd == "status":
        cmd_status(refresh=not args.no_refresh)
    elif args.cmd == "check":
        cmd_check()
    elif args.cmd == "sync-funding":
        cmd_sync_funding()


if __name__ == "__main__":
    main()
