"""命令行入口：uv run python -m spot_vhb_live [--mode DRY_RUN|LIVE] [once|run|status]"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import logging
import sys

from .config import DISPLAY_ZONE, RuntimeConfig, load_config
from .engine import run_daemon, run_once
from .exchange import BinanceSpotClient
from .storage import StateStore
from .strategy import dec, metrics


def _fmt_ms(ts_ms: int | None) -> str:
    if not ts_ms:
        return "-"
    try:
        return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d")
    except Exception:
        return str(ts_ms)


def cmd_status(cfg: RuntimeConfig, *, refresh: bool = True) -> None:
    store = StateStore(cfg.db_path)
    positions = store.list_positions(cfg.account)
    pendings = store.list_pending(cfg.account)
    events = store.list_recent_events(cfg.account, limit=12)

    live_prices: dict[str, Decimal] = {}
    if refresh and positions:
        client = BinanceSpotClient.from_config(cfg)
        for _, coin, _ in positions:
            try:
                klines = client.get_klines(f"{coin}USDT", interval="1d", limit=1)
                if klines:
                    live_prices[coin] = dec(klines[-1][4])
            except Exception as exc:
                print(f"[提示] 拉取 {coin}USDT 现价失败，回退使用账本记录价: {exc}")

    mode_tag = "LIVE 实盘" if cfg.is_live else "DRY_RUN 模拟"
    print("=" * 104)
    print(
        f"现货 1D 水位分档价值维持（spot_vhb_live · {mode_tag}）| 账户: {cfg.account} | "
        f"每日触发: {cfg.schedule_time} (BJ) | DB: {cfg.db_path}"
    )
    print("=" * 104)

    if not positions:
        print("当前状态库尚无持仓建账记录。")
    else:
        total_equity = Decimal(0)
        total_capital = Decimal(0)
        total_cash = Decimal(0)
        total_realized = Decimal(0)
        total_profit = Decimal(0)
        print(
            f"{'币种':5s} {'永久目标U':>9s} {'持仓数量':>12s} {'参考价U':>10s} {'市值U':>9s} "
            f"{'账面现金U':>9s} {'已兑现U':>9s} {'总盈亏U':>10s} {'收益率':>8s} {'末次动作':>8s} {'信号日':>10s}"
        )
        for _, coin, st in positions:
            ref_price = live_prices.get(coin) or dec(st.get("lastPrice") or st.get("openingPrice") or 0)
            m = metrics(st, ref_price) if ref_price > 0 else {
                "equity": dec(st["cash"]),
                "capital": dec(st["totalContributed"]),
                "profit": Decimal(0),
                "returnPct": Decimal(0),
                "realized": dec(st["realizedProfit"]),
            }
            mv = dec(st["quantity"]) * ref_price
            total_equity += m["equity"]
            total_capital += m["capital"]
            total_cash += dec(st["cash"])
            total_realized += m["realized"]
            total_profit += m["profit"]
            print(
                f"{coin:5s} {dec(st['target']):9.2f} {dec(st['quantity']):12.6f} {ref_price:10.2f} "
                f"{mv:9.2f} {dec(st['cash']):9.2f} {m['realized']:+9.2f} "
                f"{m['profit']:+10.2f} {m['returnPct']:+7.2f}% "
                f"{str(st.get('lastAction') or '-'):>8s} {_fmt_ms(st.get('lastSignal')):>10s}"
            )
        ret_pct = (total_profit / total_capital * 100) if total_capital > 0 else Decimal(0)
        print("-" * 104)
        print(
            f"合计 | 总权益: {total_equity:.2f}U (含策略现金账面 {total_cash:.2f}U) | "
            f"累计本金: {total_capital:.2f}U | 累计已兑现: {total_realized:+.2f}U | "
            f"总盈亏: {total_profit:+.2f}U ({ret_pct:+.2f}%)"
        )

    if pendings:
        print(f"\n--- 待核对订单（{len(pendings)} 条）---")
        for _, coin, pend in pendings:
            print(
                f"  [{coin}] {pend.get('side')} {pend.get('amount')}U | "
                f"clientOrderId={pend.get('clientOrderId')} | signal={_fmt_ms(pend.get('signal'))}"
            )

    if events:
        print(f"\n--- 最近账本事件（最多 {len(events)} 条）---")
        for ev in events:
            print(f"  #{ev['id']:<4d} [{ev['created_at']}] {ev['coin']:4s} {ev['kind']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spot_vhb_live",
        description="现货 1D 水位分档价值维持策略（ETH/SOL/BNB，支持 DRY_RUN / LIVE）",
    )
    parser.add_argument(
        "--mode",
        choices=["DRY_RUN", "LIVE"],
        default=None,
        help="运行模式（默认读取 .env 中的 SPOT_VHB_MODE）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_once = sub.add_parser("once", help="立即执行一次日线评估（可用于手动联调或外部定时调度）")
    p_once.add_argument("--coin", default=None, help="仅执行指定币种（如 ETH / SOL / BNB）")

    sub.add_parser("run", help="启动轻量常驻守护进程，每日 08:03（北京时间）自动执行")

    p_st = sub.add_parser("status", help="查看当前 SQLite 账本持仓、待核对订单与最近事件")
    p_st.add_argument("--no-refresh", action="store_true", help="不拉取实时价格，直接按账本价格估算")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = build_parser().parse_args(argv)
    cfg = load_config(mode_override=args.mode)

    if args.cmd == "once":
        outcomes = run_once(cfg, coin_filter=args.coin)
        return 1 if any(r.status == "error" for r in outcomes) else 0
    if args.cmd == "run":
        try:
            run_daemon(cfg)
        except KeyboardInterrupt:
            print("已手动停止 spot_vhb_live。")
        return 0
    if args.cmd == "status":
        cmd_status(cfg, refresh=not args.no_refresh)
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
