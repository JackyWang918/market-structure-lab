"""极端资金费率（新加坡实盘）与截面动量（新加坡模拟）本地只读监控面板。

启动方式：
    uv run python -m funding_snipe_monitor dashboard --port 8520
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import importlib
import json
from pathlib import Path
import sqlite3
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import plotly.graph_objects as go
import streamlit as st

from cs_mom_live.config import load_config as load_cs_mom_config
from cs_mom_live.storage import get_realized_summary as cs_mom_realized_summary, open_db as open_cs_mom_db
from cs_mom_live.vps_sync import VPS_CS_MOM_MIRROR_DB
from funding_snipe_monitor.config import DISPLAY_ZONE, load_config
from funding_snipe_monitor.storage import (
    list_all_trades,
    list_equity_curve,
    list_recent_logs,
    list_watchlist,
    read_monitor_summary,
)
from donchian_short_live.config import DB_PATH as DONCHIAN_LOCAL_DB, load_config as load_donchian_config
from donchian_short_live.storage import get_realized_summary as donchian_realized_summary, open_db as open_donchian_db
from pairs_micro_sim.config import DB_PATH as PAIRS_LOCAL_DB, PairsSimConfig
from funding_snipe_monitor import vps_sync as _vps_sync_mod
if not hasattr(_vps_sync_mod, "PAIRS_SIM_MIRROR_DB"):
    importlib.reload(_vps_sync_mod)
VPS_MIRROR_DB = _vps_sync_mod.VPS_MIRROR_DB
ZEC_SIM_MIRROR_DB = _vps_sync_mod.ZEC_SIM_MIRROR_DB
DONCHIAN_MIRROR_DB = _vps_sync_mod.DONCHIAN_MIRROR_DB
PAIRS_SIM_MIRROR_DB = _vps_sync_mod.PAIRS_SIM_MIRROR_DB
sync_all_vps_snapshots = _vps_sync_mod.sync_all_vps_snapshots

STATUS_LABELS = {
    "OPEN": "🔴 持仓中",
    "QUALIFIED": "🔥 准触发(达标)",
    "LOW_LIQ": "⚠️ 资费达标/量不足",
    "WATCHING": "👀 观察中",
}


def fmt_ts(ms: int | None, with_sec: bool = True) -> str:
    if not ms:
        return "—"
    dt = datetime.fromtimestamp(ms / 1000, tz=UTC).astimezone(DISPLAY_ZONE)
    return dt.strftime("%m-%d %H:%M:%S" if with_sec else "%m-%d %H:%M")


def fmt_countdown(sec: int) -> str:
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def fmt_vol(v: float | None) -> str:
    if v is None:
        return "—"
    if v >= 1e6:
        return f"{v / 1e6:.2f}M U"
    if v >= 1e3:
        return f"{v / 1e3:.0f}K U"
    return f"{v:.0f} U"


def compute_stats(trades: list[dict], initial_equity: float, current_equity: float) -> dict:
    closed = [t for t in trades if t["status"] == "CLOSED" and t["net_pnl_usdt"] is not None]
    wins = [t["net_pnl_usdt"] for t in closed if t["net_pnl_usdt"] > 0]
    losses = [-t["net_pnl_usdt"] for t in closed if t["net_pnl_usdt"] < 0]
    pf = (sum(wins) / sum(losses)) if losses else (99.0 if wins else 0.0)
    wr = (len(wins) / len(closed)) if closed else 0.0
    total_pnl = sum(float(t["net_pnl_usdt"]) for t in closed) if closed else (current_equity - initial_equity)
    total_ret = total_pnl / initial_equity if initial_equity > 0 else 0.0

    eqs = [initial_equity] + [float(t["equity_after"]) for t in reversed(closed) if t["equity_after"] is not None]
    peak = eqs[0]
    max_dd = 0.0
    for eq in eqs:
        peak = max(peak, eq)
        dd = eq / peak - 1.0
        if dd < max_dd:
            max_dd = dd
    return {
        "closed_count": len(closed),
        "open_count": sum(1 for t in trades if t["status"] == "OPEN"),
        "win_rate": wr,
        "pf": pf,
        "total_pnl": total_pnl,
        "total_ret": total_ret,
        "max_dd": max_dd,
    }


def make_equity_chart(curve: list[dict], ref_equity: float) -> go.Figure:
    xs = [
        datetime.fromtimestamp(r["ts_ms"] / 1000, tz=UTC).astimezone(DISPLAY_ZONE).replace(tzinfo=None)
        for r in curve
    ]
    ys = [float(r["equity_usdt"]) for r in curve]
    notes = [r.get("note") or "" for r in curve]
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=xs,
            y=ys,
            mode="lines+markers",
            name="净值 (USDT)",
            line=dict(color="#47CEB1", width=2.5),
            marker=dict(size=6),
            text=notes,
            hovertemplate="%{x|%m-%d %H:%M}<br>净值: %{y:.2f} U<br>%{text}<extra></extra>",
        )
    )
    fig.add_hline(y=ref_equity, line_dash="dot", line_color="#708596")
    fig.update_layout(
        height=320,
        margin=dict(l=16, r=16, t=24, b=24),
        xaxis_title="",
        yaxis_title="净值 (USDT)",
        hovermode="x unified",
    )
    return fig


def _render_live_body(cfg, db_path: Path) -> None:
    if not db_path.is_file():
        st.info("尚未拉取新加坡实盘镜像，请点击右上角「🔄 同步新加坡数据」拉取最新只读快照。")
        return

    summary = read_monitor_summary(db_path)
    watchlist = list_watchlist(db_path)
    trades = list_all_trades(db_path, limit=200)
    curve = list_equity_curve(db_path)
    logs = list_recent_logs(db_path, limit=120)

    now_ms = int(datetime.now(UTC).timestamp() * 1000)

    main_trades = [t for t in trades if t.get("mode") != "POS_DRY_RUN"]
    pos_dryrun_trades = [t for t in trades if t.get("mode") == "POS_DRY_RUN"]

    ref_init_eq = float(curve[0]["equity_usdt"]) if curve else cfg.initial_equity_usdt
    current_equity = float(summary.get("equity_usdt", ref_init_eq))
    stats = compute_stats(main_trades, ref_init_eq, current_equity)

    # 核心指标卡片
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    with c1:
        mtime_ms = int(db_path.stat().st_mtime * 1000)
        st.metric(
            "新加坡镜像快照",
            "🇸🇬 LIVE 只读",
            f"同步于 {fmt_ts(mtime_ms)}",
        )
    with c2:
        st.metric(
            "全市场覆盖 / 观察池",
            f"{summary.get('total_symbols_scanned', '0')} 币",
            f"观察 {summary.get('watch_count', '0')} ｜ 准触发 {summary.get('qualified_count', '0')}",
        )
    with c3:
        st.metric(
            "合约钱包余额",
            f"{current_equity:.2f} U",
            f"策略累计 {stats['total_pnl']:+.2f} U ({stats['total_ret']*100:+.2f}%)",
        )
    with c4:
        st.metric(
            "实盘成交笔数",
            f"{stats['closed_count']} 笔",
            f"当前持仓 {stats['open_count']} 笔",
        )
    with c5:
        st.metric(
            "胜率 / PF",
            f"{stats['win_rate']*100:.1f}%" if stats["closed_count"] else "—",
            f"PF {stats['pf']:.2f}" if stats["closed_count"] else "等待首笔成交",
        )
    with c6:
        st.metric(
            "策略最大回撤",
            f"{stats['max_dd']*100:.2f}%",
            f"固定 {cfg.live_notional_usdt:.0f}U · 逐仓{cfg.live_leverage}x",
        )

    last_err = summary.get("last_error", "")
    if last_err:
        st.warning(f"最近一次扫描告警：{last_err}")

    tab_watch, tab_trades, tab_logs = st.tabs(
        ["🔍 实时监听与观察池", "📈 成交记录与收益", "📝 运行日志与规则说明"]
    )

    # ---------------- Tab 1: 实时监听与观察池 ----------------
    with tab_watch:
        open_trades = [t for t in trades if t["status"] == "OPEN"]
        if open_trades:
            st.subheader("🔴 当前持仓（6 分钟事件窗口实时跟踪）")
            open_rows = []
            for t in open_trades:
                ep = float(t["entry_price"])
                lp = float(t["last_price"] or ep)
                qty = float(t["qty"])
                notional = float(t["notional_usdt"])
                is_long = str(t.get("side") or "SHORT").upper() == "LONG"
                if is_long:
                    unrl_px = (lp - ep) * qty
                    est_fr = -notional * float(t["trigger_fr"])
                else:
                    unrl_px = (ep - lp) * qty
                    est_fr = notional * float(t["trigger_fr"])
                est_fee = notional * (cfg.taker_fee_rate * 2.0)
                est_net = unrl_px + est_fr - est_fee
                exit_rem = max(0, (int(t["settlement_time_ms"]) + cfg.hold_after_settle_sec * 1000 - now_ms) // 1000)
                open_rows.append(
                    {
                        "方向": "🟢 多(正资费模拟)" if is_long else "🔴 空(负资费反空)",
                        "币种": t["symbol"],
                        "开仓时间": fmt_ts(t["entry_time_ms"]),
                        "预测资费": f"{float(t['trigger_fr'])*100:+.3f}%",
                        "开仓均价": f"{ep:.6g}",
                        "最新平仓盘口": f"{lp:.6g}",
                        "硬止损价(±5%)": f"{float(t['sl_price']):.6g}",
                        "估算净盈亏(含资费)": f"{est_net:+.2f} U ({est_net/notional*100:+.2f}%)",
                        "距5m平仓": fmt_countdown(exit_rem),
                    }
                )
            st.dataframe(open_rows, use_container_width=True, hide_index=True)

        neg_list = [w for w in watchlist if w["side_bucket"] == "NEG"]
        pos_list = [w for w in watchlist if w["side_bucket"] == "POS"]
        pos_list.sort(key=lambda x: x["funding_rate"], reverse=True)

        st.subheader(f"🔥 负资金费率重点观察榜（≤ {cfg.watch_neg_fr*100:.2f}%，共 {len(neg_list)} 个）")
        if neg_list:
            neg_rows = []
            for w in neg_list:
                rem = max(0, (int(w["next_funding_time_ms"]) - now_ms) // 1000)
                neg_rows.append(
                    {
                        "状态": STATUS_LABELS.get(w["status"], w["status"]),
                        "币种": w["symbol"],
                        "预测资费": f"{float(w['funding_rate'])*100:+.4f}%",
                        "结算倒计时": fmt_countdown(rem),
                        "30m成交额": fmt_vol(w["vol_30m_usdt"]),
                        "标记价": f"{float(w['mark_price']):.6g}",
                        "基差(标-指)": f"{float(w['basis_pct'])*100:+.3f}%",
                        "实时盘口点差": f"{float(w['spread_pct'])*100:.3f}%" if w["spread_pct"] is not None else "—",
                        "买一 / 卖一": (
                            f"{float(w['bid1']):.6g} / {float(w['ask1']):.6g}"
                            if w["bid1"] and w["ask1"]
                            else "—"
                        ),
                    }
                )
            st.dataframe(neg_rows, use_container_width=True, hide_index=True)
        else:
            st.info(f"当前全市场没有负费率 ≤ {cfg.watch_neg_fr*100:.2f}% 的标的，守护进程持续监听中。")

        has_active_pos = any(w["status"] in ("QUALIFIED", "OPEN") for w in pos_list)
        pos_title = (
            f"🧪 极端正资金费率观察榜（≥ +{cfg.watch_pos_fr*100:.2f}%，≥ +{cfg.trigger_pos_fr*100:.2f}% 且 ≥ {cfg.pos_min_vol_30m_usdt/1e6:.0f}M U 触发模拟开多，共 {len(pos_list)} 个）"
            if cfg.enable_pos_dryrun
            else f"📊 极端正资金费率对照观察榜（≥ +{cfg.watch_pos_fr*100:.2f}%，共 {len(pos_list)} 个）"
        )
        with st.expander(pos_title, expanded=has_active_pos):
            if pos_list:
                pos_rows = [
                    {
                        "状态": STATUS_LABELS.get(w["status"], w["status"]),
                        "币种": w["symbol"],
                        "预测资费": f"{float(w['funding_rate'])*100:+.4f}%",
                        "结算倒计时": fmt_countdown(max(0, (int(w["next_funding_time_ms"]) - now_ms) // 1000)),
                        "30m成交额": fmt_vol(w["vol_30m_usdt"]),
                        "标记价": f"{float(w['mark_price']):.6g}",
                        "基差(标-指)": f"{float(w['basis_pct'])*100:+.3f}%",
                        "盘口点差": f"{float(w['spread_pct'])*100:.3f}%" if w["spread_pct"] is not None else "—",
                        "买一 / 卖一": (
                            f"{float(w['bid1']):.6g} / {float(w['ask1']):.6g}"
                            if w["bid1"] and w["ask1"]
                            else "—"
                        ),
                    }
                    for w in pos_list
                ]
                st.dataframe(pos_rows, use_container_width=True, hide_index=True)
            else:
                st.caption("当前无极端正费率标的。")

    # ---------------- Tab 2: 成交记录与收益 ----------------
    with tab_trades:
        st.subheader("📈 资金曲线")
        if curve:
            st.plotly_chart(make_equity_chart(curve, ref_init_eq), use_container_width=True)
        else:
            st.info("暂无净值曲线数据。")

        st.subheader("🧾 新加坡实盘成交台账（含实测滑点与币安订单号）")
        if main_trades:
            t_rows = []
            for t in main_trades:
                row = {
                    "ID": t["id"],
                    "状态": "持仓中" if t["status"] == "OPEN" else (t["exit_reason"] or "已平仓"),
                    "币种": t["symbol"],
                    "开仓时间": fmt_ts(t["entry_time_ms"]),
                    "平仓时间": fmt_ts(t["exit_time_ms"]),
                    "触发/实结资费": (
                        f"{float(t['trigger_fr'])*100:+.3f}% / {float(t['actual_fr'])*100:+.3f}%"
                        if t["actual_fr"] is not None
                        else f"{float(t['trigger_fr'])*100:+.3f}% / —"
                    ),
                    "名义U": f"{float(t['notional_usdt']):.1f}",
                    "开空价": f"{float(t['entry_price']):.6g}",
                    "平空价": f"{float(t['exit_price']):.6g}" if t["exit_price"] else "—",
                    "开仓滑点": (
                        f"{float(t['entry_slippage_bps']):+.1f} bps"
                        if t.get("entry_slippage_bps") is not None
                        else f"点差 {float(t['entry_spread_pct'])*100:.3f}%"
                    ),
                    "价格PnL": f"{float(t['price_pnl_usdt']):+.2f} U" if t["price_pnl_usdt"] is not None else "—",
                    "资费支出": f"{float(t['funding_pnl_usdt']):+.2f} U" if t["funding_pnl_usdt"] is not None else "—",
                    "手续费": f"-{float(t['fee_usdt']):.2f} U" if t["fee_usdt"] is not None else "—",
                    "净盈亏": (
                        f"{float(t['net_pnl_usdt']):+.2f} U ({float(t['net_return_pct'])*100:+.2f}%)"
                        if t["net_pnl_usdt"] is not None
                        else "—"
                    ),
                    "盘中最大不利": f"+{float(t['max_adverse_pct'])*100:.2f}%",
                    "平仓后净值": f"{float(t['equity_after']):.2f} U" if t["equity_after"] is not None else "—",
                }
                t_rows.append(row)
            st.dataframe(t_rows, use_container_width=True, hide_index=True)
        else:
            st.info("暂无主线成交记录。")

        st.divider()
        st.subheader(
            f"🧪 正费率副策略模拟台账（≥ +{cfg.trigger_pos_fr*100:.2f}% 付费做多逼空 · 仅 DRY_RUN，独立记账）"
        )
        pos_closed = [t for t in pos_dryrun_trades if t["status"] == "CLOSED" and t["net_pnl_usdt"] is not None]
        pos_wins = [float(t["net_pnl_usdt"]) for t in pos_closed if float(t["net_pnl_usdt"]) > 0]
        pos_losses = [-float(t["net_pnl_usdt"]) for t in pos_closed if float(t["net_pnl_usdt"]) < 0]
        pos_pf = (sum(pos_wins) / sum(pos_losses)) if pos_losses else (99.0 if pos_wins else 0.0)
        pos_wr = (len(pos_wins) / len(pos_closed)) if pos_closed else 0.0
        pos_net = sum(float(t["net_pnl_usdt"]) for t in pos_closed)
        pc1, pc2, pc3, pc4 = st.columns(4)
        pc1.metric("模拟成交笔数", f"{len(pos_closed)} 笔", f"持仓中 {len(pos_dryrun_trades) - len(pos_closed)} 笔")
        pc2.metric("胜率", f"{pos_wr*100:.1f}%" if pos_closed else "—")
        pc3.metric("PF", f"{pos_pf:.2f}" if pos_closed else "—")
        pc4.metric("累计模拟净利", f"{pos_net:+.2f} U", f"固定 {cfg.pos_dryrun_notional_usdt:.0f}U/笔")
        if pos_dryrun_trades:
            p_rows = []
            for t in pos_dryrun_trades:
                p_rows.append(
                    {
                        "ID": t["id"],
                        "状态": "持仓中" if t["status"] == "OPEN" else (t["exit_reason"] or "已平仓"),
                        "币种": t["symbol"],
                        "开仓时间": fmt_ts(t["entry_time_ms"]),
                        "平仓时间": fmt_ts(t["exit_time_ms"]),
                        "触发/实结资费": (
                            f"{float(t['trigger_fr'])*100:+.3f}% / {float(t['actual_fr'])*100:+.3f}%"
                            if t["actual_fr"] is not None
                            else f"{float(t['trigger_fr'])*100:+.3f}% / —"
                        ),
                        "30m量": fmt_vol(t["vol_30m_usdt"]),
                        "开多价(卖一)": f"{float(t['entry_price']):.6g}",
                        "平多价(买一)": f"{float(t['exit_price']):.6g}" if t["exit_price"] else "—",
                        "点差": f"{float(t['entry_spread_pct'])*100:.3f}%",
                        "价格PnL": f"{float(t['price_pnl_usdt']):+.2f} U" if t["price_pnl_usdt"] is not None else "—",
                        "资费支出": f"{float(t['funding_pnl_usdt']):+.2f} U" if t["funding_pnl_usdt"] is not None else "—",
                        "净盈亏": (
                            f"{float(t['net_pnl_usdt']):+.2f} U ({float(t['net_return_pct'])*100:+.2f}%)"
                            if t["net_pnl_usdt"] is not None
                            else "—"
                        ),
                        "最大回撤": f"-{float(t['max_adverse_pct'])*100:.2f}%",
                    }
                )
            st.dataframe(p_rows, use_container_width=True, hide_index=True)
        else:
            st.caption(
                f"暂无正费率模拟记录（待全市场出现预测资费 ≥ +{cfg.trigger_pos_fr*100:.2f}% 且 30m 成交额 ≥ {cfg.pos_min_vol_30m_usdt/1e6:.0f}M U 时自动触发）。"
            )

    # ---------------- Tab 3: 运行日志与规则说明 ----------------
    with tab_logs:
        col_l, col_r = st.columns([2, 1])
        with col_l:
            st.subheader("📝 最近运行日志")
            if logs:
                log_rows = [
                    {
                        "时间": fmt_ts(r["ts_ms"]),
                        "级别": r["level"],
                        "币种": r["symbol"] or "—",
                        "详情": r["message"],
                    }
                    for r in logs
                ]
                st.dataframe(log_rows, use_container_width=True, hide_index=True)
            else:
                st.caption("暂无日志。")
        with col_r:
            st.subheader("⚙️ 当前策略规则")
            st.markdown(
                f"""
                - **视图模式**：🇸🇬 新加坡实盘（本地只读镜像，绝不触碰远端下单）
                - **开空条件**：结前 `20s ~ 65s` · 预测资费 `≤ {cfg.trigger_neg_fr*100:.2f}%` · 30m量 `≥ {cfg.min_vol_30m_usdt/1e6:.1f}M U`
                - **实盘仓位**：单笔固定 **`{cfg.live_notional_usdt:.0f} U`** 名义 · 逐仓 **`{cfg.live_leverage}x`**（占 `{cfg.live_notional_usdt/cfg.live_leverage:.0f} U`）
                - **并发与留底**：同整点最多 `{cfg.max_concurrent_positions}` 笔 · 可用余额留底 `≥ {cfg.live_min_avail_usdt:.0f} U` 保护主线
                - **服务端风控**：开仓即挂币安 `STOP_MARKET` `+{cfg.stop_loss_pct*100:.0f}%` 硬止损 · 结后 `{cfg.hold_after_settle_sec // 60}m` 平仓撤单
                - **正费率副策略（仅 DRY_RUN）**：预测资费 `≥ +{cfg.trigger_pos_fr*100:.2f}%` · 30m量 `≥ {cfg.pos_min_vol_30m_usdt/1e6:.1f}M U` · `ask1` 开多 / `bid1` 平多 · 固定 `{cfg.pos_dryrun_notional_usdt:.0f} U` 独立模拟记账（绝不下实盘）
                - **屏蔽标的**：`ETHUSDT` / `BTCUSDT`
                """
            )


def _fmt_iso_bj(iso_str: str) -> str:
    try:
        return datetime.fromisoformat(iso_str).astimezone(DISPLAY_ZONE).strftime("%m-%d %H:%M")
    except Exception:
        return iso_str


def _render_cs_mom_body(db_path: Path) -> None:
    if not db_path.is_file():
        st.info("尚未拉取新加坡截面动量模拟盘镜像，请点击右上角「🔄 同步新加坡数据」拉取最新只读快照。")
        return

    cs_cfg = load_cs_mom_config()
    real = cs_mom_realized_summary(db_path)
    with closing(open_cs_mom_db(db_path)) as db:
        legs = [dict(r) for r in db.execute("SELECT * FROM open_legs ORDER BY side, symbol").fetchall()]
        closed_trades = [dict(r) for r in db.execute("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 100").fetchall()]
        reb_logs = [dict(r) for r in db.execute("SELECT * FROM rebalance_logs ORDER BY id DESC LIMIT 60").fetchall()]

    target_lev = getattr(cs_cfg, "target_leverage", 10)
    longs = [l for l in legs if l["side"] == "LONG"]
    shorts = [l for l in legs if l["side"] == "SHORT"]
    tot_unreal = sum(float(l["unrealized_pnl_usd"]) for l in legs)
    tot_open_fr = sum(float(l["funding_pnl_usd"]) for l in legs)
    tot_notional = sum(float(l["notional_usd"]) for l in legs)
    tot_margin = sum(float(l.get("margin_usd", float(l["notional_usd"]) / max(1, int(l.get("leverage", target_lev))))) for l in legs)
    est_open_fee = tot_notional * cs_cfg.taker_fee_rate
    base_cap = max(1.0, cs_cfg.leg_notional_usd * 2 * cs_cfg.k_legs)
    tot_pnl = real["net"] + tot_unreal + tot_open_fr - est_open_fee
    wr = (real["wins"] / real["count"] * 100.0) if real["count"] > 0 else 0.0

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    mtime_ms = int(db_path.stat().st_mtime * 1000)
    with c1:
        st.metric("新加坡镜像快照", "🇸🇬 DRY_RUN 只读", f"同步于 {fmt_ts(mtime_ms)}")
    with c2:
        st.metric("当前模拟持仓", f"{len(longs)} 多 / {len(shorts)} 空", f"名义 {tot_notional:.0f} U · 保证金 {tot_margin:.1f} U")
    with c3:
        st.metric("合计模拟总盈亏", f"{tot_pnl:+.2f} U", f"{tot_pnl / base_cap * 100:+.2f}% (1000U口径)")
    with c4:
        st.metric("当前持仓浮盈", f"{tot_unreal:+.2f} U", f"资费 {tot_open_fr:+.2f} U")
    with c5:
        st.metric("已实现净利", f"{real['net']:+.2f} U", f"手续费 -{real['fee']:.2f} U")
    with c6:
        st.metric("已平仓笔数 / 胜率", f"{int(real['count'])} 笔", f"胜率 {wr:.1f}% ({int(real['wins'])}胜)")

    t1, t2, t3 = st.tabs(["📌 当前持仓明细", "📈 净值走势与平仓记录", "📋 8h 调仓日志与规则"])

    with t1:
        if not legs:
            st.caption("当前无持仓。")
        else:
            rows = []
            for l in sorted(legs, key=lambda x: (0 if x["side"] == "LONG" else 1, -float(x["unrealized_pnl_usd"]))):
                notional = float(l["notional_usd"])
                unreal = float(l["unrealized_pnl_usd"])
                lev = int(l.get("leverage", target_lev))
                margin = float(l.get("margin_usd", notional / max(1, lev)))
                pct = unreal / notional * 100.0 if notional > 0 else 0.0
                rows.append(
                    {
                        "币种": l["symbol"],
                        "方向": "🟢 LONG" if l["side"] == "LONG" else "🔴 SHORT",
                        "实际杠杆": f"{lev}x",
                        "占用保证金(U)": round(margin, 1),
                        "30d排名": int(l["entry_vol_rank"]),
                        "入场14d涨幅": f"{float(l['entry_mom_14d'])*100:+.1f}%",
                        "开仓价": f"{float(l['entry_price']):.6g}",
                        "最新标记价": f"{float(l['last_mark_price']):.6g}",
                        "-20%止损价": f"{float(l['stop_price']):.6g}",
                        "浮盈 (U)": round(unreal, 2),
                        "浮盈 (%)": f"{pct:+.2f}%",
                        "持仓资费 (U)": round(float(l["funding_pnl_usd"]), 3),
                        "开仓时间": _fmt_iso_bj(l["opened_at"]),
                    }
                )
            st.dataframe(rows, use_container_width=True, hide_index=True)

    with t2:
        if len(reb_logs) >= 1:
            ordered = list(reversed(reb_logs))
            xs = [datetime.fromisoformat(r["run_at"]).astimezone(DISPLAY_ZONE).replace(tzinfo=None) for r in ordered]
            ys = [float(r["total_pnl_usd"]) for r in ordered]
            fig = go.Figure()
            fig.add_trace(
                go.Scatter(
                    x=xs,
                    y=ys,
                    mode="lines+markers",
                    name="累计盈亏 (USDT)",
                    line=dict(color="#47CEB1", width=2.5),
                    marker=dict(size=6),
                    hovertemplate="%{x|%m-%d %H:%M}<br>总盈亏: %{y:+.2f} U<extra></extra>",
                )
            )
            fig.add_hline(y=0.0, line_dash="dot", line_color="#708596")
            fig.update_layout(height=280, margin=dict(l=16, r=16, t=20, b=20), yaxis_title="总盈亏 (USDT)", hovermode="x unified")
            st.plotly_chart(fig, use_container_width=True)

        st.subheader("已平仓模拟记录")
        if not closed_trades:
            st.caption("暂无已平仓记录（每 8h 调仓或触发 -20% 止损后自动记录）。")
        else:
            t_rows = [
                {
                    "平仓时间": _fmt_iso_bj(t["closed_at"]),
                    "币种": t["symbol"],
                    "方向": "🟢 LONG" if t["side"] == "LONG" else "🔴 SHORT",
                    "开仓价": f"{t['entry_price']:.6g}",
                    "平仓价": f"{t['exit_price']:.6g}",
                    "毛利 (U)": round(t["gross_pnl_usd"], 2),
                    "资费 (U)": round(t["funding_pnl_usd"], 3),
                    "手续费 (U)": round(-t["fee_usd"], 3),
                    "净盈亏 (U)": round(t["net_pnl_usd"], 2),
                    "净%": f"{t['net_pnl_pct']*100:+.2f}%",
                    "平仓原因": t["reason"],
                }
                for t in closed_trades
            ]
            st.dataframe(t_rows, use_container_width=True, hide_index=True)

    with t3:
        col_l, col_r = st.columns([3, 2])
        with col_l:
            st.subheader("最近 8h 调仓日志")
            if not reb_logs:
                st.caption("暂无调仓日志。")
            else:
                for g in reb_logs[:20]:
                    st.markdown(
                        f"- **`{_fmt_iso_bj(g['run_at'])}`** (`{g['slot_key']}`) | 池 `{g['pool_size']}` 币 | "
                        f"开 `{g['opened_count']}` / 平 `{g['closed_count']}` / 持 `{g['held_count']}` | "
                        f"总盈亏 **`{g['total_pnl_usd']:+.2f} U`**"
                    )
                    if g["opened_detail"]:
                        st.caption(f"  + 新开: {g['opened_detail']}")
                    if g["closed_detail"]:
                        st.caption(f"  - 平仓: {g['closed_detail']}")
                    if g["skipped_funding"]:
                        st.caption(f"  ! 负资费屏蔽空头: {g['skipped_funding']}")
        with col_r:
            st.subheader("⚙️ 方向 2 截面动量规则")
            st.markdown(
                f"""
                - **托管服务**：🇸🇬 新加坡 `cs-mom-dryrun.service`（本地只读镜像）
                - **动态币池**：过去 30d 成交额 **Rank `{cs_cfg.rank_min}~{cs_cfg.rank_max}`**（上市满 30d，与主线 ETH 和 H3b Top 12 物理隔离）
                - **核心打分**：每 8h（`00:00 / 08:00 / 16:00` 北京时间 `+45s`）按 **14d 涨跌幅**排序，多 Top `{cs_cfg.k_legs}` + 空 Bottom `{cs_cfg.k_legs}`
                - **省手续费缓冲**：`buf={cs_cfg.rank_buffer}`（在仓未跌出前 10 / 倒数前 10 不换手）
                - **风控与杠杆**：每腿固定名义 `{cs_cfg.leg_notional_usd:.0f} U`（可配置，共 `{base_cap:.0f} U`）；目标杠杆 **`{target_lev}x`**（单币平台上限更低时自动向下钳位，如 `5x`）；空头屏蔽 8h 资费 `≤ {cs_cfg.short_min_funding_8h*100:.2f}%`；每 60s 监测 **`-{cs_cfg.leg_stop_pct*100:.0f}%`** 单腿灾备硬止损
                """
            )


def _render_zec_sim_body(db_path: Path) -> None:
    if not db_path.is_file():
        st.info("尚未拉取新加坡「ZEC微观结构模拟」镜像，请点击右上角「🔄 同步新加坡数据」拉取最新快照。")
        return

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rt_row = conn.execute("SELECT value_json FROM runtime_state WHERE key = 'live_status'").fetchone()
        live = json.loads(rt_row["value_json"]) if rt_row else {}

        eq_rows = conn.execute(
            """
            SELECT ts_ms, strategy, mark_price, cash_balance, unrealized_pnl, equity,
                   max_dd_pct, inv_units, notional, flow_ratio_60s, atr_pct, trades_count, total_fees
            FROM equity_snapshots
            ORDER BY ts_ms ASC
            """
        ).fetchall()
        trade_rows = conn.execute(
            """
            SELECT id, ts_ms, strategy, side, action, price, qty, notional,
                   fee, realized_pnl, inv_units, flow_ratio, reason
            FROM trades
            ORDER BY id DESC
            LIMIT 300
            """
        ).fetchall()

    if not eq_rows:
        st.info("新加坡 ZEC 微观结构模拟服务已启动，暂无净值快照，请稍后再点「🔄 同步新加坡数据」。")
        return

    by_strat_eq: dict[str, list[dict]] = {"play1_cvd_mm": [], "play2_spike_sniper": []}
    for r in eq_rows:
        d = dict(r)
        by_strat_eq.setdefault(d["strategy"], []).append(d)

    trades = [dict(r) for r in trade_rows]
    p1_eqs = by_strat_eq.get("play1_cvd_mm", [])
    p2_eqs = by_strat_eq.get("play2_spike_sniper", [])
    p1_last = p1_eqs[-1] if p1_eqs else None
    p2_last = p2_eqs[-1] if p2_eqs else None

    p1_live = live.get("play1", {}) if isinstance(live, dict) else {}
    p2_live = live.get("play2", {}) if isinstance(live, dict) else {}

    def _strat_realized(name: str) -> tuple[float, int, int]:
        st_trades = [t for t in trades if t["strategy"] == name]
        rpnl = sum(float(t["realized_pnl"]) for t in st_trades)
        closings = [t for t in st_trades if t["action"].startswith(("CLOSE_", "REDUCE_", "STOP_"))]
        wins = sum(1 for t in closings if float(t["realized_pnl"]) - float(t["fee"]) > 0)
        return rpnl, len(closings), wins

    p1_rpnl, p1_closed, p1_wins = _strat_realized("play1_cvd_mm")
    p2_rpnl, p2_closed, p2_wins = _strat_realized("play2_spike_sniper")

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    mtime_ms = int(db_path.stat().st_mtime * 1000)
    with c1:
        st.metric("新加坡镜像快照", "🇸🇬 ZEC 模拟只读", f"同步于 {fmt_ts(mtime_ms)}")
    with c2:
        mark = float(live.get("mark_price") or (p1_last["mark_price"] if p1_last else 0.0))
        f60 = float(live.get("flow_ratio_60s") or (p1_last["flow_ratio_60s"] if p1_last else 0.0))
        atr = float(live.get("atr_pct") or ((p1_last["atr_pct"] * 100.0) if p1_last else 0.0))
        st.metric("ZEC 实时盘口", f"{mark:.2f} U", f"Flow60s {f60:+.2f} ｜ ATR {atr:.3f}%")
    with c3:
        if p1_last:
            eq1 = float(p1_last["equity"])
            ret1 = (eq1 - 1000.0) / 1000.0 * 100.0
            st.metric("玩法1·CVD做市 净值", f"{eq1:.2f} U", f"{ret1:+.2f}% ｜ 持仓 {int(p1_last['inv_units']):+d} 份")
        else:
            st.metric("玩法1·CVD做市 净值", "1000.00 U", "初始化中")
    with c4:
        if p1_last:
            st.metric(
                "玩法1 成交 / 回撤",
                f"{int(p1_last['trades_count'])} 笔",
                f"手续费 -{float(p1_last['total_fees']):.2f} U ｜ 回撤 {float(p1_last['max_dd_pct']):.2f}%",
            )
        else:
            st.metric("玩法1 成交 / 回撤", "0 笔", "—")
    with c5:
        if p2_last:
            eq2 = float(p2_last["equity"])
            ret2 = (eq2 - 1000.0) / 1000.0 * 100.0
            st_lbl = str(p2_live.get("sniper_state") or "IDLE")
            st.metric("玩法2·爆量狙击 净值", f"{eq2:.2f} U", f"{ret2:+.2f}% ｜ 状态 {st_lbl}")
        else:
            st.metric("玩法2·爆量狙击 净值", "1000.00 U", "初始化中")
    with c6:
        if p2_last:
            st.metric(
                "玩法2 成交 / 回撤",
                f"{int(p2_last['trades_count'])} 笔",
                f"手续费 -{float(p2_last['total_fees']):.2f} U ｜ 回撤 {float(p2_last['max_dd_pct']):.2f}%",
            )
        else:
            st.metric("玩法2 成交 / 回撤", "0 笔", "—")

    t1, t2, t3 = st.tabs(["📈 双策略收益对比", "🧾 虚拟成交明细", "⚙️ 实时挂单与规则"])

    with t1:
        fig = go.Figure()
        if p1_eqs:
            xs1 = [datetime.fromtimestamp(r["ts_ms"] / 1000, tz=UTC).astimezone(DISPLAY_ZONE).replace(tzinfo=None) for r in p1_eqs]
            ys1 = [float(r["equity"]) for r in p1_eqs]
            fig.add_trace(
                go.Scatter(
                    x=xs1,
                    y=ys1,
                    mode="lines",
                    name="玩法1: CVD避雷针做市",
                    line=dict(color="#47CEB1", width=2.4),
                    hovertemplate="%{x|%m-%d %H:%M}<br>玩法1净值: %{y:.2f} U<extra></extra>",
                )
            )
        if p2_eqs:
            xs2 = [datetime.fromtimestamp(r["ts_ms"] / 1000, tz=UTC).astimezone(DISPLAY_ZONE).replace(tzinfo=None) for r in p2_eqs]
            ys2 = [float(r["equity"]) for r in p2_eqs]
            fig.add_trace(
                go.Scatter(
                    x=xs2,
                    y=ys2,
                    mode="lines",
                    name="玩法2: 爆量插针狙击",
                    line=dict(color="#F5A623", width=2.4),
                    hovertemplate="%{x|%m-%d %H:%M}<br>玩法2净值: %{y:.2f} U<extra></extra>",
                )
            )
        fig.add_hline(y=1000.0, line_dash="dot", line_color="#708596")
        fig.update_layout(
            height=320,
            margin=dict(l=16, r=16, t=24, b=24),
            yaxis_title="账户净值 (USDT)",
            hovermode="x unified",
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
        )
        st.plotly_chart(fig, use_container_width=True)

        st.subheader("双策略核心指标对比")
        comp_rows = []
        for label, last, rpnl, closed_cnt, win_cnt in [
            ("玩法1 · CVD避雷针做市", p1_last, p1_rpnl, p1_closed, p1_wins),
            ("玩法2 · 爆量插针狙击", p2_last, p2_rpnl, p2_closed, p2_wins),
        ]:
            if not last:
                continue
            eq = float(last["equity"])
            wr_txt = f"{win_cnt / closed_cnt * 100:.1f}% ({win_cnt}/{closed_cnt})" if closed_cnt else "—"
            comp_rows.append(
                {
                    "策略": label,
                    "当前净值(U)": round(eq, 2),
                    "累计净收益(U)": round(eq - 1000.0, 2),
                    "收益率": f"{(eq - 1000.0) / 10.0:+.2f}%",
                    "已实现盈亏(U)": round(rpnl, 2),
                    "当前浮盈(U)": round(float(last["unrealized_pnl"]), 2),
                    "累计手续费(U)": round(-float(last["total_fees"]), 2),
                    "总成交笔数": int(last["trades_count"]),
                    "平仓胜率": wr_txt,
                    "最大回撤": f"{float(last['max_dd_pct']):.2f}%",
                    "当前持仓": f"{int(last['inv_units']):+d} 份 ({float(last['notional']):.0f} U)",
                }
            )
        st.dataframe(comp_rows, use_container_width=True, hide_index=True)

    with t2:
        filt = st.radio(
            "按策略筛选",
            ["全部", "玩法1: CVD做市", "玩法2: 爆量狙击"],
            horizontal=True,
            label_visibility="collapsed",
        )
        filtered = trades
        if filt.startswith("玩法1"):
            filtered = [t for t in trades if t["strategy"] == "play1_cvd_mm"]
        elif filt.startswith("玩法2"):
            filtered = [t for t in trades if t["strategy"] == "play2_spike_sniper"]

        if not filtered:
            st.caption("暂无虚拟成交记录（系统正实时监听盘口并等待穿透成交或爆量插针信号）。")
        else:
            name_map = {
                "play1_cvd_mm": "玩法1·CVD做市",
                "play2_spike_sniper": "玩法2·爆量狙击",
            }
            t_rows = [
                {
                    "成交时间": fmt_ts(int(t["ts_ms"])),
                    "策略": name_map.get(t["strategy"], t["strategy"]),
                    "方向": "🟢 BUY" if t["side"] == "BUY" else "🔴 SELL",
                    "动作": t["action"],
                    "成交价": f"{float(t['price']):.4f}",
                    "数量(ZEC)": round(float(t["qty"]), 4),
                    "名义金额(U)": round(float(t["notional"]), 1),
                    "手续费(U)": round(-float(t["fee"]), 4),
                    "已实现盈亏(U)": round(float(t["realized_pnl"]), 4),
                    "成交后库存": f"{int(t['inv_units']):+d} 份",
                    "当时Flow": f"{float(t['flow_ratio']):+.2f}",
                    "原因": t["reason"],
                }
                for t in filtered
            ]
            st.dataframe(t_rows, use_container_width=True, hide_index=True)

    with t3:
        from zec_micro_sim.config import CvdMakerConfig, SpikeSniperConfig

        p1_cfg = CvdMakerConfig()
        p2_cfg = SpikeSniperConfig()
        col_l, col_r = st.columns(2)
        blk_map = {0: "🟢 双边正常", 1: "🛑 扫货过热·停空", -1: "🛑 砸盘过猛·停多"}
        with col_l:
            st.subheader("玩法 1 · CVD 避雷针做市（实时挂单）")
            st.markdown(
                f"""
                - **当前买单价**：`{p1_live.get('bid_quote')}` ｜ **卖单价**：`{p1_live.get('ask_quote')}`
                - **CVD 避雷针状态**：{blk_map.get(int(p1_live.get('cvd_block', 0)), '—')}（阈值 `|Flow60s| > {p1_cfg.cvd_block_threshold:.2f}`）
                - **仓位与费率**：本金 `{p1_cfg.initial_capital:.0f} U`，单笔 `{p1_cfg.order_notional:.0f} U`，上限 `±{p1_cfg.max_units} 份`，Maker `{p1_cfg.maker_fee*100:.2f}%`
                - **间距与保护**：`{p1_cfg.atr_mult:.1f}x 60m-ATR`（限幅 `{p1_cfg.min_half_spread*100:.2f}% ~ {p1_cfg.max_half_spread*100:.2f}%`，每 `{p1_cfg.quote_refresh_sec:.0f}s` 重挂），`Skew = {p1_cfg.skew_ratio:.2f}`，前 `{p1_cfg.protect_max_units} 份`轻仓成本保护（`±{p1_cfg.profit_floor*100:.2f}%`），触发 **`-{p1_cfg.stop_loss_pct*100:.0f}%`** 市价硬止损
                """
            )
        with col_r:
            st.subheader("玩法 2 · 爆量插针狙击（实时状态）")
            st.markdown(
                f"""
                - **当前状态机**：`{p2_live.get('sniper_state', 'IDLE')}`
                - **进场挂单**：`{p2_live.get('entry_quote')}` ｜ **止盈单**：`{p2_live.get('tp_quote')}` ｜ **硬止损**：`{p2_live.get('sl_price')}`
                - **触发与过滤**：1m 成交额 `≥ {p2_cfg.vol_spike_mult:.1f}x` 30m 均值 且 振幅 `≥ max({p2_cfg.price_spike_pct*100:.2f}%, {p2_cfg.price_spike_atr_mult:.1f}x ATR)`；{p2_cfg.trend_window_bars}m 趋势 `≥ ±{p2_cfg.trend_block_pct*100:.2f}%` 禁逆势；等 20s `FlowRatio` 拐头 `±{p2_cfg.confirm_flow_flip:.2f}` 挂 Maker 单（`{p2_cfg.entry_timeout_sec:.0f}s` 超时 / 订单流反扑即撤）
                - **快进快出**：单笔 `{p2_cfg.order_notional:.0f} U`，止盈 `+{p2_cfg.tp_pct*100:.2f}%`（Maker），止损 `-{p2_cfg.sl_pct*100:.2f}%`（Taker），最长持仓 `{p2_cfg.max_hold_sec/60:.0f} 分钟`强制平仓
                """
            )


def _render_donchian_short_body(mirror_db: Path, local_db: Path) -> None:
    db_path = mirror_db if mirror_db.is_file() else local_db
    source_tag = "🇸🇬 新加坡镜像" if db_path == mirror_db else "💻 本地模拟库"
    if not db_path.is_file():
        st.info(
            "尚未检测到「1h 山寨破位纯空」模拟库。可在本地运行 "
            "`uv run python -m donchian_short_live once --force`，或部署至新加坡后点击右上角「🔄 同步新加坡数据」。"
        )
        return

    d_cfg = load_donchian_config()
    real = donchian_realized_summary(db_path)
    with closing(open_donchian_db(db_path)) as conn:
        open_rows = [dict(r) for r in conn.execute("SELECT * FROM open_positions ORDER BY opened_at, symbol").fetchall()]
        closed_rows = [dict(r) for r in conn.execute("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 100").fetchall()]
        scan_rows = [dict(r) for r in conn.execute("SELECT * FROM scan_logs ORDER BY id DESC LIMIT 120").fetchall()]

    tot_unreal = sum(float(p["unrealized_pnl_usd"]) for p in open_rows)
    tot_open_fr = sum(float(p["funding_pnl_usd"]) for p in open_rows)
    tot_notional = sum(float(p["notional_usd"]) for p in open_rows)
    tot_margin = sum(float(p["margin_usd"]) for p in open_rows)
    est_open_fee = tot_notional * d_cfg.taker_fee_rate
    net_total = real["net"] + tot_unreal + tot_open_fr - est_open_fee
    equity = d_cfg.initial_capital_usd + net_total
    ret_pct = net_total / d_cfg.initial_capital_usd * 100.0 if d_cfg.initial_capital_usd > 0 else 0.0
    wr = (real["wins"] / real["count"] * 100.0) if real["count"] > 0 else 0.0
    last_scan = scan_rows[0] if scan_rows else None

    if last_scan:
        gate_badge = "🟢 放行" if last_scan["vol_gate_allow"] else "🛑 拦截"
        dv_txt = f"DVOL {last_scan['dvol']:.1f}" if last_scan["dvol"] is not None else "DVOL —"
        rv_txt = f"RV7 {last_scan['rv7']:.1f}" if last_scan["rv7"] is not None else "RV7 —"
        st.caption(
            f"数据源：{source_tag}（`{db_path.name}`）｜最近扫描：`{_fmt_iso_bj(last_scan['run_at'])}`（`{last_scan['hour_key']}`）"
            f"｜宏观门控：{gate_badge}（{dv_txt} / {rv_txt}，{last_scan['vol_gate_reason']}）"
        )

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("模拟账户净值", f"{equity:.2f} U", f"{net_total:+.2f} U ({ret_pct:+.2f}%)")
    c2.metric("当前空单槽位", f"{len(open_rows)} / {d_cfg.max_slots}", f"名义 {tot_notional:.0f} U · 保证金 {tot_margin:.0f} U")
    c3.metric("已实现净利", f"{real['net']:+.2f} U", f"平仓 {int(real['count'])} 笔 · PF {real['pf']:.2f}")
    c4.metric("当前持仓浮盈", f"{tot_unreal:+.2f} U", f"胜率 {wr:.1f}% · 资费 {tot_open_fr:+.2f} U")
    c5.metric("累计手续费", f"-{real['fee']:.2f} U", f"毛利 {real['gross']:+.2f} U")

    t1, t2, t3 = st.tabs(["📉 当前空单持仓", "📈 净值曲线与平仓流水", "📋 1h 扫描日志与策略规则"])
    with t1:
        if not open_rows:
            st.caption("当前空仓观察中（等待 ETH DVOL 双排雷放行且 Top 30 山寨出现 20h 放量砸盘破位）。")
        else:
            p_rows = []
            for p in open_rows:
                notl = float(p["notional_usd"])
                unreal = float(p["unrealized_pnl_usd"])
                pct = unreal / notl * 100.0 if notl > 0 else 0.0
                trailed = float(p["stop_price"]) < float(p["entry_price"])
                p_rows.append(
                    {
                        "币种": p["symbol"],
                        "30d排名": int(p["entry_vol_rank"]),
                        "名义(U)": round(notl, 0),
                        "入场放量": f"{float(p['entry_vol_ratio']):.2f}x",
                        "主动买占比": f"{float(p['entry_tbr'])*100:.1f}%",
                        "开仓价": f"{float(p['entry_price']):.6g}",
                        "最新价": f"{float(p['last_mark_price']):.6g}",
                        "期间最低价": f"{float(p['lowest_price']):.6g}",
                        "当前止损": f"{float(p['stop_price']):.6g} ({'移动' if trailed else '初始'})",
                        "浮盈(U)": round(unreal, 2),
                        "浮盈(%)": f"{pct:+.2f}%",
                        "资费(U)": round(float(p["funding_pnl_usd"]), 3),
                        "开仓时间": _fmt_iso_bj(p["opened_at"]),
                    }
                )
            st.dataframe(p_rows, use_container_width=True, hide_index=True)

    with t2:
        if scan_rows:
            ordered = list(reversed(scan_rows))
            xs = [datetime.fromisoformat(r["run_at"]).astimezone(DISPLAY_ZONE).replace(tzinfo=None) for r in ordered]
            ys = [
                d_cfg.initial_capital_usd
                + float(r["realized_pnl_usd"])
                + float(r["unrealized_pnl_usd"])
                - int(r["open_count"]) * d_cfg.slot_notional_usd * d_cfg.taker_fee_rate
                for r in ordered
            ]
            fig = go.Figure()
            fig.add_trace(
                go.Scatter(
                    x=xs,
                    y=ys,
                    mode="lines+markers",
                    name="模拟净值 (USDT)",
                    line=dict(color="#FF6B6B", width=2.4),
                    marker=dict(size=5),
                    hovertemplate="%{x|%m-%d %H:%M}<br>净值: %{y:.2f} U<extra></extra>",
                )
            )
            fig.add_hline(y=d_cfg.initial_capital_usd, line_dash="dot", line_color="#708596")
            fig.update_layout(height=280, margin=dict(l=16, r=16, t=20, b=20), yaxis_title="账户净值 (USDT)", hovermode="x unified")
            st.plotly_chart(fig, use_container_width=True)

        st.subheader("已平仓模拟记录")
        if not closed_rows:
            st.caption("暂无已平仓记录。")
        else:
            c_rows = [
                {
                    "平仓时间": _fmt_iso_bj(t["closed_at"]),
                    "币种": t["symbol"],
                    "开仓价": f"{float(t['entry_price']):.6g}",
                    "平仓价": f"{float(t['exit_price']):.6g}",
                    "持仓(h)": round(float(t["hold_hours"]), 1),
                    "毛利(U)": round(float(t["gross_pnl_usd"]), 2),
                    "资费(U)": round(float(t["funding_pnl_usd"]), 3),
                    "手续费(U)": round(-float(t["fee_usd"]), 3),
                    "净盈亏(U)": round(float(t["net_pnl_usd"]), 2),
                    "净%": f"{float(t['net_pnl_pct'])*100:+.2f}%",
                    "平仓原因": t["reason"],
                }
                for t in closed_rows
            ]
            st.dataframe(c_rows, use_container_width=True, hide_index=True)

    with t3:
        col_l, col_r = st.columns([3, 2])
        with col_l:
            st.subheader("最近 1h 扫描日志")
            for g in scan_rows[:24]:
                g_tag = "🟢放行" if g["vol_gate_allow"] else "🛑拦截"
                dv_s = f"DVOL={g['dvol']:.1f}" if g["dvol"] is not None else "DVOL=—"
                rv_s = f"RV7={g['rv7']:.1f}" if g["rv7"] is not None else "RV7=—"
                st.markdown(
                    f"- **`{_fmt_iso_bj(g['run_at'])}`** (`{g['hour_key']}`) | {g_tag}({dv_s},{rv_s}) | "
                    f"信号 `{g['signals_found']}` / 开 `{g['opened_count']}` / 平 `{g['closed_count']}` / 持 `{g['open_count']}` | "
                    f"净值 **`{float(g['equity_usd']):.2f} U`**"
                )
                if g["opened_detail"]:
                    st.caption(f"  + 新开空: {g['opened_detail']}")
                if g["closed_detail"]:
                    st.caption(f"  - 平仓: {g['closed_detail']}")
                elif g["signal_detail"]:
                    st.caption(f"  · 候补信号: {g['signal_detail']}")
        with col_r:
            st.subheader("⚙️ 1h 破位纯空规则")
            st.markdown(
                f"""
                - **币池隔离**：30d 成交额 Top `{d_cfg.top_n}`（上市 ≥ `{d_cfg.min_listing_days}` 天），硬剔除 `ETH/BTC/SOL/ZEC`
                - **宏观双排雷**：`ETH DVOL < 60d P{d_cfg.dvol_max_pct*100:.0f}` 且 `DVOL ≥ RV7`（异常自动降级本地 `RV7 < P{d_cfg.rv7_fallback_max_pct*100:.0f}`）
                - **纯空入场**：`4h close < EMA{d_cfg.ema_4h_span}` + 1h 跌破前 `{d_cfg.donchian_len}h` 最低价 + 成交额 `≥ {d_cfg.vol_mult:.1f}x` 24h 均量 + `TBR ≤ {d_cfg.tbr_max_short*100:.0f}%`
                - **仓位与防拥挤**：本金 `{d_cfg.initial_capital_usd:.0f} U`，最多 `{d_cfg.max_slots}` 槽 × `{d_cfg.slot_notional_usd:.0f} U`（`{d_cfg.target_leverage}x`），同小时最多开 `{d_cfg.same_bar_max_entries}` 币
                - **右尾移动止损**：初始止损 `+{d_cfg.sl_atr:.1f}×ATR14`，移动追踪 `最低价 +{d_cfg.trail_atr:.1f}×ATR14`（模拟止损额外滑点 `{d_cfg.stop_slippage*100:.2f}%`），最长持仓 `{d_cfg.max_hold_hours}h`
                """
            )


def _render_pairs_sim_body(mirror_db: Path, local_db: Path) -> None:
    db_path = mirror_db if mirror_db.is_file() else local_db
    source_tag = "🇸🇬 新加坡镜像" if db_path == mirror_db else "💻 本地模拟库"
    if not db_path.is_file():
        st.info(
            "尚未检测到「12对配对·SG模拟」数据库。请点击右上角「🔄 同步新加坡数据」拉取新加坡镜像，"
            "或在本地运行 `uv run python -m pairs_micro_sim run`。"
        )
        return

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        snaps = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM equity_snapshots ORDER BY ts_ms ASC"
            ).fetchall()
        ]
        trades = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM trades ORDER BY id DESC LIMIT 200"
            ).fetchall()
        ]
        maker_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT phase, outcome, COUNT(*) AS cnt, AVG(wait_sec) AS avg_wait "
                "FROM maker_attempts GROUP BY phase, outcome ORDER BY phase, cnt DESC"
            ).fetchall()
        ]
        rt_row = conn.execute(
            "SELECT value_json, updated_at FROM runtime_state WHERE key='live_status'"
        ).fetchone()

    live = json.loads(rt_row["value_json"]) if rt_row else {}
    rt_updated = rt_row["updated_at"] if rt_row else None

    la_snaps = [s for s in snaps if s["ledger"] == "ledger_a_maker_hedge"]
    lb_snaps = [s for s in snaps if s["ledger"] == "ledger_b_kline_taker"]
    la_last = la_snaps[-1] if la_snaps else (live.get("ledger_a") or {})
    lb_last = lb_snaps[-1] if lb_snaps else (live.get("ledger_b") or {})

    p_cfg = PairsSimConfig()
    init_cap = p_cfg.initial_capital
    eq_a = float(la_last.get("equity", init_cap))
    eq_b = float(lb_last.get("equity", init_cap))
    alpha_ab = eq_a - eq_b

    m_fills = int(la_last.get("maker_fills", 0))
    m_atts = int(la_last.get("maker_attempts", 0))
    fill_rate = (m_fills / m_atts * 100.0) if m_atts > 0 else 0.0
    avg_lr = float(la_last.get("avg_leg_risk_bps", 0.0))

    st.caption(
        f"数据源：{source_tag}（`{db_path.name}`）｜标的就绪：`{live.get('ready_symbols', '—')}/{live.get('total_symbols', 19)}`（`{live.get('total_pairs', 12)} 对`）"
        f"｜累计推送：盘口 `{int(live.get('book_msgs', 0)):,}` · 5m收盘 `{int(live.get('kline_closes', 0)):,}`"
        f"｜最近快照：`{_fmt_iso_bj(rt_updated) if rt_updated else '—'}`"
    )

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric(
        "账本 A · 盘口 Maker+对冲",
        f"{eq_a:.2f} U",
        f"{eq_a - init_cap:+.2f} U ({(eq_a - init_cap)/init_cap*100:+.2f}%)",
    )
    c2.metric(
        "账本 B · 5m收盘双Taker",
        f"{eq_b:.2f} U",
        f"{eq_b - init_cap:+.2f} U ({(eq_b - init_cap)/init_cap*100:+.2f}%)",
    )
    c3.metric(
        "A vs B 超额 (Maker Alpha)",
        f"{alpha_ab:+.2f} U",
        f"A持仓 {int(la_last.get('open_pairs', 0))} · 挂单 {int(la_last.get('pending_makers', 0))} ｜ B持仓 {int(lb_last.get('open_pairs', 0))}",
    )
    c4.metric(
        "Maker 挂单成交率",
        f"{fill_rate:.1f}%" if m_atts > 0 else "—",
        f"成交 {m_fills} / 挂单 {m_atts}",
    )
    c5.metric(
        "平均腿险滑点 (400ms)",
        f"{avg_lr:+.2f} bps",
        f"A费 -{float(la_last.get('total_fees', 0.0)):.2f} U · B费 -{float(lb_last.get('total_fees', 0.0)):.2f} U",
    )

    t1, t2, t3 = st.tabs(["📈 A/B 净值曲线与指标对比", "📡 12对实时偏离榜 & Maker 统计", "🧾 已平仓配对流水"])

    with t1:
        if la_snaps or lb_snaps:
            fig = go.Figure()
            if la_snaps:
                fig.add_trace(
                    go.Scatter(
                        x=[datetime.fromtimestamp(s["ts_ms"] / 1000, tz=UTC).astimezone(DISPLAY_ZONE).replace(tzinfo=None) for s in la_snaps],
                        y=[float(s["equity"]) for s in la_snaps],
                        mode="lines",
                        name="账本 A · 盘口 Maker+400ms对冲",
                        line=dict(color="#2ECC71", width=2.4),
                    )
                )
            if lb_snaps:
                fig.add_trace(
                    go.Scatter(
                        x=[datetime.fromtimestamp(s["ts_ms"] / 1000, tz=UTC).astimezone(DISPLAY_ZONE).replace(tzinfo=None) for s in lb_snaps],
                        y=[float(s["equity"]) for s in lb_snaps],
                        mode="lines",
                        name="账本 B · 5m收盘双Taker基准",
                        line=dict(color="#F39C12", width=2.0, dash="dot"),
                    )
                )
            fig.add_hline(y=init_cap, line_dash="dash", line_color="#708596")
            fig.update_layout(
                height=310,
                margin=dict(l=16, r=16, t=24, b=24),
                yaxis_title="账户净值 (USDT)",
                hovermode="x unified",
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
            )
            st.plotly_chart(fig, use_container_width=True)

        st.subheader("A/B 双账本核心指标对照")
        comp_rows = []
        for label, key, last in [
            ("账本 A · 盘口 Maker+400ms对冲", "ledger_a_maker_hedge", la_last),
            ("账本 B · 5m收盘双Taker基准", "ledger_b_kline_taker", lb_last),
        ]:
            if not last:
                continue
            sub_t = [t for t in trades if t["ledger"] == key]
            wins = sum(1 for t in sub_t if float(t["net_pnl"]) > 0)
            wr_txt = f"{wins / len(sub_t) * 100:.1f}% ({wins}/{len(sub_t)})" if sub_t else "—"
            eq = float(last["equity"])
            comp_rows.append(
                {
                    "账本": label,
                    "当前净值(U)": round(eq, 2),
                    "净收益(U)": round(eq - init_cap, 2),
                    "收益率": f"{(eq - init_cap)/init_cap*100:+.2f}%",
                    "当前浮盈(U)": round(float(last.get("unrealized_pnl", 0.0)), 2),
                    "累计手续费(U)": round(-float(last.get("total_fees", 0.0)), 2),
                    "累计资费(U)": round(float(last.get("total_funding", 0.0)), 3),
                    "平仓笔数": int(last.get("trades_count", 0)),
                    "平仓胜率": wr_txt,
                    "最大回撤": f"{float(last.get('max_dd_pct', 0.0)):.2f}%",
                    "在仓对数": int(last.get("open_pairs", 0)),
                }
            )
        if comp_rows:
            st.dataframe(comp_rows, use_container_width=True, hide_index=True)

    with t2:
        col_l, col_r = st.columns([3, 2])
        with col_l:
            st.subheader("当前最偏离配对（Top Z-Score）")
            top_z = live.get("top_z_pairs") or []
            if not top_z:
                st.caption("暂无实时偏离榜数据（等待 5m 预热与快照写入）。")
            else:
                z_rows = [
                    {
                        "配对": x["pair"],
                        "板块": x["sector"],
                        "实时 Z": f"{float(x['z_live']):+.2f}",
                        "5m收盘 Z": f"{float(x['z_close']):+.2f}",
                        "动态 β": f"{float(x['beta']):.3f}",
                        "预期回归空间": f"{float(x['exp_move_pct']):.2f}%",
                        "优先 Maker 腿": x["maker_leg"],
                        "状态": "🔥 达门槛"
                        if (abs(float(x["z_live"])) >= p_cfg.entry_z and float(x["exp_move_pct"]) >= p_cfg.min_expected_move * 100.0)
                        else "👀 观察",
                    }
                    for x in top_z
                ]
                st.dataframe(z_rows, use_container_width=True, hide_index=True)

            st.subheader("Maker 挂单结果分布")
            if not maker_rows:
                st.caption("尚未产生 Maker 挂单记录（等待任意配对触及 Z≥3.5 且预期空间≥0.60%）。")
            else:
                m_table = [
                    {
                        "阶段": r["phase"],
                        "结果": r["outcome"],
                        "次数": int(r["cnt"]),
                        "平均等待(s)": round(float(r["avg_wait"]), 1),
                    }
                    for r in maker_rows
                ]
                st.dataframe(m_table, use_container_width=True, hide_index=True)

        with col_r:
            st.subheader("⚙️ 12 对全池配对规则")
            st.markdown(
                f"""
                - **无偏 12 对全池**：Tier 1（`XRP/XLM`、`ARB/OP`、`SUI/APT`、`DOGE/1000SHIB`、`DOGE/1000PEPE`）+ Tier 2（`ETH/LDO`、`AAVE/UNI`、`ETH/SOL`、`BTC/ETH`、`SOL/SUI`、`AVAX/NEAR`、`WIF/1000BONK`）
                - **信号与对冲**：`5m 12h`（`{p_cfg.window_bars}` 根）滚动 `vol_parity`（`β = σ_A/σ_B`），`Z ≥ {p_cfg.entry_z:.1f}` 且 `MinMove ≥ {p_cfg.min_expected_move*100:.2f}%`
                - **资金与风控**：每账本 `{p_cfg.initial_capital:.0f} U`，单笔总名义 `{p_cfg.gross_notional:.0f} U`，最多 `{p_cfg.max_concurrent_pairs}` 对并发；无 `Z_STOP`，硬止损 **`-{p_cfg.hard_stop_pct*100:.1f}%`**（冷却 `{p_cfg.cooldown_sec/60:.0f}m`），最长持仓 **`{p_cfg.max_hold_sec/3600:.0f}h`**
                - **盘口执行与性能**：高波腿 Post-Only Maker（对手价穿透成交，`{p_cfg.maker_timeout_sec:.0f}s` 超时或 Z 衰减撤单）→ 成交后 **`{p_cfg.hedge_delay_ms}ms`** 延迟对冲并记录腿险；空仓节流 `{p_cfg.flat_eval_throttle_ms}ms`（挂单/持仓 0 节流）
                """
            )

    with t3:
        filt = st.radio(
            "按账本筛选",
            ["全部", "账本 A: 盘口 Maker+对冲", "账本 B: 5m收盘双Taker"],
            horizontal=True,
            label_visibility="collapsed",
            key="pairs_ledger_filter",
        )
        filtered = trades
        if filt.startswith("账本 A"):
            filtered = [t for t in trades if t["ledger"] == "ledger_a_maker_hedge"]
        elif filt.startswith("账本 B"):
            filtered = [t for t in trades if t["ledger"] == "ledger_b_kline_taker"]

        if not filtered:
            st.caption("暂无已平仓配对记录。")
        else:
            l_map = {
                "ledger_a_maker_hedge": "A·Maker+对冲",
                "ledger_b_kline_taker": "B·5m双Taker",
            }
            t_rows = [
                {
                    "平仓时间": _fmt_iso_bj(t["exit_iso"]),
                    "账本": l_map.get(t["ledger"], t["ledger"]),
                    "配对": t["pair"],
                    "方向": "🟢多价差" if int(t["direction"]) > 0 else "🔴空价差",
                    "持仓(h)": round(float(t["hold_sec"]) / 3600.0, 2),
                    "入/出 Z": f"{float(t['entry_z']):+.2f}→{float(t['exit_z']):+.2f}",
                    "价格盈亏(U)": round(float(t["price_pnl"]), 3),
                    "资费(U)": round(float(t["funding_pnl"]), 3),
                    "手续费(U)": round(-float(t["fees"]), 3),
                    "净盈亏(U)": round(float(t["net_pnl"]), 3),
                    "腿险(bp)": round(float(t["leg_risk_bps"]), 2),
                    "进/出模式": f"{t['entry_mode']}→{t['exit_mode']}",
                    "原因": t["reason"],
                }
                for t in filtered
            ]
            st.dataframe(t_rows, use_container_width=True, hide_index=True)


def main() -> None:
    st.set_page_config(page_title="策略监控面板 · 资费反空 & 截面动量 & ZEC微观结构 & 破位纯空 & 12对配对", page_icon="📡", layout="wide")
    st.markdown(
        "<style>[data-testid='stAppViewContainer'] * { opacity: 1 !important; transition: none !important; }</style>",
        unsafe_allow_html=True,
    )
    cfg = load_config()

    col_title, col_view, col_btn = st.columns([3.0, 5.6, 1.4])
    with col_view:
        st.write("")
        view_choice = st.radio(
            "数据源",
            ["🇸🇬 资费反空·实盘", "📊 截面动量·SG模拟", "⚡ ZEC微观结构·SG模拟", "📉 破位纯空·模拟", "🔗 12对配对·SG模拟"],
            horizontal=True,
            label_visibility="collapsed",
        )
    is_cs_mom = view_choice.startswith("📊")
    is_zec_sim = view_choice.startswith("⚡")
    is_donchian = view_choice.startswith("📉")
    is_pairs_sim = view_choice.startswith("🔗")

    with col_title:
        if is_cs_mom:
            st.title("📊 截面动量 · 新加坡模拟")
        elif is_zec_sim:
            st.title("⚡ ZEC 微观结构 · 新加坡模拟")
        elif is_donchian:
            st.title("📉 1h 山寨破位纯空 · 模拟观察")
        elif is_pairs_sim:
            st.title("🔗 12 对配对 · 新加坡模拟")
        else:
            st.title("📡 「资费反空」新加坡实盘监控面板")

    with col_btn:
        st.write("")
        if st.button("🔄 同步新加坡数据", use_container_width=True, type="primary"):
            with st.spinner("正在一次同步新加坡快照（资费反空 + 截面动量 + ZEC微观结构 + 破位纯空 + 12对配对）..."):
                try:
                    sync_all_vps_snapshots(
                        VPS_MIRROR_DB,
                        VPS_CS_MOM_MIRROR_DB,
                        ZEC_SIM_MIRROR_DB,
                        DONCHIAN_MIRROR_DB,
                        PAIRS_SIM_MIRROR_DB,
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"同步失败: {exc}")

    if is_cs_mom:
        _render_cs_mom_body(VPS_CS_MOM_MIRROR_DB)
    elif is_zec_sim:
        _render_zec_sim_body(ZEC_SIM_MIRROR_DB)
    elif is_donchian:
        _render_donchian_short_body(DONCHIAN_MIRROR_DB, DONCHIAN_LOCAL_DB)
    elif is_pairs_sim:
        _render_pairs_sim_body(PAIRS_SIM_MIRROR_DB, PAIRS_LOCAL_DB)
    else:
        _render_live_body(cfg, VPS_MIRROR_DB)


if __name__ == "__main__":
    main()
