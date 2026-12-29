"""命令行入口：uv run python -m cs_mom_live [once|run|status]"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime

from .config import DISPLAY_ZONE, load_config
from .engine import poll_once, run_daemon, run_rebalance_cycle
from .storage import get_realized_summary, load_open_legs, open_db


def _fmt_ts(iso_str: str) -> str:
    try:
        return datetime.fromisoformat(iso_str).astimezone(DISPLAY_ZONE).strftime("%m-%d %H:%M")
    except Exception:
        return iso_str


def cmd_status(cfg, refresh: bool = True) -> None:
    if refresh:
        try:
            poll_once(cfg)
        except Exception as exc:
            print(f"[提示] 实时行情刷新失败，展示上次缓存: {exc}")

    legs = load_open_legs(cfg.db_path)
    real = get_realized_summary(cfg.db_path)

    longs = [l for l in legs.values() if l.side == "LONG"]
    shorts = [l for l in legs.values() if l.side == "SHORT"]
    tot_unreal = sum(l.unrealized_pnl_usd for l in legs.values())
    tot_open_fr = sum(l.funding_pnl_usd for l in legs.values())
    tot_notional = sum(l.notional_usd for l in legs.values())
    tot_margin = sum(l.margin_usd for l in legs.values())
    est_open_fee = tot_notional * cfg.taker_fee_rate
    tot_equity_pnl = real["net"] + tot_unreal + tot_open_fr - est_open_fee
    mode_tag = f"LIVE 实盘 · {cfg.margin_type}" if cfg.is_live else "DRY_RUN 模拟"

    print("=" * 98)
    print(
        f"方向 2（cs_mom_live · {mode_tag}）状态总览 | Rank {cfg.rank_min}~{cfg.rank_max} | "
        f"14d 动量 | 每腿 {cfg.leg_notional_usd:.0f} U | 目标杠杆 {cfg.target_leverage}x(自动钳位)"
    )
    print("=" * 98)
    print(
        f"当前持仓: {len(longs)} 多 + {len(shorts)} 空 (总名义 {tot_notional:.0f} U / 占保证金 {tot_margin:.1f} U) | "
        f"已平仓笔数: {int(real['count'])} (胜 {int(real['wins'])})"
    )
    print(
        f"已实现净利: {real['net']:+.2f} U (毛利 {real['gross']:+.2f} / 资费 {real['funding']:+.2f} / 手续费 -{real['fee']:.2f})\n"
        f"当前持仓浮盈: {tot_unreal:+.2f} U (含持仓资费 {tot_open_fr:+.2f} U, 扣开仓手续费约 -{est_open_fee:.2f} U)\n"
        f"合计总净值变动: {tot_equity_pnl:+.2f} U ({tot_equity_pnl / max(1.0, cfg.leg_notional_usd * 2 * cfg.k_legs) * 100:+.2f}%)"
    )

    if legs:
        print(f"\n--- 当前持仓（{len(legs)} 腿）---")
        print(f"{'币种':12s} {'方向':5s} {'杠杆':>4s} {'保证金':>6s} {'30d排名':>6s} {'入场14d':>8s} {'开仓价':>10s} {'现价':>10s} {'止损价':>10s} {'浮盈U':>8s} {'涨跌%':>7s} {'SL单':>10s}")
        for l in sorted(legs.values(), key=lambda x: (0 if x.side == "LONG" else 1, -x.unrealized_pnl_usd)):
            pct = l.unrealized_pnl_usd / l.notional_usd * 100 if l.notional_usd > 0 else 0.0
            sl_tag = (l.sl_order_id[-8:] if l.sl_order_id else ("PENDING" if cfg.is_live else "-"))
            print(
                f"{l.symbol:12s} {l.side:5s} {l.leverage:3d}x {l.margin_usd:5.1f}U {l.entry_vol_rank:6d} {l.entry_mom_14d*100:+7.1f}% "
                f"{l.entry_price:10.5g} {l.last_mark_price:10.5g} {l.stop_price:10.5g} "
                f"{l.unrealized_pnl_usd:+8.2f} {pct:+6.2f}% {sl_tag:>10s}"
            )

    with closing(open_db(cfg.db_path)) as db:
        trades = db.execute("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 15").fetchall()
        logs = db.execute("SELECT * FROM rebalance_logs ORDER BY id DESC LIMIT 6").fetchall()

    if trades:
        print("\n--- 最近已平仓模拟记录（最多 15 笔）---")
        print(f"{'平仓时间':11s} {'币种':12s} {'方向':5s} {'开仓价':>10s} {'平仓价':>10s} {'净盈亏U':>8s} {'净%':>7s} {'原因':14s}")
        for t in trades:
            print(
                f"{_fmt_ts(t['closed_at']):11s} {t['symbol']:12s} {t['side']:5s} "
                f"{t['entry_price']:10.5g} {t['exit_price']:10.5g} "
                f"{t['net_pnl_usd']:+8.2f} {t['net_pnl_pct']*100:+6.2f}% {t['reason']:14s}"
            )

    if logs:
        print("\n--- 最近 8h 调仓日志 ---")
        for g in logs:
            print(
                f"  [{_fmt_ts(g['run_at'])}] slot={g['slot_key']} 池={g['pool_size']} | "
                f"开={g['opened_count']} 平={g['closed_count']} 持={g['held_count']} | "
                f"总盈亏={g['total_pnl_usd']:+.2f} U"
            )
            if g["opened_detail"]:
                print(f"    +开: {g['opened_detail']}")
            if g["closed_detail"]:
                print(f"    -平: {g['closed_detail']}")
            if g["skipped_funding"]:
                print(f"    !资费屏蔽空头: {g['skipped_funding']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="方向 2 截面动量轮动（DRY_RUN 模拟 / LIVE 主账户实盘）")
    parser.add_argument("--mode", choices=["DRY_RUN", "LIVE"], default=None, help="运行模式（默认读取 .env CS_MOM_MODE）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_once = sub.add_parser("once", help="立即执行一次 8h 选币与调仓")
    p_once.add_argument("--force", action="store_true", help="忽略当前 slot 去重强制执行")
    sub.add_parser("run", help="启动常驻运行循环")
    p_st = sub.add_parser("status", help="查看当前持仓、平仓流水与盈亏汇总")
    p_st.add_argument("--no-refresh", action="store_true", help="不拉实时价格，直接读本地库")

    args = parser.parse_args()
    cfg = load_config(mode_override=args.mode)
    if args.cmd == "once":
        run_rebalance_cycle(cfg, force=args.force)
    elif args.cmd == "run":
        run_daemon(cfg)
    elif args.cmd == "status":
        cmd_status(cfg, refresh=not args.no_refresh)


if __name__ == "__main__":
    main()
