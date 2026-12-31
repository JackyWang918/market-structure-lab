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
import requests
import streamlit as st

# Streamlit 热重载仅重新执行本文件，不会自动刷新已导入的配置子模块；
# 每次重载显式刷新各策略 config，确保改完槽位/本金等默认参数后点击 Rerun 即可立即生效。
_cs_mom_cfg_mod = importlib.reload(importlib.import_module("cs_mom_live.config"))
_fs_cfg_mod = importlib.reload(importlib.import_module("funding_snipe_monitor.config"))
_donchian_cfg_mod = importlib.reload(importlib.import_module("donchian_short_live.config"))
_eth_pulse_cfg_mod = importlib.reload(importlib.import_module("eth_pulse_live.config"))
_h3b_mr_cfg_mod = importlib.reload(importlib.import_module("h3b_mr_live.config"))
_pairs_cfg_mod = importlib.reload(importlib.import_module("pairs_micro_sim.config"))
_multi_mm_cfg_mod = importlib.reload(importlib.import_module("multi_mm_sim.config"))
_zec_cfg_mod = importlib.reload(importlib.import_module("zec_micro_sim.config"))
_spot_vhb_cfg_mod = importlib.reload(importlib.import_module("spot_vhb_live.config"))

load_cs_mom_config = _cs_mom_cfg_mod.load_config
CS_MOM_LIVE_LOCAL_DB = _cs_mom_cfg_mod.LIVE_DB_PATH
from cs_mom_live.storage import get_realized_summary as cs_mom_realized_summary, open_db as open_cs_mom_db
from cs_mom_live.vps_sync import VPS_CS_MOM_MIRROR_DB
DISPLAY_ZONE = _fs_cfg_mod.DISPLAY_ZONE
load_config = _fs_cfg_mod.load_config
from funding_snipe_monitor.storage import (
    list_all_trades,
    list_equity_curve,
    list_recent_logs,
    list_watchlist,
    read_monitor_summary,
)
DONCHIAN_LOCAL_DB = _donchian_cfg_mod.DB_PATH
load_donchian_config = _donchian_cfg_mod.load_config
from donchian_short_live.storage import get_realized_summary as donchian_realized_summary, open_db as open_donchian_db
ETH_PULSE_LOCAL_DB = _eth_pulse_cfg_mod.DB_PATH
load_eth_pulse_config = _eth_pulse_cfg_mod.load_config
H3B_MR_LOCAL_DB = _h3b_mr_cfg_mod.DB_PATH
load_h3b_mr_config = _h3b_mr_cfg_mod.load_config
PAIRS_LOCAL_DB = _pairs_cfg_mod.DB_PATH
PAIRS_UNIVERSE = _pairs_cfg_mod.PAIRS
PAIRS_SYMBOLS = _pairs_cfg_mod.SYMBOLS
PairsSimConfig = _pairs_cfg_mod.PairsSimConfig
MULTI_MM_LOCAL_DB = _multi_mm_cfg_mod.DB_PATH
MULTI_MM_INIT_CAP = float(_multi_mm_cfg_mod.INITIAL_CAPITAL_PER_COIN)
ZEC_LIVE_LOCAL_DB = _zec_cfg_mod.LIVE_DB_PATH
SPOT_VHB_LOCAL_DB = _spot_vhb_cfg_mod.LIVE_DB_PATH
load_spot_vhb_config = _spot_vhb_cfg_mod.load_config
_vps_sync_mod = importlib.reload(importlib.import_module("funding_snipe_monitor.vps_sync"))
VPS_MIRROR_DB = _vps_sync_mod.VPS_MIRROR_DB
MULTI_MM_SIM_MIRROR_DB = _vps_sync_mod.MULTI_MM_SIM_MIRROR_DB
ZEC_SIM_MIRROR_DB = _vps_sync_mod.ZEC_SIM_MIRROR_DB
ZEC_LIVE_MIRROR_DB = _vps_sync_mod.ZEC_LIVE_MIRROR_DB
DONCHIAN_MIRROR_DB = _vps_sync_mod.DONCHIAN_MIRROR_DB
PAIRS_SIM_MIRROR_DB = _vps_sync_mod.PAIRS_SIM_MIRROR_DB
ETH_PULSE_MIRROR_DB = _vps_sync_mod.ETH_PULSE_MIRROR_DB
H3B_MR_MIRROR_DB = _vps_sync_mod.H3B_MR_MIRROR_DB
CS_MOM_LIVE_MIRROR_DB = _vps_sync_mod.CS_MOM_LIVE_MIRROR_DB
SPOT_VHB_MIRROR_DB = _vps_sync_mod.SPOT_VHB_MIRROR_DB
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


def _render_cs_mom_body(db_path: Path, *, is_live_view: bool = False, local_db: Path | None = None) -> None:
    eff_db = db_path if db_path.is_file() else (local_db if (local_db and local_db.is_file()) else db_path)
    if not eff_db.is_file():
        label = "实盘" if is_live_view else "模拟盘"
        st.info(f"尚未拉取新加坡截面动量{label}镜像，请点击右上角「🔄 同步新加坡数据」拉取最新只读快照。")
        return

    cs_cfg = load_cs_mom_config("LIVE" if is_live_view else "DRY_RUN")
    real = cs_mom_realized_summary(eff_db)
    runtime_meta: dict = {}
    with closing(open_cs_mom_db(eff_db)) as db:
        legs = [dict(r) for r in db.execute("SELECT * FROM open_legs ORDER BY side, symbol").fetchall()]
        closed_trades = [dict(r) for r in db.execute("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 100").fetchall()]
        reb_logs = [dict(r) for r in db.execute("SELECT * FROM rebalance_logs ORDER BY id DESC LIMIT 60").fetchall()]
        meta_row = db.execute("SELECT value FROM state WHERE key = 'runtime_meta'").fetchone()
        if meta_row and meta_row["value"]:
            try:
                runtime_meta = json.loads(meta_row["value"])
            except Exception:
                runtime_meta = {}

    run_mode = str(runtime_meta.get("mode", "LIVE" if is_live_view else "DRY_RUN")).upper()
    is_live = run_mode == "LIVE"
    margin_raw = str(runtime_meta.get("margin_type", cs_cfg.margin_type)).upper()
    margin_cn = "全仓" if margin_raw == "CROSSED" else ("逐仓" if margin_raw == "ISOLATED" else margin_raw)
    mode_tag = f"🔴 LIVE · {margin_cn}" if is_live else "🇸🇬 DRY_RUN 只读"
    target_lev = int(runtime_meta.get("target_leverage", getattr(cs_cfg, "target_leverage", 10)))
    leg_notional = float(runtime_meta.get("leg_notional_usd", cs_cfg.leg_notional_usd))
    k_legs = int(runtime_meta.get("k_legs", cs_cfg.k_legs))
    longs = [l for l in legs if l["side"] == "LONG"]
    shorts = [l for l in legs if l["side"] == "SHORT"]
    tot_unreal = sum(float(l["unrealized_pnl_usd"]) for l in legs)
    tot_open_fr = sum(float(l["funding_pnl_usd"]) for l in legs)
    tot_notional = sum(float(l["notional_usd"]) for l in legs)
    tot_margin = sum(float(l.get("margin_usd", float(l["notional_usd"]) / max(1, int(l.get("leverage", target_lev))))) for l in legs)
    est_open_fee = tot_notional * cs_cfg.taker_fee_rate
    base_cap = max(1.0, leg_notional * 2 * k_legs)
    tot_pnl = real["net"] + tot_unreal + tot_open_fr - est_open_fee
    wr = (real["wins"] / real["count"] * 100.0) if real["count"] > 0 else 0.0

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    mtime_ms = int(eff_db.stat().st_mtime * 1000)
    with c1:
        st.metric("新加坡镜像快照", mode_tag, f"同步于 {fmt_ts(mtime_ms)}")
    with c2:
        st.metric("当前实盘持仓" if is_live else "当前模拟持仓", f"{len(longs)} 多 / {len(shorts)} 空", f"名义 {tot_notional:.0f} U · 保证金 {tot_margin:.1f} U")
    with c3:
        st.metric("合计实盘总盈亏" if is_live else "合计模拟总盈亏", f"{tot_pnl:+.2f} U", f"{tot_pnl / base_cap * 100:+.2f}% ({base_cap:.0f}U口径)")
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
                row_item = {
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
                if is_live:
                    sl_oid = str(l.get("sl_order_id") or "")
                    row_item["交易所SL单"] = f"algo:{sl_oid[-8:]}" if sl_oid else "⚠️ 待补挂"
                rows.append(row_item)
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


def _render_multi_mm_sim_body(db_path: Path, local_db: Path | None = None) -> None:
    """6 币轻量做市模拟盘（方案 B：降杠杆 + 宽价差 + 宽止损 + 24h 冷却）收益率监控。"""
    active_db = db_path if db_path.is_file() else (local_db if local_db and local_db.is_file() else None)
    if active_db is None:
        st.info("尚未拉取新加坡「6币轻量做市模拟」镜像，请点击右上角「🔄 同步新加坡数据」拉取最新快照。")
        return

    with closing(sqlite3.connect(active_db)) as conn:
        conn.row_factory = sqlite3.Row
        rt_row = conn.execute("SELECT value_json FROM runtime_state WHERE key = 'live_status'").fetchone()
        live = json.loads(rt_row["value_json"]) if rt_row else {}

        eq_rows = conn.execute(
            """
            SELECT ts_ms, symbol, mark_price, cash_balance, unrealized_pnl, equity,
                   max_dd_pct, inv_units, notional, flow_ratio_60s, atr_pct, trades_count, total_fees
            FROM equity_snapshots
            ORDER BY ts_ms ASC
            """
        ).fetchall()
        trade_rows = conn.execute(
            """
            SELECT id, ts_ms, symbol, side, action, price, qty, notional,
                   fee, realized_pnl, inv_units, flow_ratio, reason
            FROM trades
            ORDER BY id DESC
            LIMIT 400
            """
        ).fetchall()
        agg_rows = conn.execute(
            """
            SELECT symbol,
                   COUNT(*) AS cnt,
                   COALESCE(SUM(fee), 0.0) AS fees,
                   COALESCE(SUM(realized_pnl), 0.0) AS rpnl,
                   SUM(CASE WHEN action LIKE 'STOP_%' THEN 1 ELSE 0 END) AS stops
            FROM trades
            GROUP BY symbol
            """
        ).fetchall()

    if not eq_rows:
        st.info("新加坡 6 币轻量做市模拟服务已启动，暂无净值快照，请稍后再点「🔄 同步新加坡数据」。")
        return

    by_sym_eq: dict[str, list[dict]] = {}
    for r in eq_rows:
        d = dict(r)
        by_sym_eq.setdefault(str(d["symbol"]), []).append(d)

    trade_agg = {str(r["symbol"]): dict(r) for r in agg_rows}
    trades = [dict(r) for r in trade_rows]
    symbols = sorted(by_sym_eq.keys())
    n_syms = max(1, len(symbols))
    base_per_coin = MULTI_MM_INIT_CAP
    total_init = base_per_coin * n_syms

    latest_by_sym = {sym: by_sym_eq[sym][-1] for sym in symbols}
    total_eq = sum(float(v["equity"]) for v in latest_by_sym.values())
    total_pnl = total_eq - total_init
    total_ret_pct = (total_pnl / total_init * 100.0) if total_init > 0 else 0.0
    total_upnl = sum(float(v["unrealized_pnl"]) for v in latest_by_sym.values())
    total_fees = sum(float(v["total_fees"]) for v in latest_by_sym.values())
    total_rpnl = sum(float(trade_agg.get(sym, {}).get("rpnl", 0.0)) for sym in symbols)
    total_trades = sum(int(v["trades_count"]) for v in latest_by_sym.values())
    total_stops = sum(int(trade_agg.get(sym, {}).get("stops") or 0) for sym in symbols)
    total_abs_inv = sum(abs(int(v["inv_units"])) for v in latest_by_sym.values())
    total_notional = sum(abs(float(v["notional"])) for v in latest_by_sym.values())
    margin_2x = total_notional / 2.0
    margin_util_pct = (margin_2x / total_eq * 100.0) if total_eq > 0 else 0.0

    ranked_syms = sorted(
        symbols,
        key=lambda s: float(latest_by_sym[s]["equity"]) - base_per_coin,
        reverse=True,
    )
    best_sym = ranked_syms[0]
    worst_sym = ranked_syms[-1]
    best_ret = (float(latest_by_sym[best_sym]["equity"]) - base_per_coin) / base_per_coin * 100.0
    worst_ret = (float(latest_by_sym[worst_sym]["equity"]) - base_per_coin) / base_per_coin * 100.0

    mtime_ms = int(active_db.stat().st_mtime * 1000)
    st.caption(
        f"数据源：🇸🇬 新加坡镜像（`{active_db.name}`）｜同步于 `{fmt_ts(mtime_ms)}`｜"
        f"组合初始本金 `{total_init:.0f} U`（{n_syms} 币 × {base_per_coin:.0f} U，2x 上限）"
    )
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    with c1:
        st.metric("组合总净值", f"{total_eq:.2f} U", f"{total_pnl:+.2f} U ｜ {total_ret_pct:+.2f}%")
    with c2:
        st.metric(
            "当前实际占用本金",
            f"{margin_2x:.2f} U",
            f"占净值 {margin_util_pct:.1f}% · 名义 {total_notional:.1f}U · {total_abs_inv}份",
            delta_color="off",
        )
    with c3:
        st.metric("当前持仓浮盈", f"{total_upnl:+.2f} U", f"合计在仓 {total_abs_inv} 份 (100U/份)")
    with c4:
        st.metric("已实现净盈亏", f"{total_rpnl - total_fees:+.2f} U", f"毛利 {total_rpnl:+.2f} U ｜ 费 -{total_fees:.2f} U")
    with c5:
        st.metric("累计成交 / 硬止损", f"{total_trades} 笔", f"硬止损 {total_stops} 次 (12% SL)")
    with c6:
        st.metric(
            "最强 / 最弱标的",
            f"{best_sym.replace('USDT', '')} {best_ret:+.2f}%",
            f"最弱 {worst_sym.replace('USDT', '')} {worst_ret:+.2f}%",
        )

    t1, t2, t3 = st.tabs(["📈 组合收益率与分币对比", "🧾 虚拟成交明细", "⚙️ 实时挂单与风控规则"])

    with t1:
        # 构造组合总收益率曲线（按快照时间戳对齐）+ 分币收益率曲线
        ts_buckets: dict[int, dict[str, float]] = {}
        for sym, rows in by_sym_eq.items():
            for r in rows:
                # 5 分钟快照批量写入同一 ts_ms；按秒取整聚合更稳妥
                t_key = int(r["ts_ms"]) // 1000 * 1000
                ts_buckets.setdefault(t_key, {})[sym] = float(r["equity"])

        sorted_ts = sorted(ts_buckets.keys())
        last_seen = {sym: base_per_coin for sym in symbols}
        port_x: list[datetime] = []
        port_ret: list[float] = []
        for t_key in sorted_ts:
            last_seen.update(ts_buckets[t_key])
            p_eq = sum(last_seen.values())
            port_x.append(datetime.fromtimestamp(t_key / 1000, tz=UTC).astimezone(DISPLAY_ZONE).replace(tzinfo=None))
            port_ret.append((p_eq - total_init) / total_init * 100.0)

        # 高对比度 6 色环配色（红 / 亮青 / 明黄 / 亮紫 / 翠绿 / 橘橙），与白色组合线清晰区分
        palette = ["#00E5FF", "#FF4D4F", "#FACC15", "#A855F7", "#22C55E", "#FF7A00", "#3B82F6"]
        fig = go.Figure()
        fig.add_trace(
            go.Scatter(
                x=port_x,
                y=port_ret,
                mode="lines",
                name="组合等权总收益率 (%)",
                line=dict(color="#FFFFFF", width=3.0),
                hovertemplate="%{x|%m-%d %H:%M}<br>组合收益率: %{y:+.2f}%<extra></extra>",
            )
        )
        for idx, sym in enumerate(symbols):
            rows = by_sym_eq[sym]
            xs = [datetime.fromtimestamp(r["ts_ms"] / 1000, tz=UTC).astimezone(DISPLAY_ZONE).replace(tzinfo=None) for r in rows]
            ys = [(float(r["equity"]) - base_per_coin) / base_per_coin * 100.0 for r in rows]
            fig.add_trace(
                go.Scatter(
                    x=xs,
                    y=ys,
                    mode="lines",
                    name=sym.replace("USDT", ""),
                    line=dict(color=palette[idx % len(palette)], width=1.8),
                    hovertemplate=f"%{{x|%m-%d %H:%M}}<br>{sym}: %{{y:+.2f}}%<extra></extra>",
                )
            )
        fig.add_hline(y=0.0, line_dash="dot", line_color="#708596")
        fig.update_layout(
            height=340,
            margin=dict(l=16, r=16, t=24, b=24),
            yaxis_title="累计收益率 (%)",
            hovermode="x unified",
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
        )
        st.plotly_chart(fig, use_container_width=True)

        col_tbl, col_bar = st.columns([3.3, 1.7])
        comp_rows = []
        bar_names: list[str] = []
        bar_vals: list[float] = []
        for sym in ranked_syms:
            last = latest_by_sym[sym]
            eq = float(last["equity"])
            pnl_u = eq - base_per_coin
            ret_pct = pnl_u / base_per_coin * 100.0
            ag = trade_agg.get(sym, {})
            comp_rows.append(
                {
                    "币种": sym,
                    "最新价": f"{float(last['mark_price']):.4g}",
                    "当前净值(U)": round(eq, 2),
                    "净盈亏(U)": round(pnl_u, 2),
                    "收益率": f"{ret_pct:+.2f}%",
                    "已实现(U)": round(float(ag.get("rpnl") or 0.0), 2),
                    "浮盈(U)": round(float(last["unrealized_pnl"]), 2),
                    "手续费(U)": round(-float(last["total_fees"]), 2),
                    "最大回撤": f"{float(last['max_dd_pct']):.2f}%",
                    "当前仓位": f"{int(last['inv_units']):+d} 份",
                    "占用本金(U)": round(abs(float(last["notional"])) / 2.0, 1),
                    "成交": int(last["trades_count"]),
                    "硬止损": int(ag.get("stops") or 0),
                }
            )
            bar_names.append(sym.replace("USDT", ""))
            bar_vals.append(round(ret_pct, 3))

        with col_tbl:
            st.subheader("各标的独立收益率与风控明细")
            st.dataframe(comp_rows, use_container_width=True, hide_index=True)

        with col_bar:
            st.subheader("分币收益率排名 (%)")
            bar_fig = go.Figure(
                go.Bar(
                    x=bar_names,
                    y=bar_vals,
                    marker_color=["#47CEB1" if v >= 0 else "#F25F5C" for v in bar_vals],
                    text=[f"{v:+.2f}%" for v in bar_vals],
                    textposition="outside",
                )
            )
            bar_fig.add_hline(y=0.0, line_dash="dot", line_color="#708596")
            bar_fig.update_layout(
                height=280,
                margin=dict(l=12, r=12, t=20, b=20),
                yaxis_title="收益率 (%)",
            )
            st.plotly_chart(bar_fig, use_container_width=True)

    with t2:
        sym_filter = st.selectbox("按币种筛选成交", ["全部"] + symbols, key="multi_mm_trade_filter")
        filtered = [t for t in trades if sym_filter == "全部" or t["symbol"] == sym_filter]
        if filtered:
            show_trades = [
                {
                    "时间": fmt_ts(int(t["ts_ms"])),
                    "币种": t["symbol"],
                    "方向": "🟢 BUY" if t["side"] == "BUY" else "🔴 SELL",
                    "动作": t["action"],
                    "成交价": f"{float(t['price']):.6g}",
                    "名义(U)": round(float(t["notional"]), 1),
                    "手续费(U)": round(-float(t["fee"]), 4),
                    "已实现盈亏(U)": round(float(t["realized_pnl"]), 4),
                    "持仓份数": f"{int(t['inv_units']):+d}",
                    "Flow60s": f"{float(t['flow_ratio']):+.2f}",
                    "原因": t["reason"],
                }
                for t in filtered[:200]
            ]
            st.dataframe(show_trades, use_container_width=True, hide_index=True)
        else:
            st.caption("暂无虚拟成交记录（宽价差 0.50%~1.50% 下仅在有效波动穿透挂单时成交）。")

    with t3:
        col_l, col_r = st.columns([1.4, 1.0])
        with col_l:
            st.subheader("📡 各币种实时挂单与熔断状态")
            per_sym = live.get("per_symbol", {}) if isinstance(live, dict) else {}
            quote_rows = []
            for sym in symbols:
                st_info = per_sym.get(sym, {})
                cd_sec = int(st_info.get("cooldown_remaining_sec") or 0)
                guard_str = (
                    f"🔴 熔断({st_info.get('daily_halt_reason')})"
                    if st_info.get("daily_halted")
                    else (f"⏳ 冷却 {fmt_countdown(cd_sec)}" if cd_sec > 0 else "🟢 正常")
                )
                blk = int(st_info.get("cvd_block") or 0)
                blk_str = "停空(扫货)" if blk == 1 else ("停多(砸盘)" if blk == -1 else "双边正常")
                quote_rows.append(
                    {
                        "币种": sym,
                        "盘口中价": f"{float(st_info.get('mark_price') or latest_by_sym[sym]['mark_price']):.6g}",
                        "买单价": st_info.get("bid_quote") or "—",
                        "卖单价": st_info.get("ask_quote") or "—",
                        "Flow60s": f"{float(st_info.get('flow_ratio_60s') or 0.0):+.2f}",
                        "60m ATR": f"{float(st_info.get('atr_pct') or 0.0) * 100.0:.3f}%",
                        "避雷针": blk_str,
                        "风控状态": guard_str,
                    }
                )
            st.dataframe(quote_rows, use_container_width=True, hide_index=True)

        with col_r:
            st.subheader("⚙️ 6 币轻量做市规则（方案 B）")
            st.markdown(
                """
                - **托管服务**：🇸🇬 新加坡 `multi-mm-sim.service`（单进程双通道组合流，无 `aggTrade` 洪流）
                - **黄金标的池**：`HYPE / SOL / APT / ONDO / TAO / LTC`（五维体检高分 + 平均日收益相关性 `0.56`）
                - **仓位与价差**：每币独立 `500 U` 账户（6 币共 `3000 U`），`100 U/份`（最大 10 份 = 满仓 `1000 U`，2.0x 上限）；半价差 `2.5x 60m ATR`（限幅 `0.50%~1.50%`，`60s` 重挂）
                - **保护与风控**：前 5 份轻仓成本保护（`±0.12%`）；60s CVD 净流入比（`|Flow| > 0.35`）+ 60m 趋势过滤（`±1.5%`）；**`12%` 宽止损 + `24h` 挨打冷却** + 单日熔断（2 次止损或亏 `160 U`）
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
    source_tag = "🇸🇬 新加坡镜像" if db_path == mirror_db else "💻 本地库"
    if not db_path.is_file():
        st.info(
            "尚未检测到「1h 山寨破位纯空」数据库。请点击右上角「🔄 同步新加坡数据」拉取新加坡镜像。"
        )
        return

    d_cfg = load_donchian_config()
    real = donchian_realized_summary(db_path)
    runtime_meta: dict = {}
    live_equity_usd = 0.0
    with closing(open_donchian_db(db_path)) as conn:
        open_rows = [dict(r) for r in conn.execute("SELECT * FROM open_positions ORDER BY opened_at, symbol").fetchall()]
        closed_rows = [dict(r) for r in conn.execute("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 100").fetchall()]
        scan_rows = [dict(r) for r in conn.execute("SELECT * FROM scan_logs ORDER BY id DESC LIMIT 120").fetchall()]
        meta_row = conn.execute("SELECT value FROM state WHERE key = 'runtime_meta'").fetchone()
        if meta_row and meta_row["value"]:
            try:
                runtime_meta = json.loads(meta_row["value"])
            except Exception:
                runtime_meta = {}
        eq_row = conn.execute("SELECT value FROM state WHERE key = 'live_equity_usd'").fetchone()
        if eq_row and eq_row["value"]:
            try:
                live_equity_usd = float(eq_row["value"])
            except (TypeError, ValueError):
                live_equity_usd = 0.0

    run_mode = str(runtime_meta.get("mode", "LIVE")).upper()
    is_live = run_mode == "LIVE"
    mode_label = "实盘" if is_live else "模拟"
    init_cap = float(runtime_meta.get("initial_capital_usd", 375.23 if is_live else d_cfg.initial_capital_usd))
    max_slots = int(runtime_meta.get("max_slots", 10 if is_live else d_cfg.max_slots))
    slot_notional = float(runtime_meta.get("slot_notional_usd", 100.0 if is_live else d_cfg.slot_notional_usd))
    target_lev = int(runtime_meta.get("target_leverage", 10 if is_live else d_cfg.target_leverage))
    margin_type = str(runtime_meta.get("margin_type", "CROSSED" if is_live else d_cfg.margin_type))
    same_bar_max = int(runtime_meta.get("same_bar_max_entries", max_slots))
    top_n = int(runtime_meta.get("top_n", d_cfg.top_n))
    donchian_len = int(runtime_meta.get("donchian_len", d_cfg.donchian_len))
    sl_atr = float(runtime_meta.get("sl_atr", d_cfg.sl_atr))
    trail_atr = float(runtime_meta.get("trail_atr", d_cfg.trail_atr))

    tot_unreal = sum(float(p["unrealized_pnl_usd"]) for p in open_rows)
    tot_open_fr = sum(float(p["funding_pnl_usd"]) for p in open_rows)
    tot_notional = sum(float(p["notional_usd"]) for p in open_rows)
    tot_margin = sum(float(p["margin_usd"]) for p in open_rows)
    est_open_fee = tot_notional * d_cfg.taker_fee_rate
    last_scan = scan_rows[0] if scan_rows else None
    if is_live and live_equity_usd > 0:
        equity = live_equity_usd
        net_total = equity - init_cap
    elif is_live and last_scan and float(last_scan["equity_usd"]) > 0:
        equity = float(last_scan["equity_usd"])
        net_total = equity - init_cap
    else:
        net_total = real["net"] + tot_unreal + tot_open_fr - est_open_fee
        equity = init_cap + net_total
    ret_pct = net_total / init_cap * 100.0 if init_cap > 0 else 0.0
    wr = (real["wins"] / real["count"] * 100.0) if real["count"] > 0 else 0.0

    if last_scan:
        gate_badge = "🟢 放行" if last_scan["vol_gate_allow"] else "🛑 拦截"
        dv_txt = f"DVOL {last_scan['dvol']:.1f}" if last_scan["dvol"] is not None else "DVOL —"
        rv_txt = f"RV7 {last_scan['rv7']:.1f}" if last_scan["rv7"] is not None else "RV7 —"
        st.caption(
            f"数据源：{source_tag}（`{db_path.name}` · `{run_mode}`）｜最近扫描：`{_fmt_iso_bj(last_scan['run_at'])}`（`{last_scan['hour_key']}`）"
            f"｜宏观门控：{gate_badge}（{dv_txt} / {rv_txt}，{last_scan['vol_gate_reason']}）"
        )

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric(f"{mode_label}账户净值", f"{equity:.2f} U", f"{net_total:+.2f} U ({ret_pct:+.2f}%)")
    c2.metric("当前空单槽位", f"{len(open_rows)} / {max_slots}", f"名义 {tot_notional:.0f} U · 保证金 {tot_margin:.0f} U")
    c3.metric("已实现净利", f"{real['net']:+.2f} U", f"平仓 {int(real['count'])} 笔 · PF {real['pf']:.2f}")
    c4.metric("当前持仓浮盈", f"{tot_unreal:+.2f} U", f"胜率 {wr:.1f}% · 资费 {tot_open_fr:+.2f} U")
    c5.metric("累计手续费", f"-{real['fee']:.2f} U", f"毛利 {real['gross']:+.2f} U")

    t1, t2, t3 = st.tabs(["📉 当前空单持仓", "📈 净值曲线与平仓流水", "📋 1h 扫描日志与策略规则"])
    with t1:
        if not open_rows:
            st.caption(f"当前空仓观察中（等待 ETH DVOL 双排雷放行且 Top {top_n} 出现 {donchian_len}h 放量砸盘破位）。")
        else:
            p_rows = []
            for p in open_rows:
                notl = float(p["notional_usd"])
                unreal = float(p["unrealized_pnl_usd"])
                pct = unreal / notl * 100.0 if notl > 0 else 0.0
                trailed = float(p["stop_price"]) < float(p["entry_price"])
                sl_oid = str(p.get("sl_order_id") or "")
                row_item = {
                    "币种": p["symbol"],
                    "30d排名": int(p["entry_vol_rank"]),
                    "名义(U)": round(notl, 1),
                    "杠杆": f"{int(p['leverage'])}x",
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
                if is_live:
                    row_item["服务端止损"] = "✅ 已挂条件单" if sl_oid else "⚠️ 待补挂"
                p_rows.append(row_item)
            st.dataframe(p_rows, use_container_width=True, hide_index=True)

    with t2:
        if scan_rows:
            ordered = list(reversed(scan_rows))
            xs = [datetime.fromisoformat(r["run_at"]).astimezone(DISPLAY_ZONE).replace(tzinfo=None) for r in ordered]
            ys = [float(r["equity_usd"]) for r in ordered]
            fig = go.Figure()
            fig.add_trace(
                go.Scatter(
                    x=xs,
                    y=ys,
                    mode="lines+markers",
                    name=f"{mode_label}净值 (USDT)",
                    line=dict(color="#FF6B6B", width=2.4),
                    marker=dict(size=5),
                    hovertemplate="%{x|%m-%d %H:%M}<br>净值: %{y:.2f} U<extra></extra>",
                )
            )
            fig.add_hline(y=init_cap, line_dash="dot", line_color="#708596")
            fig.update_layout(height=280, margin=dict(l=16, r=16, t=20, b=20), yaxis_title="账户净值 (USDT)", hovermode="x unified")
            st.plotly_chart(fig, use_container_width=True)

        st.subheader(f"已平仓{mode_label}记录")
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
            pool_desc = "完整 Top" if is_live else "剔除主线4币 Top"
            st.markdown(
                f"""
                - **运行模式**：`{run_mode}`（独立子账户，`{target_lev}x {margin_type}`）
                - **币池范围**：30d 成交额 {pool_desc} `{top_n}`（上市 ≥ `{d_cfg.min_listing_days}` 天，仅排除稳定币/商品合约）
                - **宏观双排雷**：`ETH DVOL < 60d P{d_cfg.dvol_max_pct*100:.0f}` 且 `DVOL ≥ RV7`（异常自动降级本地 `RV7 < P{d_cfg.rv7_fallback_max_pct*100:.0f}`）
                - **纯空入场**：`4h close < EMA{d_cfg.ema_4h_span}` + 1h 跌破前 `{donchian_len}h` 最低价 + 成交额 `≥ {d_cfg.vol_mult:.1f}x` 24h 均量 + `TBR ≤ {d_cfg.tbr_max_short*100:.0f}%`
                - **仓位与风控**：基准本金 `{init_cap:.2f} U`，最多 `{max_slots}` 槽 × `{slot_notional:.0f} U`（同小时最多 `{same_bar_max}` 币）
                - **右尾移动止损**：初始止损 `+{sl_atr:.1f}×ATR14`（服务端 Algo `STOP_MARKET`），移动追踪 `最低价 +{trail_atr:.1f}×ATR14`，最长持仓 `{d_cfg.max_hold_hours}h`
                """
            )


def _render_pairs_sim_body(mirror_db: Path, local_db: Path) -> None:
    db_path = mirror_db if mirror_db.is_file() else local_db
    source_tag = "🇸🇬 新加坡镜像" if db_path == mirror_db else "💻 本地模拟库"
    n_pairs = len(PAIRS_UNIVERSE)
    n_syms = len(PAIRS_SYMBOLS)
    if not db_path.is_file():
        st.info(
            f"尚未检测到「{n_pairs}对配对·SG模拟」数据库。请点击右上角「🔄 同步新加坡数据」拉取新加坡镜像，"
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
        f"数据源：{source_tag}（`{db_path.name}`）｜标的就绪：`{live.get('ready_symbols', '—')}/{live.get('total_symbols', n_syms)}`（`{live.get('total_pairs', n_pairs)} 对`）"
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

    t1, t2, t3 = st.tabs(["📈 A/B 净值曲线与指标对比", f"📡 {n_pairs}对实时偏离榜 & Maker 统计", "🧾 已平仓配对流水"])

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
            pairs_list_md = "、".join(f"`{a[:-4]}/{b[:-4]}`" for a, b, _ in PAIRS_UNIVERSE)
            st.subheader(f"⚙️ {n_pairs} 对全池配对规则")
            st.markdown(
                f"""
                - **{n_pairs} 对全池（{n_syms} 标的）**：{pairs_list_md}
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


def _calc_cum_pnl_dd(pnls: list[float]) -> float:
    """计算累计已实现净盈亏序列的最大回撤（USDT，<= 0）。"""
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for p in pnls:
        cum += p
        if cum > peak:
            peak = cum
        dd = cum - peak
        if dd < max_dd:
            max_dd = dd
    return max_dd


def _calc_pf_wr(pnls: list[float]) -> tuple[float, float, int]:
    if not pnls:
        return 0.0, 0.0, 0
    wins = [p for p in pnls if p > 0]
    losses = [-p for p in pnls if p < 0]
    pf = (sum(wins) / sum(losses)) if losses else (99.0 if wins else 0.0)
    wr = len(wins) / len(pnls)
    return wr, pf, len(wins)


def _parse_iso_dt(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except Exception:
        return None


def _make_cum_pnl_chart(
    xs: list[datetime],
    ys: list[float],
    notes: list[str],
    *,
    name: str = "累计净盈亏 (USDT)",
    color: str = "#47CEB1",
) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=xs,
            y=ys,
            mode="lines+markers",
            name=name,
            line=dict(color=color, width=2.5),
            marker=dict(size=6),
            text=notes,
            hovertemplate="%{x|%m-%d %H:%M}<br>累计净盈亏: %{y:+.2f} U<br>%{text}<extra></extra>",
        )
    )
    fig.add_hline(y=0.0, line_dash="dot", line_color="#708596")
    fig.update_layout(
        height=300,
        margin=dict(l=16, r=16, t=24, b=24),
        xaxis_title="",
        yaxis_title="累计净盈亏 (USDT)",
        hovermode="x unified",
    )
    return fig


def load_eth_pulse_live_summary(db_path: Path) -> dict | None:
    """只读解析 ETH 1m 脉冲（COMBO_B2）实盘 SQLite，输出独立收益、回合台账与持仓摘要。"""
    if not db_path.is_file():
        return None

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        state_rows = {
            r["key"]: json.loads(r["value_json"])
            for r in conn.execute("SELECT key, value_json FROM bot_state").fetchall()
        }
        orders_asc = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM orders WHERE UPPER(mode) = 'LIVE' ORDER BY id ASC"
            ).fetchall()
        ]
        hourly_runs = [
            dict(r)
            for r in conn.execute(
                "SELECT cutoff_utc, mode, evaluated_at, close_price, daily_direction, "
                "raw_signal_reason, max_1m_body_pct, max_1m_range_pct, has_pulse, "
                "action, filter_note, exit_note, error "
                "FROM hourly_runs WHERE UPPER(mode) = 'LIVE' ORDER BY cutoff_utc DESC LIMIT 120"
            ).fetchall()
        ]

    # 按时间顺序将实盘开仓单与平仓/分批止盈单配对为回合台账
    round_trips: list[dict] = []
    pending_open: dict | None = None
    cum_pnl = 0.0
    for o in orders_asc:
        action = str(o.get("action") or "")
        qty = float(o.get("quantity") or 0.0)
        price = float(o.get("price") or 0.0)
        fee = float(o.get("fee") or 0.0)
        rpnl = o.get("realized_pnl")

        if rpnl is None:
            pending_open = {
                "order_id": o.get("exchange_order_id") or o.get("client_order_id") or "",
                "action": action,
                "direction": "LONG" if ("多" in action or str(o.get("side") or "").upper() == "BUY") else "SHORT",
                "opened_at": o.get("created_at") or o.get("cutoff_utc") or "",
                "entry_price": price,
                "qty": qty,
                "remaining_qty": qty,
                "fee": fee,
                "reason": o.get("reason") or "",
            }
            continue

        net_pnl = float(rpnl)
        cum_pnl += net_pnl
        direction = (
            pending_open["direction"]
            if pending_open
            else ("LONG" if "多" in action else "SHORT")
        )
        entry_px = pending_open["entry_price"] if pending_open else price
        opened_at = pending_open["opened_at"] if pending_open else (o.get("cutoff_utc") or "")
        closed_at = o.get("created_at") or o.get("cutoff_utc") or ""
        dt_open = _parse_iso_dt(opened_at)
        dt_close = _parse_iso_dt(closed_at)
        hold_hours = (
            max(0.0, (dt_close - dt_open).total_seconds() / 3600.0)
            if (dt_open and dt_close)
            else 0.0
        )
        open_fee_share = 0.0
        if pending_open and pending_open["qty"] > 0:
            open_fee_share = pending_open["fee"] * min(1.0, qty / pending_open["qty"])
        notional = entry_px * qty
        round_trips.append(
            {
                "id": o["id"],
                "symbol": "ETHUSDT",
                "direction": direction,
                "action": action,
                "qty": qty,
                "entry_price": entry_px,
                "exit_price": price,
                "notional_usd": notional,
                "opened_at": opened_at,
                "closed_at": closed_at,
                "hold_hours": hold_hours,
                "open_reason": pending_open["reason"] if pending_open else "—",
                "close_reason": o.get("reason") or "",
                "fee_usd": open_fee_share + fee,
                "net_pnl_usd": net_pnl,
                "ret_pct": (net_pnl / notional) if notional > 0 else 0.0,
                "cum_pnl_usd": cum_pnl,
                "open_order_id": pending_open["order_id"] if pending_open else "—",
                "close_order_id": o.get("exchange_order_id") or o.get("client_order_id") or "—",
            }
        )
        if pending_open is not None:
            pending_open["remaining_qty"] = max(0.0, pending_open["remaining_qty"] - qty)
            if pending_open["remaining_qty"] <= 1e-9 or action.startswith("平"):
                pending_open = None

    last_run = hourly_runs[0] if hourly_runs else None
    last_price = float(last_run["close_price"]) if last_run else 0.0
    active_pos = state_rows.get("active_position_LIVE")
    est_unreal = 0.0
    if isinstance(active_pos, dict) and last_price > 0:
        ep = float(active_pos.get("entry_price") or 0.0)
        q = float(active_pos.get("quantity") or 0.0)
        side_str = str(active_pos.get("direction") or active_pos.get("side") or "").upper()
        if ep > 0 and q > 0:
            est_unreal = (last_price - ep) * q if side_str in ("LONG", "BUY", "做多") else (ep - last_price) * q

    pnls = [rt["net_pnl_usd"] for rt in round_trips]
    wr, pf, wins = _calc_pf_wr(pnls)
    total_fee = sum(float(o.get("fee") or 0.0) for o in orders_asc)
    return {
        "db_path": db_path,
        "mtime_ms": int(db_path.stat().st_mtime * 1000),
        "active_pos": active_pos if isinstance(active_pos, dict) else None,
        "open_count": 1 if isinstance(active_pos, dict) else 0,
        "est_unreal_pnl_usd": est_unreal,
        "orders": list(reversed(orders_asc)),
        "round_trips": round_trips,
        "hourly_runs": hourly_runs,
        "closed_count": len(pnls),
        "wins": wins,
        "win_rate": wr,
        "pf": pf,
        "realized_pnl_usd": sum(pnls),
        "total_fee_usd": total_fee,
        "max_dd_usd": _calc_cum_pnl_dd(pnls),
        "last_heartbeat": state_rows.get("last_heartbeat") or {},
        "worker_info": state_rows.get("worker_info") or {},
        "last_run": last_run,
        "last_price": last_price,
    }


def load_h3b_mr_live_summary(db_path: Path) -> dict | None:
    """只读解析 H3b 4h 顺势均值回归实盘 SQLite，输出独立收益、持仓与评估摘要。"""
    if not db_path.is_file():
        return None

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        open_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM open_positions WHERE UPPER(mode) = 'LIVE' ORDER BY opened_at_ms ASC"
            ).fetchall()
        ]
        closed_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM closed_trades WHERE UPPER(mode) = 'LIVE' ORDER BY closed_at_ms ASC"
            ).fetchall()
        ]
        eval_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM eval_logs ORDER BY id DESC LIMIT 180"
            ).fetchall()
        ]
        latest_px_rows = conn.execute(
            """
            SELECT e.symbol, e.close_price, e.bar_close_ms, e.z_score
            FROM eval_logs e
            INNER JOIN (
                SELECT symbol, MAX(bar_close_ms) AS max_ms FROM eval_logs GROUP BY symbol
            ) m ON e.symbol = m.symbol AND e.bar_close_ms = m.max_ms
            """
        ).fetchall()
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        pool_row = (
            conn.execute(
                "SELECT value_json, updated_at FROM kv_state WHERE key = 'active_pool'"
            ).fetchone()
            if "kv_state" in tables
            else None
        )

    latest_px_map = {
        r["symbol"]: {
            "close_price": float(r["close_price"]),
            "bar_close_ms": int(r["bar_close_ms"]),
            "z_score": float(r["z_score"]),
        }
        for r in latest_px_rows
    }
    now_ms = int(datetime.now(UTC).timestamp() * 1000)

    enriched_open: list[dict] = []
    tot_unreal = 0.0
    for p in open_rows:
        qty = float(p["quantity"])
        ep = float(p["entry_price"])
        side = str(p["side"]).upper()
        ref_info = latest_px_map.get(p["symbol"])
        ref_px = ref_info["close_price"] if ref_info else ep
        unreal = (ref_px - ep) * qty if side == "LONG" else (ep - ref_px) * qty
        tot_unreal += unreal
        notl = float(p["notional_usd"])
        hold_h = max(0.0, (now_ms - int(p["opened_at_ms"])) / 3_600_000.0)
        rem_sec = max(0, (int(p["deadline_ms"]) - now_ms) // 1000)
        enriched_open.append(
            {
                **p,
                "qty_f": qty,
                "ref_price": ref_px,
                "ref_bar_ms": ref_info["bar_close_ms"] if ref_info else None,
                "ref_unreal_pnl_usd": unreal,
                "ref_ret_pct": (unreal / notl) if notl > 0 else 0.0,
                "hold_hours": hold_h,
                "rem_sec": rem_sec,
            }
        )

    cum_pnl = 0.0
    enriched_closed: list[dict] = []
    for t in closed_rows:
        pnl = float(t["pnl_usd"])
        cum_pnl += pnl
        notl = float(t["notional_usd"])
        hold_h = max(0.0, (int(t["closed_at_ms"]) - int(t["opened_at_ms"])) / 3_600_000.0)
        enriched_closed.append(
            {
                **t,
                "pnl_usd_f": pnl,
                "ret_pct": (pnl / notl) if notl > 0 else 0.0,
                "hold_hours": hold_h,
                "cum_pnl_usd": cum_pnl,
            }
        )

    pnls = [t["pnl_usd_f"] for t in enriched_closed]
    wr, pf, wins = _calc_pf_wr(pnls)
    active_pool = json.loads(pool_row["value_json"]) if pool_row else None
    return {
        "db_path": db_path,
        "mtime_ms": int(db_path.stat().st_mtime * 1000),
        "open_positions": enriched_open,
        "open_count": len(enriched_open),
        "est_unreal_pnl_usd": tot_unreal,
        "closed_trades": enriched_closed,
        "closed_count": len(pnls),
        "wins": wins,
        "win_rate": wr,
        "pf": pf,
        "realized_pnl_usd": sum(pnls),
        "max_dd_usd": _calc_cum_pnl_dd(pnls),
        "eval_logs": eval_rows,
        "active_pool": active_pool,
        "last_eval": eval_rows[0] if eval_rows else None,
    }


def load_funding_snipe_live_summary(db_path: Path, cfg) -> dict | None:
    """只读汇总极端资费反空实盘主线（不含 POS_DRY_RUN 副策略）独立收益与持仓。"""
    if not db_path.is_file():
        return None
    summary = read_monitor_summary(db_path)
    trades = list_all_trades(db_path, limit=200)
    curve = list_equity_curve(db_path)
    main_trades = [t for t in trades if t.get("mode") != "POS_DRY_RUN"]
    closed = [t for t in main_trades if t["status"] == "CLOSED" and t["net_pnl_usdt"] is not None]
    open_trades = [t for t in main_trades if t["status"] == "OPEN"]
    pnls = [float(t["net_pnl_usdt"]) for t in reversed(closed)]
    wr, pf, wins = _calc_pf_wr(pnls)
    total_fee = sum(float(t.get("fee_usdt") or 0.0) for t in closed)
    ref_init_eq = float(curve[0]["equity_usdt"]) if curve else cfg.initial_equity_usdt
    wallet_equity = float(summary.get("equity_usdt", ref_init_eq))
    return {
        "db_path": db_path,
        "mtime_ms": int(db_path.stat().st_mtime * 1000),
        "wallet_equity_usd": wallet_equity,
        "open_trades": open_trades,
        "open_count": len(open_trades),
        "closed_trades": closed,
        "closed_count": len(closed),
        "wins": wins,
        "win_rate": wr,
        "pf": pf,
        "realized_pnl_usd": sum(pnls),
        "total_fee_usd": total_fee,
        "max_dd_usd": _calc_cum_pnl_dd(pnls),
        "summary": summary,
    }


def load_zec_micro_live_summary(db_path: Path) -> dict | None:
    """只读汇总 ZEC 微观结构 Play1 实盘（ISOLATED 10x）独立收益、持仓与微观结构诊断。"""
    if not db_path.is_file():
        return None
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "runtime_state" not in tables:
            return None
        rt_rows = conn.execute("SELECT key, value_json, updated_at FROM runtime_state").fetchall()
        runtime = {
            r["key"]: {"value": json.loads(r["value_json"]), "updated_at": r["updated_at"]}
            for r in rt_rows
        }
        trades = (
            [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 200").fetchall()]
            if "trades" in tables
            else []
        )
        snaps = (
            [dict(r) for r in conn.execute("SELECT * FROM equity_snapshots ORDER BY ts_ms ASC").fetchall()]
            if "equity_snapshots" in tables
            else []
        )

    live = runtime.get("live_status", {}).get("value") or {}
    guard = runtime.get("play1_live_guard", {}).get("value") or {}
    if not live and not guard and not trades and not snaps:
        return None

    # 仅以产生已实现盈亏或平仓/减仓/止损动作的成交计算胜率与 PF
    close_actions = {"CLOSE_LONG", "CLOSE_SHORT", "REDUCE_LONG", "REDUCE_SHORT", "STOP_LONG", "STOP_SHORT"}
    close_trades = [t for t in reversed(trades) if str(t.get("action") or "") in close_actions]
    close_net_pnls = [float(t.get("realized_pnl") or 0.0) - float(t.get("fee") or 0.0) for t in close_trades]
    wr, pf, wins = _calc_pf_wr(close_net_pnls)

    realized_gross = float(
        live.get("realized_pnl_total", guard.get("realized_pnl_total", sum(float(t.get("realized_pnl") or 0.0) for t in trades)))
    )
    total_fees = float(
        live.get("total_fees", guard.get("total_fees", sum(float(t.get("fee") or 0.0) for t in trades)))
    )
    realized_net = realized_gross - total_fees
    pos_qty = float(live.get("pos_qty", 0.0))
    inv_units = int(live.get("inv_units", 0))
    open_count = 1 if abs(pos_qty) > 1e-9 or inv_units != 0 else 0
    unreal_pnl = float(live.get("unrealized_pnl", 0.0))
    max_dd_usd = float(live.get("max_dd_pct", guard.get("max_dd_usd", 0.0)))

    return {
        "db_path": db_path,
        "mtime_ms": int(db_path.stat().st_mtime * 1000),
        "live": live,
        "guard": guard,
        "trades": trades,
        "snaps": snaps,
        "open_count": open_count,
        "pos_qty": pos_qty,
        "inv_units": inv_units,
        "avg_entry": float(live.get("avg_entry", 0.0)),
        "mark_price": float(live.get("mark_price", 0.0)),
        "notional_usd": float(live.get("notional", 0.0)),
        "est_unreal_pnl_usd": unreal_pnl,
        "closed_count": len(close_trades),
        "wins": wins,
        "win_rate": wr,
        "pf": pf,
        "realized_pnl_usd": realized_net,
        "realized_gross_usd": realized_gross,
        "total_fee_usd": total_fees,
        "max_dd_usd": -abs(max_dd_usd) if max_dd_usd > 0 else 0.0,
    }


def _render_zec_live_body(mirror_db: Path, local_db: Path) -> None:
    """🎯 ZEC 微观结构 Play1（ISOLATED 10x · 实盘）专属监控与微观结构诊断视图。"""
    db_path = mirror_db if mirror_db.is_file() else local_db
    source_tag = "🇸🇬 新加坡镜像" if db_path == mirror_db else "💻 本地实盘库"
    data = load_zec_micro_live_summary(db_path)
    if data is None:
        st.info("尚未检测到「ZEC 微观做市 · 实盘」镜像。请点击右上角「🔄 同步新加坡数据」。")
        return

    live = data["live"]
    diag = live.get("diagnostics") or data["guard"].get("diag") or {}
    mode_tag = str(live.get("mode") or "LIVE")
    margin_type = str(live.get("margin_type") or "ISOLATED")
    leverage = int(live.get("leverage") or 10)
    unit_notional = float(live.get("order_notional") or 50.0)
    max_units = int(live.get("max_units") or 10)

    guard_str = (
        f"🛑 熔断 ({live.get('daily_halt_reason')})"
        if live.get("daily_halted")
        else (
            f"⏳ 冷却 {int(live.get('cooldown_remaining_sec', 0))}s"
            if int(live.get("cooldown_remaining_sec", 0)) > 0
            else "🟢 正常运行"
        )
    )
    blk = int(live.get("cvd_block", 0))
    blk_str = "🚫 避雷针停空" if blk == 1 else ("🚫 避雷针停多" if blk == -1 else "✅ 双边正常")

    st.caption(
        f"数据源：{source_tag}（同步于 {fmt_ts(data['mtime_ms'], with_sec=False)}） · "
        f"模式：`{mode_tag}` · 账户：`{margin_type} {leverage}x` · 单份 `{unit_notional:.0f}U × {max_units}` · "
        f"CVD 状态：{blk_str} · 风控守卫：{guard_str}"
    )

    c1, c2, c3, c4 = st.columns(4)
    net_eq = float(live.get("equity", data["realized_pnl_usd"] + data["est_unreal_pnl_usd"]))
    c1.metric(
        "累计净盈亏 (已实现+浮盈)",
        f"{net_eq:+.2f} U",
        f"已实现净利 {data['realized_pnl_usd']:+.2f} U · 手续费 {data['total_fee_usd']:.2f} U",
    )
    day_pnl = float(live.get("day_pnl", 0.0))
    c2.metric(
        "今日净盈亏 (UTC)",
        f"{day_pnl:+.2f} U",
        f"今日止损 {int(live.get('stops_today', 0))} 次 · 熔断线 -30 U",
    )
    pos_qty = data["pos_qty"]
    side_lbl = "空仓" if abs(pos_qty) < 1e-9 else (f"多 {pos_qty:.4f}" if pos_qty > 0 else f"空 {abs(pos_qty):.4f}")
    c3.metric(
        "当前持仓 / 逐仓保证金",
        f"{side_lbl} ({data['inv_units']:+d}份)",
        (
            f"均价 {data['avg_entry']:.2f} · 保证金 {float(live.get('isolated_margin', 0.0)):.1f} U · 强平 {float(live.get('liq_price', 0.0)):.2f}"
            if abs(pos_qty) > 1e-9
            else f"可用余额 {float(live.get('avail_usdt', 0.0)):.2f} U"
        ),
    )
    bid_q = live.get("bid_quote")
    ask_q = live.get("ask_quote")
    sl_q = live.get("stop_trigger")
    c4.metric(
        "当前盘口 / 挂单",
        f"mid {data['mark_price']:.2f}" if data["mark_price"] > 0 else "等待盘口",
        f"买 {bid_q or '—'} / 卖 {ask_q or '—'} · SL {sl_q or '—'}",
    )

    st.subheader("🔬 微观结构实盘诊断（核心观测指标）")
    d1, d2, d3, d4 = st.columns(4)
    placed = int(diag.get("orders_placed", 0))
    kept = int(diag.get("orders_kept", 0))
    cancels = int(diag.get("orders_canceled", 0))
    rejects = int(diag.get("gtx_rejects", 0))
    fills = int(diag.get("total_fills", 0))
    m_fills = int(diag.get("maker_fills", 0))
    t_fills = int(diag.get("taker_fills", 0))
    p_fills = int(diag.get("partial_fills", 0))
    d1.metric(
        "GTX Post-Only 拒单率",
        f"{float(diag.get('gtx_reject_rate_pct', 0.0)):.1f}%",
        f"拒单 {rejects} 次 / 挂单成功 {placed} 次",
    )
    d2.metric(
        "挂单成交率 & 队列保留",
        f"{float(diag.get('fill_rate_pct', 0.0)):.1f}%",
        f"原地保留队列 {kept} 次 · 撤单 {cancels} 次",
    )
    d3.metric(
        "撤单 / 成交比",
        f"{float(diag.get('cancel_to_fill_ratio', 0.0)):.2f}",
        f"总成交 {fills} 笔 (Maker {m_fills} / Taker {t_fills})",
    )
    d4.metric(
        "成交偏离 & 部分成交",
        f"{float(diag.get('avg_slippage_bps', 0.0)):+.2f} bps",
        f"部分成交 {p_fills} 笔 · Flow60s {float(live.get('flow_ratio_60s', 0.0)):+.2f} · ATR {float(live.get('atr_pct', 0.0))*100:.2f}%",
    )

    col_chart, col_info = st.columns([3.2, 1.8])
    with col_chart:
        st.subheader("📈 实盘累计净盈亏曲线")
        snaps = data["snaps"]
        if snaps:
            xs = [datetime.fromtimestamp(int(s["ts_ms"]) / 1000, tz=UTC).astimezone(DISPLAY_ZONE) for s in snaps]
            ys = [float(s["equity"]) for s in snaps]
            fig = go.Figure(
                go.Scatter(
                    x=xs,
                    y=ys,
                    mode="lines",
                    name="累计净盈亏(U)",
                    line=dict(color="#2ECC71" if ys[-1] >= 0 else "#FF6B6B", width=2),
                )
            )
            fig.add_hline(y=0.0, line_dash="dot", line_color="#708596")
            fig.update_layout(height=270, margin=dict(l=12, r=12, t=16, b=16), yaxis_title="净盈亏 (U)")
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.caption("正在采集分钟级净值快照，约 1 分钟后显示曲线。")
    with col_info:
        st.subheader("⚙️ Play1 实盘规则与防火墙")
        st.markdown(
            f"""
            - **逐仓物理隔离**：`{margin_type} {leverage}x`，单份 `{unit_notional:.0f} U`，满仓 `{max_units}` 份最多仅锁 `{unit_notional * max_units / leverage:.0f} U` 保证金
            - **Post-Only 做市**：强制 `GTX` 挂单，30s 智能差量刷新（价量未变原地保留队列排位）
            - **CVD 避雷针**：60s 净流 `|Flow| > 0.35` 屏蔽逆势开/加仓，减仓始终放行
            - **双保险止损**：交易所端 Algo `STOP_MARKET`（`5%` 均价止损，`MARK_PRICE` 触发）+ 本地 `5.2%` 兜底
            - **冷却与熔断**：硬止损后强制冷却 `2h`；UTC 单日 `2` 次止损或净亏 `30 U` 熔断至次日 `00:00`
            """
        )

    st.subheader("🧾 实盘成交明细（最新 80 笔）")
    if data["trades"]:
        rows = [
            {
                "时间": fmt_ts(int(t["ts_ms"]), with_sec=True),
                "方向": "🟢 BUY" if t["side"] == "BUY" else "🔴 SELL",
                "动作": t["action"],
                "成交价": f"{float(t['price']):.2f}",
                "数量": f"{float(t['qty']):.4f}",
                "名义(U)": round(float(t["notional"]), 2),
                "手续费(U)": round(float(t["fee"]), 4),
                "已实现盈亏(U)": round(float(t["realized_pnl"]), 4),
                "库存(份)": int(t["inv_units"]),
                "Flow60s": f"{float(t['flow_ratio']):+.2f}",
                "备注": t["reason"],
            }
            for t in data["trades"][:80]
        ]
        st.dataframe(rows, use_container_width=True, hide_index=True)
    else:
        st.caption("已启动挂单，等待首笔实盘成交。")


def load_donchian_live_summary(db_path: Path) -> dict | None:
    """只读汇总 1h 破位纯空（子账户实盘）独立收益、持仓与账户净值。"""
    if not db_path.is_file():
        return None
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "open_positions" not in tables or "closed_trades" not in tables:
            return None
        open_rows = [dict(r) for r in conn.execute("SELECT * FROM open_positions ORDER BY opened_at, symbol").fetchall()]
        closed_rows = [dict(r) for r in conn.execute("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 200").fetchall()]
        scan_row = (
            dict(conn.execute("SELECT * FROM scan_logs ORDER BY id DESC LIMIT 1").fetchone())
            if "scan_logs" in tables and conn.execute("SELECT 1 FROM scan_logs LIMIT 1").fetchone()
            else None
        )
        runtime_meta: dict = {}
        live_equity_usd = 0.0
        if "state" in tables:
            meta_row = conn.execute("SELECT value FROM state WHERE key = 'runtime_meta'").fetchone()
            if meta_row and meta_row["value"]:
                try:
                    runtime_meta = json.loads(meta_row["value"])
                except Exception:
                    runtime_meta = {}
            eq_row = conn.execute("SELECT value FROM state WHERE key = 'live_equity_usd'").fetchone()
            if eq_row and eq_row["value"]:
                try:
                    live_equity_usd = float(eq_row["value"])
                except (TypeError, ValueError):
                    live_equity_usd = 0.0

    pnls = [float(t["net_pnl_usd"]) for t in reversed(closed_rows)]
    wr, pf, wins = _calc_pf_wr(pnls)
    tot_unreal = sum(float(p["unrealized_pnl_usd"]) for p in open_rows)
    tot_fee = sum(float(t["fee_usd"]) for t in closed_rows)
    init_cap = float(runtime_meta.get("initial_capital_usd", 375.23))
    if live_equity_usd > 0:
        sub_equity = live_equity_usd
    elif scan_row and float(scan_row.get("equity_usd") or 0.0) > 0:
        sub_equity = float(scan_row["equity_usd"])
    else:
        sub_equity = init_cap + sum(pnls) + tot_unreal

    return {
        "db_path": db_path,
        "mtime_ms": int(db_path.stat().st_mtime * 1000),
        "open_positions": open_rows,
        "open_count": len(open_rows),
        "closed_trades": closed_rows,
        "closed_count": len(closed_rows),
        "wins": wins,
        "win_rate": wr,
        "pf": pf,
        "realized_pnl_usd": sum(pnls),
        "est_unreal_pnl_usd": tot_unreal,
        "total_fee_usd": tot_fee,
        "max_dd_usd": _calc_cum_pnl_dd(pnls),
        "sub_equity_usd": sub_equity,
    }


def load_cs_mom_live_summary(db_path: Path) -> dict | None:
    """只读汇总 8h 截面动量轮动（主账户实盘）独立收益与持仓明细。"""
    if not db_path.is_file():
        return None
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "open_legs" not in tables or "closed_trades" not in tables:
            return None
        open_rows = [dict(r) for r in conn.execute("SELECT * FROM open_legs ORDER BY side, symbol").fetchall()]
        closed_rows = [dict(r) for r in conn.execute("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 200").fetchall()]

    pnls = [float(t["net_pnl_usd"]) for t in reversed(closed_rows)]
    wr, pf, wins = _calc_pf_wr(pnls)
    tot_unreal = sum(float(p["unrealized_pnl_usd"]) for p in open_rows)
    tot_fee = sum(float(t["fee_usd"]) for t in closed_rows)

    return {
        "db_path": db_path,
        "mtime_ms": int(db_path.stat().st_mtime * 1000),
        "open_legs": open_rows,
        "open_count": len(open_rows),
        "closed_trades": closed_rows,
        "closed_count": len(closed_rows),
        "wins": wins,
        "win_rate": wr,
        "pf": pf,
        "realized_pnl_usd": sum(pnls),
        "est_unreal_pnl_usd": tot_unreal,
        "total_fee_usd": tot_fee,
        "max_dd_usd": _calc_cum_pnl_dd(pnls),
    }


@st.cache_data(ttl=30, show_spinner=False)
def _fetch_spot_ticker_prices(symbols: tuple[str, ...]) -> dict[str, float]:
    """轻量拉取币安现货公开最新价（仅用于展示参考浮盈，失败时静默回退账本记录价）。"""
    if not symbols:
        return {}
    prices: dict[str, float] = {}
    try:
        resp = requests.get(
            "https://api.binance.com/api/v3/ticker/price",
            params={"symbols": json.dumps(list(symbols), separators=(",", ":"))},
            timeout=4,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list):
                for item in data:
                    sym = str(item.get("symbol") or "").upper()
                    px = item.get("price")
                    if sym and px is not None:
                        prices[sym] = float(px)
    except Exception:
        return {}
    return prices


def _parse_sqlite_utc_ts(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        dt = datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        return dt.timestamp()
    except Exception:
        dt = _parse_iso_dt(raw)
        return dt.timestamp() if dt else 0.0


def _fmt_sqlite_utc_bj(raw: str | None) -> str:
    ts = _parse_sqlite_utc_ts(raw)
    if ts <= 0:
        return str(raw or "—")
    return datetime.fromtimestamp(ts, tz=UTC).astimezone(DISPLAY_ZONE).strftime("%m-%d %H:%M")


def load_spot_vhb_live_summary(
    db_path: Path,
    *,
    live_prices: dict[str, float] | None = None,
    fetch_live: bool = False,
) -> dict | None:
    """只读汇总现货 1D 水位分档价值维持（spot_vhb_live · honey 独立现货账户）收益与持仓明细。"""
    if not db_path.is_file():
        return None
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "positions" not in tables or "events" not in tables:
            return None
        pos_rows = conn.execute("SELECT account, coin, payload FROM positions ORDER BY account, coin").fetchall()
        pend_rows = (
            conn.execute("SELECT account, coin, payload FROM pending ORDER BY account, coin").fetchall()
            if "pending" in tables
            else []
        )
        ev_rows = conn.execute(
            "SELECT id, account, coin, kind, payload, created_at FROM events ORDER BY id DESC LIMIT 120"
        ).fetchall()
        exec_count = (
            int(conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0])
            if "executions" in tables
            else 0
        )

    if not pos_rows:
        return None

    parsed_positions: list[tuple[str, str, dict]] = [
        (str(r["account"]), str(r["coin"]).upper(), json.loads(r["payload"]))
        for r in pos_rows
    ]

    price_map: dict[str, float] = dict(live_prices or {})
    if fetch_live and not price_map:
        symbols = tuple(sorted({f"{coin}USDT" for _, coin, _ in parsed_positions}))
        price_map = _fetch_spot_ticker_prices(symbols)

    positions: list[dict] = []
    for account, coin, st_data in parsed_positions:
        symbol = f"{coin}USDT"
        qty = float(st_data.get("quantity") or 0.0)
        target = float(st_data.get("target") or 0.0)
        cost_basis = float(st_data.get("costBasis") or 0.0)
        cash = float(st_data.get("cash") or 0.0)
        capital = float(st_data.get("totalContributed") or 0.0)
        withdrawals = float(st_data.get("withdrawals") or 0.0)
        realized = float(st_data.get("realizedProfit") or 0.0)
        fees = float(st_data.get("fees") or 0.0)
        profit_alloc = float(st_data.get("profitAllocated") or 0.0)
        fallback_px = float(st_data.get("lastPrice") or st_data.get("openingPrice") or 0.0)
        ref_px = float(price_map.get(symbol) or price_map.get(coin) or fallback_px)
        mv = qty * ref_px
        unreal = mv - cost_basis
        equity = mv + cash
        total_pnl = equity + withdrawals - capital
        ret_pct = (total_pnl / capital * 100.0) if capital > 0 else 0.0
        avg_cost = (cost_basis / qty) if qty > 0 else 0.0
        net_capital = max(0.0, capital - withdrawals - cash)
        breakeven_price = (net_capital / qty) if qty > 0 else 0.0
        to_breakeven_pct = (
            ((breakeven_price - ref_px) / ref_px * 100.0)
            if (breakeven_price > 0 and ref_px > 0)
            else 0.0
        )
        last_sig_ms = st_data.get("lastSignal")
        positions.append(
            {
                "account": account,
                "coin": coin,
                "symbol": symbol,
                "target": target,
                "quantity": qty,
                "avg_cost": avg_cost,
                "net_capital": net_capital,
                "breakeven_price": breakeven_price,
                "to_breakeven_pct": to_breakeven_pct,
                "ref_price": ref_px,
                "market_value": mv,
                "cost_basis": cost_basis,
                "cash": cash,
                "total_contributed": capital,
                "withdrawals": withdrawals,
                "realized_pnl_usd": realized,
                "unrealized_pnl_usd": unreal,
                "total_pnl_usd": total_pnl,
                "return_pct": ret_pct,
                "fees": fees,
                "profit_allocated": profit_alloc,
                "last_action": str(st_data.get("lastAction") or "—"),
                "last_price": fallback_px,
                "last_signal_ms": int(last_sig_ms) if last_sig_ms else None,
                "cycle": st_data.get("cycle"),
            }
        )

    pending_orders = [
        {"account": str(r["account"]), "coin": str(r["coin"]).upper(), **json.loads(r["payload"])}
        for r in pend_rows
    ]

    trade_events: list[dict] = []
    for r in ev_rows:
        kind = str(r["kind"])
        if kind not in ("fill", "retire_liquidate", "absorb_retired_loss", "rejected"):
            continue
        payload = json.loads(r["payload"])
        created_at = str(r["created_at"] or "")
        ts_sec = _parse_sqlite_utc_ts(created_at)
        coin = str(r["coin"]).upper()
        if kind in ("fill", "retire_liquidate"):
            order = payload.get("order") or {}
            prop = payload.get("proposal") or {}
            side = str(order.get("side") or prop.get("side") or ("SELL" if kind == "retire_liquidate" else "")).upper()
            exec_qty = float(order.get("executedQty") or 0.0)
            quote_qty = float(order.get("cummulativeQuoteQty") or 0.0)
            avg_px = (quote_qty / exec_qty) if exec_qty > 0 else float(prop.get("price") or 0.0)
            if kind == "retire_liquidate":
                closed_st = payload.get("closedState") or {}
                closed_rpnl = float(closed_st.get("realizedProfit") or 0.0)
                action_label = "清仓退役(卖)"
                pnl_text = f"{closed_rpnl:+.2f}"
                note = "BNB 清仓并转入 SOL 账本"
            else:
                action_label = "现货买入" if side == "BUY" else "现货卖出"
                inc = float(prop.get("increment") or 0.0)
                pnl_text = f"目标+{inc:.0f}U" if inc > 0 else ("加仓" if side == "BUY" else "减仓")
                note = f"目标 {prop.get('oldTarget', '—')} → {prop.get('newTarget', '—')}U"
            trade_events.append(
                {
                    "id": int(r["id"]),
                    "ts_sec": ts_sec,
                    "time_bj": _fmt_sqlite_utc_bj(created_at),
                    "coin": coin,
                    "symbol": f"{coin}USDT",
                    "kind": kind,
                    "action": action_label,
                    "quantity": exec_qty,
                    "price": avg_px,
                    "notional_usd": quote_qty,
                    "pnl_text": pnl_text,
                    "note": note,
                }
            )
        elif kind == "absorb_retired_loss":
            delta_rpnl = float(payload.get("transferredRealizedProfit") or 0.0)
            src_coin = str(payload.get("sourceCoin") or "BNB")
            trade_events.append(
                {
                    "id": int(r["id"]),
                    "ts_sec": ts_sec,
                    "time_bj": _fmt_sqlite_utc_bj(created_at),
                    "coin": coin,
                    "symbol": f"{coin}USDT",
                    "kind": kind,
                    "action": f"并账吸收({src_coin})",
                    "quantity": 0.0,
                    "price": 0.0,
                    "notional_usd": 0.0,
                    "pnl_text": f"{delta_rpnl:+.2f}",
                    "note": f"承接 {src_coin} 最终净损益 {delta_rpnl:+.2f}U",
                }
            )
        elif kind == "rejected":
            prop = payload.get("proposal") or {}
            resp = payload.get("response") or {}
            trade_events.append(
                {
                    "id": int(r["id"]),
                    "ts_sec": ts_sec,
                    "time_bj": _fmt_sqlite_utc_bj(created_at),
                    "coin": coin,
                    "symbol": f"{coin}USDT",
                    "kind": kind,
                    "action": f"拒单({prop.get('side', '')})",
                    "quantity": 0.0,
                    "price": float(prop.get("price") or 0.0),
                    "notional_usd": float(prop.get("amount") or 0.0),
                    "pnl_text": "未成交",
                    "note": f"code={resp.get('code')} {resp.get('msg', '')}",
                }
            )

    tot_realized = sum(p["realized_pnl_usd"] for p in positions)
    tot_unreal = sum(p["unrealized_pnl_usd"] for p in positions)
    tot_pnl = sum(p["total_pnl_usd"] for p in positions)
    tot_equity = sum(p["market_value"] + p["cash"] for p in positions)
    tot_capital = sum(p["total_contributed"] for p in positions)
    tot_cash = sum(p["cash"] for p in positions)
    tot_mv = sum(p["market_value"] for p in positions)
    tot_fee = sum(p["fees"] for p in positions)
    ret_pct = (tot_pnl / tot_capital * 100.0) if tot_capital > 0 else 0.0

    return {
        "db_path": db_path,
        "mtime_ms": int(db_path.stat().st_mtime * 1000),
        "account": positions[0]["account"],
        "positions": positions,
        "open_count": sum(1 for p in positions if p["quantity"] > 0),
        "closed_count": exec_count,
        "wins": 0,
        "win_rate": 0.0,
        "pf": 0.0,
        "realized_pnl_usd": tot_realized,
        "est_unreal_pnl_usd": tot_unreal,
        "total_pnl_usd": tot_pnl,
        "total_equity_usd": tot_equity,
        "total_capital_usd": tot_capital,
        "total_cash_usd": tot_cash,
        "total_market_value_usd": tot_mv,
        "return_pct": ret_pct,
        "total_fee_usd": tot_fee,
        "max_dd_usd": min(0.0, tot_pnl),
        "pending_orders": pending_orders,
        "trade_events": trade_events,
    }


def _render_live_overview_body(
    cfg,
    eth_db: Path,
    h3b_db: Path,
    funding_db: Path,
    cs_mom_db: Path,
    donchian_db: Path,
) -> None:
    """实盘分策略收益与开仓记录总览（仅统计 5 条合约实盘策略；现货价值维持在独立页签展示）。"""
    eth_sum = load_eth_pulse_live_summary(eth_db if eth_db.is_file() else ETH_PULSE_LOCAL_DB)
    h3b_sum = load_h3b_mr_live_summary(h3b_db if h3b_db.is_file() else H3B_MR_LOCAL_DB)
    fs_sum = load_funding_snipe_live_summary(funding_db, cfg)
    csm_sum = load_cs_mom_live_summary(cs_mom_db if cs_mom_db.is_file() else CS_MOM_LIVE_LOCAL_DB)
    dc_sum = load_donchian_live_summary(donchian_db if donchian_db.is_file() else DONCHIAN_LOCAL_DB)

    if not any((eth_sum, h3b_sum, fs_sum, csm_sum, dc_sum)):
        st.info("尚未拉取任何新加坡实盘镜像，请点击右上角「🔄 同步新加坡数据」。")
        return

    strategies = [
        ("📊 8h截面动量 (Rank15-45)", csm_sum),
        ("🔄 H3b 4h均值回归", h3b_sum),
        ("📉 1h破位纯空 (子账户)", dc_sum),
        ("⚡ ETH 1m脉冲 (COMBO_B2)", eth_sum),
        ("📡 极端资费反空", fs_sum),
    ]

    total_realized = sum(s["realized_pnl_usd"] for _, s in strategies if s)
    total_closed = sum(s["closed_count"] for _, s in strategies if s)
    total_wins = sum(s["wins"] for _, s in strategies if s)
    total_open = sum(s["open_count"] for _, s in strategies if s)
    total_wr = (total_wins / total_closed * 100.0) if total_closed > 0 else 0.0
    wallet_eq = fs_sum["wallet_equity_usd"] if fs_sum else None
    sub_eq = dc_sum["sub_equity_usd"] if dc_sum else None
    if wallet_eq is not None and sub_eq is not None:
        total_wallet_eq: float | None = wallet_eq + sub_eq
        wallet_delta = f"主账户 {wallet_eq:.2f} U + 子账户 {sub_eq:.2f} U"
    elif wallet_eq is not None:
        total_wallet_eq = wallet_eq
        wallet_delta = "仅主账户（子账户未同步）"
    elif sub_eq is not None:
        total_wallet_eq = sub_eq
        wallet_delta = "仅子账户（主账户未同步）"
    else:
        total_wallet_eq = None
        wallet_delta = "暂无账户余额快照"

    eth_lev = max(1, int(getattr(_eth_pulse_cfg_mod, "LEVERAGE", 10)))
    h3b_lev = max(1, int(load_h3b_mr_config().leverage))
    fs_lev = max(1, int(cfg.live_leverage))
    csm_def_lev = max(1, int(getattr(_cs_mom_cfg_mod, "DEFAULT_TARGET_LEVERAGE", 10)))
    dc_def_lev = max(1, int(getattr(_donchian_cfg_mod, "DEFAULT_TARGET_LEVERAGE", 5)))

    main_margin_used = 0.0
    sub_margin_used = 0.0
    open_symbols: list[str] = []
    if eth_sum and eth_sum["active_pos"]:
        open_symbols.append("ETHUSDT")
        ap = eth_sum["active_pos"]
        ep = float(ap.get("entry_price") or 0.0)
        q = float(ap.get("quantity") or 0.0)
        ap_lev = max(1, int(ap.get("leverage") or eth_lev))
        main_margin_used += (ep * q) / ap_lev
    if h3b_sum:
        for p in h3b_sum["open_positions"]:
            open_symbols.append(p["symbol"])
            main_margin_used += float(p["notional_usd"]) / h3b_lev
    if fs_sum:
        for t in fs_sum["open_trades"]:
            open_symbols.append(t["symbol"])
            main_margin_used += float(t["notional_usdt"]) / fs_lev
    if csm_sum:
        for p in csm_sum["open_legs"]:
            open_symbols.append(p["symbol"])
            leg_m = float(p.get("margin_usd") or 0.0)
            if leg_m <= 0:
                leg_m = float(p["notional_usd"]) / max(1, int(p.get("leverage") or csm_def_lev))
            main_margin_used += leg_m
    if dc_sum:
        for p in dc_sum["open_positions"]:
            open_symbols.append(p["symbol"])
            dc_m = float(p.get("margin_usd") or 0.0)
            if dc_m <= 0:
                dc_m = float(p["notional_usd"]) / max(1, int(p.get("leverage") or dc_def_lev))
            sub_margin_used += dc_m

    total_margin_used = main_margin_used + sub_margin_used
    margin_ratio_pct = (
        (total_margin_used / total_wallet_eq * 100.0)
        if (total_wallet_eq is not None and total_wallet_eq > 0)
        else None
    )
    margin_delta = (
        f"占总本金 {margin_ratio_pct:.1f}% · 主 {main_margin_used:.1f}U + 子 {sub_margin_used:.1f}U"
        if margin_ratio_pct is not None
        else f"主 {main_margin_used:.1f}U + 子 {sub_margin_used:.1f}U"
    )

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric(
        "实盘合计已实现净利（5策略）",
        f"{total_realized:+.2f} U",
        f"共平仓 {total_closed} 笔 · 综合胜率 {total_wr:.1f}%" if total_closed else "等待首笔实盘平仓",
        delta_color="off",
    )
    c2.metric(
        "实盘当前总持仓",
        f"{total_open} 笔",
        (", ".join(open_symbols[:5]) + (f" 等{len(open_symbols)}币" if len(open_symbols) > 5 else "")) if open_symbols else "当前全策略空仓",
        delta_color="off",
    )
    c3.metric(
        "当前实际保证金占用",
        f"{total_margin_used:.2f} U",
        margin_delta,
        delta_color="off",
    )
    c4.metric(
        "合约钱包总余额（主+子）",
        f"{total_wallet_eq:.2f} U" if total_wallet_eq is not None else "—",
        wallet_delta,
        delta_color="off",
    )
    c5.metric(
        "合约实盘在线快照",
        f"{sum(1 for _, s in strategies if s)} / 5",
        "主账户 4 策略 + 子账户 1 策略（现货见独立页签）",
        delta_color="off",
    )

    st.subheader("📊 各实盘策略独立收益对比")
    col_tbl, col_bar = st.columns([3.3, 1.7])
    comp_rows = []
    bar_names: list[str] = []
    bar_vals: list[float] = []
    for label, s in strategies:
        if s is None:
            comp_rows.append(
                {
                    "实盘策略": label,
                    "快照状态": "未同步",
                    "当前持仓": "—",
                    "已平仓笔数": 0,
                    "胜率": "—",
                    "PF": "—",
                    "已实现净利(U)": 0.0,
                    "参考浮盈(U)": "—",
                    "最大回撤(U)": "—",
                }
            )
            continue
        if label.startswith("⚡"):
            pos_desc = "ETHUSDT" if s["active_pos"] else "空仓"
            unreal_str = f"{s['est_unreal_pnl_usd']:+.2f}" if s["open_count"] else "0.00"
        elif label.startswith("🔄"):
            pos_desc = ", ".join(p["symbol"] for p in s["open_positions"]) if s["open_positions"] else "空仓"
            unreal_str = f"{s['est_unreal_pnl_usd']:+.2f}" if s["open_count"] else "0.00"
        elif label.startswith("🎯"):
            pos_desc = f"ZECUSDT ({s['inv_units']:+d}份)" if s["open_count"] else "空仓"
            unreal_str = f"{s['est_unreal_pnl_usd']:+.2f}" if s["open_count"] else "0.00"
        elif label.startswith("📊"):
            n_l = sum(1 for p in s["open_legs"] if p["side"] == "LONG")
            n_s = sum(1 for p in s["open_legs"] if p["side"] == "SHORT")
            pos_desc = f"{n_l}多/{n_s}空" if s["open_legs"] else "空仓"
            unreal_str = f"{s['est_unreal_pnl_usd']:+.2f}" if s["open_count"] else "0.00"
        elif label.startswith("📉"):
            pos_desc = ", ".join(p["symbol"] for p in s["open_positions"]) if s["open_positions"] else "空仓"
            unreal_str = f"{s['est_unreal_pnl_usd']:+.2f}" if s["open_count"] else "0.00"
        else:
            pos_desc = ", ".join(t["symbol"] for t in s["open_trades"]) if s["open_trades"] else "空仓"
            unreal_str = "见详情" if s["open_count"] else "0.00"

        comp_rows.append(
            {
                "实盘策略": label,
                "快照状态": f"同步于 {fmt_ts(s['mtime_ms'], with_sec=False)}",
                "当前持仓": f"{s['open_count']} 笔 ({pos_desc})",
                "已平仓笔数": s["closed_count"],
                "胜率": f"{s['win_rate']*100:.1f}%" if s["closed_count"] else "—",
                "PF": f"{s['pf']:.2f}" if s["closed_count"] else "—",
                "已实现净利(U)": round(s["realized_pnl_usd"], 2),
                "参考浮盈(U)": unreal_str,
                "最大回撤(U)": round(s["max_dd_usd"], 2),
            }
        )
        bar_names.append(label)
        bar_vals.append(round(s["realized_pnl_usd"], 2))

    with col_tbl:
        st.dataframe(comp_rows, use_container_width=True, hide_index=True)

    with col_bar:
        if bar_names:
            fig = go.Figure(
                go.Bar(
                    x=bar_names,
                    y=bar_vals,
                    marker_color=["#2ECC71" if v >= 0 else "#FF6B6B" for v in bar_vals],
                    text=[f"{v:+.2f} U" for v in bar_vals],
                    textposition="outside",
                )
            )
            fig.add_hline(y=0.0, line_dash="dot", line_color="#708596")
            fig.update_layout(
                height=240,
                margin=dict(l=12, r=12, t=24, b=16),
                yaxis_title="已实现净利 (U)",
            )
            st.plotly_chart(fig, use_container_width=True)

    # 当前实盘持仓汇总
    st.subheader("🔴 当前实盘持仓汇总（跨策略）")
    all_open_rows: list[dict] = []
    if eth_sum and eth_sum["active_pos"]:
        ap = eth_sum["active_pos"]
        ep = float(ap.get("entry_price") or 0.0)
        q = float(ap.get("quantity") or 0.0)
        ap_lev = max(1, int(ap.get("leverage") or eth_lev))
        side_s = str(ap.get("direction") or ap.get("side") or "")
        all_open_rows.append(
            {
                "实盘策略": "⚡ ETH 1m脉冲",
                "币种": "ETHUSDT",
                "方向": "🟢 多" if side_s.upper() in ("LONG", "BUY", "做多") else "🔴 空",
                "数量": f"{q:g}",
                "名义(U)": round(ep * q, 1),
                "保证金(U)": round((ep * q) / ap_lev, 1),
                "开仓价": f"{ep:.6g}",
                "参考价": f"{eth_sum['last_price']:.6g}" if eth_sum["last_price"] else "—",
                "参考浮盈(U)": f"{eth_sum['est_unreal_pnl_usd']:+.2f}",
                "止损 / 止盈": f"SL {ap.get('invalidation_price') or ap.get('stop_price') or '—'}",
                "开仓时间": _fmt_iso_bj(str(ap.get("opened_at") or ap.get("entry_time") or "")),
            }
        )
    if h3b_sum:
        for p in h3b_sum["open_positions"]:
            notl = float(p["notional_usd"])
            all_open_rows.append(
                {
                    "实盘策略": "🔄 H3b 4h均值回归",
                    "币种": p["symbol"],
                    "方向": "🟢 多" if str(p["side"]).upper() == "LONG" else "🔴 空",
                    "数量": p["quantity"],
                    "名义(U)": round(notl, 1),
                    "保证金(U)": round(notl / h3b_lev, 1),
                    "开仓价": f"{float(p['entry_price']):.6g}",
                    "参考价": f"{float(p['ref_price']):.6g}",
                    "参考浮盈(U)": f"{float(p['ref_unreal_pnl_usd']):+.2f}",
                    "止损 / 止盈": f"SL {float(p['sl_price']):.6g} / TP {float(p['tp_price']):.6g}",
                    "开仓时间": fmt_ts(int(p["opened_at_ms"]), with_sec=False),
                }
            )
    if fs_sum:
        for t in fs_sum["open_trades"]:
            notl = float(t["notional_usdt"])
            all_open_rows.append(
                {
                    "实盘策略": "📡 极端资费反空",
                    "币种": t["symbol"],
                    "方向": "🔴 空",
                    "数量": f"{float(t['qty']):g}",
                    "名义(U)": round(notl, 1),
                    "保证金(U)": round(notl / fs_lev, 1),
                    "开仓价": f"{float(t['entry_price']):.6g}",
                    "参考价": f"{float(t['last_price'] or t['entry_price']):.6g}",
                    "参考浮盈(U)": "见详情",
                    "止损 / 止盈": f"SL {float(t['sl_price']):.6g}",
                    "开仓时间": fmt_ts(int(t["entry_time_ms"]), with_sec=False),
                }
            )
    if csm_sum:
        for p in csm_sum["open_legs"]:
            notl = float(p["notional_usd"])
            leg_m = float(p.get("margin_usd") or 0.0)
            if leg_m <= 0:
                leg_m = notl / max(1, int(p.get("leverage") or csm_def_lev))
            all_open_rows.append(
                {
                    "实盘策略": "📊 8h截面动量",
                    "币种": p["symbol"],
                    "方向": "🟢 多" if str(p["side"]).upper() == "LONG" else "🔴 空",
                    "数量": f"{float(p['qty']):g}",
                    "名义(U)": round(notl, 1),
                    "保证金(U)": round(leg_m, 1),
                    "开仓价": f"{float(p['entry_price']):.6g}",
                    "参考价": f"{float(p['last_mark_price'] or p['entry_price']):.6g}",
                    "参考浮盈(U)": f"{float(p['unrealized_pnl_usd']):+.2f}",
                    "止损 / 止盈": f"SL {float(p['stop_price']):.6g}",
                    "开仓时间": _fmt_iso_bj(str(p.get("opened_at") or "")),
                }
            )
    if dc_sum:
        for p in dc_sum["open_positions"]:
            notl = float(p["notional_usd"])
            dc_m = float(p.get("margin_usd") or 0.0)
            if dc_m <= 0:
                dc_m = notl / max(1, int(p.get("leverage") or dc_def_lev))
            all_open_rows.append(
                {
                    "实盘策略": "📉 1h破位纯空(子)",
                    "币种": p["symbol"],
                    "方向": "🔴 空",
                    "数量": f"{float(p['qty']):g}",
                    "名义(U)": round(notl, 1),
                    "保证金(U)": round(dc_m, 1),
                    "开仓价": f"{float(p['entry_price']):.6g}",
                    "参考价": f"{float(p['last_mark_price'] or p['entry_price']):.6g}",
                    "参考浮盈(U)": f"{float(p['unrealized_pnl_usd']):+.2f}",
                    "止损 / 止盈": f"SL {float(p['stop_price']):.6g}",
                    "开仓时间": _fmt_iso_bj(str(p.get("opened_at") or "")),
                }
            )
    if all_open_rows:
        st.dataframe(all_open_rows, use_container_width=True, hide_index=True)
    else:
        st.caption("当前 5 条合约实盘策略均为空仓等待信号。")

    # 全实盘最新开平仓记录汇总
    st.subheader("🧾 全实盘最新开平仓记录（按时间倒序，可切上方单策略看完整明细）")
    feed_rows: list[tuple[float, dict]] = []
    if eth_sum:
        for o in eth_sum["orders"][:40]:
            dt = _parse_iso_dt(o.get("created_at") or o.get("cutoff_utc"))
            ts_val = dt.timestamp() if dt else 0.0
            qty = float(o.get("quantity") or 0.0)
            px = float(o.get("price") or 0.0)
            rpnl = o.get("realized_pnl")
            feed_rows.append(
                (
                    ts_val,
                    {
                        "时间": _fmt_iso_bj(o.get("created_at") or o.get("cutoff_utc") or ""),
                        "实盘策略": "⚡ ETH 1m脉冲",
                        "币种": "ETHUSDT",
                        "动作": o.get("action") or o.get("side"),
                        "数量": f"{qty:g}",
                        "成交价": f"{px:.6g}",
                        "名义(U)": round(px * qty, 1),
                        "净盈亏(U)": f"{float(rpnl):+.2f}" if rpnl is not None else "开仓",
                        "原因 / 备注": o.get("reason") or "",
                    },
                )
            )
    if h3b_sum:
        for p in h3b_sum["open_positions"]:
            feed_rows.append(
                (
                    int(p["opened_at_ms"]) / 1000.0,
                    {
                        "时间": fmt_ts(int(p["opened_at_ms"]), with_sec=False),
                        "实盘策略": "🔄 H3b 4h均值回归",
                        "币种": p["symbol"],
                        "动作": "开多(持仓中)" if str(p["side"]).upper() == "LONG" else "开空(持仓中)",
                        "数量": p["quantity"],
                        "成交价": f"{float(p['entry_price']):.6g}",
                        "名义(U)": round(float(p["notional_usd"]), 1),
                        "净盈亏(U)": f"浮盈 {float(p['ref_unreal_pnl_usd']):+.2f}",
                        "原因 / 备注": f"SL={float(p['sl_price']):.6g} / TP={float(p['tp_price']):.6g}",
                    },
                )
            )
        for t in h3b_sum["closed_trades"][-40:]:
            feed_rows.append(
                (
                    int(t["closed_at_ms"]) / 1000.0,
                    {
                        "时间": fmt_ts(int(t["closed_at_ms"]), with_sec=False),
                        "实盘策略": "🔄 H3b 4h均值回归",
                        "币种": t["symbol"],
                        "动作": f"平{'多' if str(t['side']).upper() == 'LONG' else '空'}({t['reason']})",
                        "数量": t["quantity"],
                        "成交价": f"{float(t['entry_price']):.6g} → {float(t['exit_price']):.6g}",
                        "名义(U)": round(float(t["notional_usd"]), 1),
                        "净盈亏(U)": f"{float(t['pnl_usd_f']):+.2f}",
                        "原因 / 备注": f"持仓 {t['hold_hours']:.1f}h · {t['reason']}",
                    },
                )
            )
    if fs_sum:
        for t in (fs_sum["open_trades"] + fs_sum["closed_trades"])[:40]:
            ts_ms = int(t["exit_time_ms"] or t["entry_time_ms"])
            is_open = t["status"] == "OPEN"
            feed_rows.append(
                (
                    ts_ms / 1000.0,
                    {
                        "时间": fmt_ts(ts_ms, with_sec=False),
                        "实盘策略": "📡 极端资费反空",
                        "币种": t["symbol"],
                        "动作": "开空(持仓中)" if is_open else f"平空({t.get('exit_reason') or '已平仓'})",
                        "数量": f"{float(t['qty']):g}",
                        "成交价": (
                            f"{float(t['entry_price']):.6g}"
                            if is_open or not t.get("exit_price")
                            else f"{float(t['entry_price']):.6g} → {float(t['exit_price']):.6g}"
                        ),
                        "名义(U)": round(float(t["notional_usdt"]), 1),
                        "净盈亏(U)": f"{float(t['net_pnl_usdt']):+.2f}" if t.get("net_pnl_usdt") is not None else "持仓中",
                        "原因 / 备注": f"资费 {float(t['trigger_fr'])*100:+.3f}%",
                    },
                )
            )
    if csm_sum:
        for p in csm_sum["open_legs"]:
            dt = _parse_iso_dt(p.get("opened_at"))
            feed_rows.append(
                (
                    dt.timestamp() if dt else 0.0,
                    {
                        "时间": _fmt_iso_bj(str(p.get("opened_at") or "")),
                        "实盘策略": "📊 8h截面动量",
                        "币种": p["symbol"],
                        "动作": "开多(持仓中)" if str(p["side"]).upper() == "LONG" else "开空(持仓中)",
                        "数量": f"{float(p['qty']):g}",
                        "成交价": f"{float(p['entry_price']):.6g}",
                        "名义(U)": round(float(p["notional_usd"]), 1),
                        "净盈亏(U)": f"浮盈 {float(p['unrealized_pnl_usd']):+.2f}",
                        "原因 / 备注": f"Rank#{int(p['entry_vol_rank'])} · SL={float(p['stop_price']):.6g}",
                    },
                )
            )
        for t in csm_sum["closed_trades"][:40]:
            dt = _parse_iso_dt(t.get("closed_at"))
            feed_rows.append(
                (
                    dt.timestamp() if dt else 0.0,
                    {
                        "时间": _fmt_iso_bj(str(t.get("closed_at") or "")),
                        "实盘策略": "📊 8h截面动量",
                        "币种": t["symbol"],
                        "动作": f"平{'多' if str(t['side']).upper() == 'LONG' else '空'}({t['reason']})",
                        "数量": f"{float(t['qty']):g}",
                        "成交价": f"{float(t['entry_price']):.6g} → {float(t['exit_price']):.6g}",
                        "名义(U)": round(float(t["notional_usd"]), 1),
                        "净盈亏(U)": f"{float(t['net_pnl_usd']):+.2f}",
                        "原因 / 备注": str(t["reason"]),
                    },
                )
            )
    if dc_sum:
        for p in dc_sum["open_positions"]:
            dt = _parse_iso_dt(p.get("opened_at"))
            feed_rows.append(
                (
                    dt.timestamp() if dt else 0.0,
                    {
                        "时间": _fmt_iso_bj(str(p.get("opened_at") or "")),
                        "实盘策略": "📉 1h破位纯空(子)",
                        "币种": p["symbol"],
                        "动作": "开空(持仓中)",
                        "数量": f"{float(p['qty']):g}",
                        "成交价": f"{float(p['entry_price']):.6g}",
                        "名义(U)": round(float(p["notional_usd"]), 1),
                        "净盈亏(U)": f"浮盈 {float(p['unrealized_pnl_usd']):+.2f}",
                        "原因 / 备注": f"SL={float(p['stop_price']):.6g} · 放量 {float(p['entry_vol_ratio']):.2f}x",
                    },
                )
            )
        for t in dc_sum["closed_trades"][:40]:
            dt = _parse_iso_dt(t.get("closed_at"))
            feed_rows.append(
                (
                    dt.timestamp() if dt else 0.0,
                    {
                        "时间": _fmt_iso_bj(str(t.get("closed_at") or "")),
                        "实盘策略": "📉 1h破位纯空(子)",
                        "币种": t["symbol"],
                        "动作": f"平空({t['reason']})",
                        "数量": f"{float(t['qty']):g}",
                        "成交价": f"{float(t['entry_price']):.6g} → {float(t['exit_price']):.6g}",
                        "名义(U)": round(float(t["notional_usd"]), 1),
                        "净盈亏(U)": f"{float(t['net_pnl_usd']):+.2f}",
                        "原因 / 备注": f"持仓 {float(t['hold_hours']):.1f}h · {t['reason']}",
                    },
                )
            )

    feed_rows.sort(key=lambda item: item[0], reverse=True)
    if feed_rows:
        st.dataframe([r for _, r in feed_rows[:60]], use_container_width=True, hide_index=True)
    else:
        st.caption("暂无实盘开平仓记录。")


def _render_spot_vhb_live_body(mirror_db: Path, local_db: Path) -> None:
    """🪙 现货 1D 水位分档价值维持（ETH/SOL · honey 独立现货账户）专属收益与账本视图。"""
    db_path = mirror_db if mirror_db.is_file() else local_db
    source_tag = "🇸🇬 新加坡镜像" if db_path == mirror_db else "💻 本地实盘库"
    data = load_spot_vhb_live_summary(db_path, fetch_live=True)
    if data is None:
        st.info(
            "尚未检测到「现货价值维持·实盘」镜像库，请点击右上角「🔄 同步新加坡数据」拉取最新只读快照。"
        )
        return

    sv_cfg = load_spot_vhb_config()
    cfg_target_map = {c.coin: float(c.maintain_val) for c in sv_cfg.coins}
    cfg_gap_map = {c.coin: float(c.buy_trigger_gap_usdt) for c in sv_cfg.coins}
    default_trigger_gap = float(sv_cfg.coins[0].buy_trigger_gap_usdt) if sv_cfg.coins else 200.0
    coins_label = " / ".join(c.coin for c in sv_cfg.coins) if sv_cfg.coins else "ETH / SOL"
    total_target = sum(cfg_target_map.get(p["coin"], p["target"]) for p in data["positions"])

    st.caption(
        f"数据来源：{source_tag}（同步于 {fmt_ts(data['mtime_ms'])}） · 现货账户：`{data['account']}` · "
        f"每日触发：`{sv_cfg.schedule_time} (北京时间)` · 标的：`{coins_label}` · "
        f"补仓门槛：`缺口 ≥ {default_trigger_gap:.0f} U`"
    )

    net_capital_usd = data["total_capital_usd"] - data["total_cash_usd"]
    cap_sub = (
        f"累计投入 {data['total_capital_usd']:.2f} U − 卖回 {data['total_cash_usd']:.2f} U"
        if data["total_cash_usd"] > 0.01
        else f"累计手续费 {data['total_fee_usd']:.2f} U（前期卖回已并账）"
    )
    c1, c2, c3, c4 = st.columns(4)
    c1.metric(
        "当前持仓总市值",
        f"{data['total_market_value_usd']:.2f} U",
        f"恒定目标合计 {total_target:.0f} U · {len(data['positions'])} 币",
        delta_color="off",
    )
    c2.metric(
        "总投入本金",
        f"{net_capital_usd:.2f} U",
        cap_sub,
        delta_color="off",
    )
    c3.metric(
        "资产总盈亏 / 收益率",
        f"{data['total_pnl_usd']:+.2f} U",
        f"{data['return_pct']:+.2f}%",
    )
    c4.metric(
        "累计成交 / 待核对",
        f"{data['closed_count']} 笔",
        f"待核对 {len(data['pending_orders'])} 笔",
        delta_color="off",
    )

    if data["pending_orders"]:
        st.warning(f"存在 {len(data['pending_orders'])} 笔待核对订单，下一轮执行将优先查询原订单结果，不会重复下单。")

    st.subheader("🪙 分币种持仓与收益明细")
    pos_table = []
    for p in data["positions"]:
        eff_target = cfg_target_map.get(p["coin"], p["target"])
        trigger_gap = cfg_gap_map.get(p["coin"], default_trigger_gap)
        gap = eff_target - p["market_value"]
        if gap >= trigger_gap:
            status_txt = f"🟡 达标待反转 (≥{trigger_gap:.0f}U)"
        elif gap > 0:
            status_txt = f"⚪ 未达门槛 (<{trigger_gap:.0f}U)"
        else:
            status_txt = "🟢 高于目标 (不卖)"
        be_px = p["breakeven_price"]
        to_be_pct = p["to_breakeven_pct"]
        be_gap_txt = "—" if be_px <= 0 else ("✅ 已回本" if to_be_pct <= 0 else f"+{to_be_pct:.1f}%")
        pos_table.append(
            {
                "币种": p["coin"],
                "恒定目标(U)": round(eff_target, 2),
                "持仓数量": f"{p['quantity']:.6f}",
                "成本均价(U)": round(p["avg_cost"], 2),
                "真实回本价(U)": round(be_px, 2),
                "参考现价(U)": round(p["ref_price"], 2),
                "距回本": be_gap_txt,
                "持仓市值(U)": round(p["market_value"], 2),
                "距目标缺口(U)": round(gap, 2),
                "补仓状态": status_txt,
                "净投入本金(U)": round(p["net_capital"], 2),
                "总盈亏(U)": round(p["total_pnl_usd"], 2),
                "收益率": f"{p['return_pct']:+.2f}%",
            }
        )
    st.dataframe(pos_table, use_container_width=True, hide_index=True)

    col_l, col_r = st.columns([2.2, 1.0])
    with col_l:
        st.subheader("🧾 成交流水")
        if data["trade_events"]:
            ev_table = [
                {
                    "时间": ev["time_bj"],
                    "币种": ev["coin"],
                    "动作": ev["action"],
                    "数量": f"{ev['quantity']:.6g}" if ev["quantity"] > 0 else "—",
                    "成交价(U)": f"{ev['price']:.4g}" if ev["price"] > 0 else "—",
                    "成交额(U)": round(ev["notional_usd"], 2) if ev["notional_usd"] > 0 else "—",
                }
                for ev in data["trade_events"][:50]
            ]
            st.dataframe(ev_table, use_container_width=True, hide_index=True)
        else:
            st.caption("暂无成交记录。")
    with col_r:
        st.subheader("⚙️ 现货价值维持规则")
        sample_target = int(round(cfg_target_map.get("ETH", 1800.0)))
        sample_trigger_mv = max(0, int(round(sample_target - default_trigger_gap)))
        st.markdown(
            f"""
            - **独立现货账户**：`{data['account']}`，与主合约账户 API 物理隔离
            - **每日定时评估**：北京时间 `{sv_cfg.schedule_time}`（UTC 00:03，日线收盘后 3 分钟）
            - **恒定维持目标**：单币恒定价值 `{sample_target:,} U`（不再动态上调目标）
            - **低于补仓**：市值低于目标且 **缺口 ≥ `{default_trigger_gap:.0f} U`**（即市值 ≤ `{sample_trigger_mv:,} U`），并在日线出现「前阴后阳」反转确认时补齐至 `{sample_target:,} U`
            - **高于不卖出**：市值高于目标时只持有不卖出
            - **单币总盈亏**：`当前持仓市值 − 净投入本金`（净投入已扣除前期卖出回笼的现金，一目了然）
            - **真实回本价**：`净投入本金 ÷ 持仓数量`（已包含历史已实现损益及 BNB 并账亏损，涨至该价即彻底回本）
            """
        )


def _render_eth_pulse_live_body(mirror_db: Path, local_db: Path) -> None:
    """⚡ ETH 1m 脉冲（COMBO_B2 · 实盘）专属收益与开仓记录视图。"""
    db_path = mirror_db if mirror_db.is_file() else local_db
    source_tag = "🇸🇬 新加坡镜像" if db_path == mirror_db else "💻 本地实盘库"
    data = load_eth_pulse_live_summary(db_path)
    if data is None:
        st.info(
            "尚未检测到「ETH 1m 脉冲·实盘」镜像库，请点击右上角「🔄 同步新加坡数据」拉取最新只读快照。"
        )
        return

    ep_cfg = load_eth_pulse_config()
    hb = data["last_heartbeat"]
    last_run = data["last_run"]
    st.caption(
        f"数据源：{source_tag}（`{db_path.name}`）｜同步于 `{fmt_ts(data['mtime_ms'])}`"
        + (f"｜最近心跳：`{_fmt_iso_bj(str(hb.get('time', '')))}`" if hb.get("time") else "")
        + (
            f"｜最新收盘：`{data['last_price']:.2f} U`（日线：{last_run.get('daily_direction') or '—'} · 动作：`{last_run.get('action')}`）"
            if last_run
            else ""
        )
    )

    ap = data["active_pos"]
    if ap:
        _side_raw = str(ap.get("side") or ap.get("direction") or "").upper()
        _is_long = _side_raw in ("LONG", "BUY", "做多")
        _qty = float(ap.get("quantity") or 0.0)
        _entry_px = float(ap.get("entry_price") or 0.0)
        _notional = _entry_px * _qty
        _unreal = float(data["est_unreal_pnl_usd"] or 0.0)
        _ret_pct = (_unreal / _notional * 100.0) if _notional > 0 else 0.0
        pos_val = f"{'🟢 做多' if _is_long else '🔴 做空'} {_qty:g} ETH"
        pos_sub = f"浮盈 {_unreal:+.2f} U ({_ret_pct:+.2f}%) · 名义 {_notional:,.1f} U"
    else:
        pos_val = "空仓"
        pos_sub = "等待 1m 脉冲信号"

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("当前持仓", pos_val, pos_sub, delta_color="normal" if ap else "off")
    c2.metric(
        "累计已实现净利",
        f"{data['realized_pnl_usd']:+.2f} U",
        f"最大回撤 {data['max_dd_usd']:.2f} U",
        delta_color="off",
    )
    c3.metric(
        "实盘已平仓回合",
        f"{data['closed_count']} 笔",
        f"胜率 {data['win_rate']*100:.1f}% · PF {data['pf']:.2f}" if data["closed_count"] else "等待首笔平仓",
        delta_color="off",
    )
    c4.metric(
        "累计手续费",
        f"-{data['total_fee_usd']:.2f} U",
        f"共 {len(data['orders'])} 笔订单",
        delta_color="off",
    )

    t_pos, t_pnl, t_log = st.tabs(["📌 当前持仓与运行状态", "📈 收益曲线与开平仓记录", "📋 1h 扫描日志与策略规则"])
    with t_pnl:
        rts = data["round_trips"]
        if rts:
            xs = [
                (_parse_iso_dt(r["closed_at"]) or datetime.now(UTC)).astimezone(DISPLAY_ZONE).replace(tzinfo=None)
                for r in rts
            ]
            ys = [r["cum_pnl_usd"] for r in rts]
            notes = [
                f"{'多' if r['direction'] == 'LONG' else '空'} {r['qty']:g} ETH · 本笔 {r['net_pnl_usd']:+.2f} U ({r['close_reason']})"
                for r in rts
            ]
            st.plotly_chart(_make_cum_pnl_chart(xs, ys, notes, color="#47CEB1"), use_container_width=True)

        st.subheader("🧾 实盘回合盈亏台账（开仓 → 平仓配对）")
        if rts:
            rt_rows = [
                {
                    "开仓时间": _fmt_iso_bj(r["opened_at"]),
                    "平仓时间": _fmt_iso_bj(r["closed_at"]),
                    "持仓(h)": round(r["hold_hours"], 1),
                    "方向": "🟢 多" if r["direction"] == "LONG" else "🔴 空",
                    "数量(ETH)": f"{r['qty']:g}",
                    "开仓价": f"{r['entry_price']:.2f}",
                    "平仓价": f"{r['exit_price']:.2f}",
                    "名义(U)": round(r["notional_usd"], 1),
                    "手续费(U)": round(-r["fee_usd"], 3),
                    "净盈亏(U)": round(r["net_pnl_usd"], 2),
                    "净收益率": f"{r['ret_pct']*100:+.2f}%",
                    "累计净利(U)": round(r["cum_pnl_usd"], 2),
                    "开仓信号": r["open_reason"],
                    "平仓原因": r["close_reason"],
                }
                for r in reversed(rts)
            ]
            st.dataframe(rt_rows, use_container_width=True, hide_index=True)
        else:
            st.caption("暂无已平仓实盘回合。")

        st.subheader("📋 完整开平仓订单流水（含币安订单号）")
        if data["orders"]:
            ord_rows = [
                {
                    "ID": o["id"],
                    "成交时间": _fmt_iso_bj(o.get("created_at") or o.get("cutoff_utc") or ""),
                    "动作": o["action"],
                    "方向": o["side"],
                    "数量(ETH)": o["quantity"],
                    "成交价": f"{float(o['price']):.2f}",
                    "名义(U)": round(float(o["price"]) * float(o["quantity"]), 1),
                    "手续费(U)": round(-float(o["fee"]), 4),
                    "已实现净盈亏(U)": (
                        f"{float(o['realized_pnl']):+.2f}" if o.get("realized_pnl") is not None else "—"
                    ),
                    "状态": o["status"],
                    "原因": o["reason"],
                    "币安订单号": o.get("exchange_order_id") or "—",
                }
                for o in data["orders"]
            ]
            st.dataframe(ord_rows, use_container_width=True, hide_index=True)
        else:
            st.caption("暂无实盘订单记录。")

    with t_pos:
        if ap:
            qty = float(ap.get("quantity") or 0.0)
            entry_px = float(ap.get("entry_price") or 0.0)
            ref_px = float(data["last_price"] or 0.0)
            entry_fee = float(ap.get("entry_fee") or 0.0)
            invalidation = ap.get("invalidation")
            inv_px = float(invalidation) if invalidation is not None else None
            stop_px_raw = ap.get("disaster_stop_price")
            stop_px = float(stop_px_raw) if stop_px_raw is not None else None
            stop_oid = ap.get("disaster_stop_order_id") or None
            tp_px_raw = ap.get("partial_tp_price")
            tp_px = float(tp_px_raw) if tp_px_raw is not None else None
            tp_oid = ap.get("partial_tp_order_id") or None
            tp_qty_raw = ap.get("partial_tp_quantity")
            tp_qty = float(tp_qty_raw) if tp_qty_raw is not None else None
            tp_filled = bool(ap.get("partial_tp_filled", False))
            be_armed = bool(ap.get("breakeven_armed", False))
            opened_at_str = str(ap.get("opened_at") or "")
            dt_open = _parse_iso_dt(opened_at_str)
            hold_hours = (
                max(0.0, (datetime.now(UTC) - dt_open).total_seconds() / 3600.0)
                if dt_open
                else None
            )
            hold_txt = f"{hold_hours:.1f}h" if hold_hours is not None else "—"

            def _dist_txt(target_px: float | None) -> str:
                if target_px is None or ref_px <= 0:
                    return "—"
                return f"{(target_px - ref_px) / ref_px * 100:+.2f}%"

            col_info, col_orders = st.columns([1.2, 2.0])
            with col_info:
                st.markdown("**📌 持仓与信号明细**")
                inv_str = f"{inv_px:.2f} U（距现价 {_dist_txt(inv_px)}）" if inv_px is not None else "—"
                info_rows = [
                    {"项目": "开仓均价", "数值": f"{entry_px:.2f} U" + (f"（现价 {ref_px:.2f} U）" if ref_px > 0 else "")},
                    {"项目": "结构失效位", "数值": inv_str},
                    {"项目": "开仓信号", "数值": str(ap.get("reason") or "—")},
                    {"项目": "开仓时间 (北京)", "数值": f"{_fmt_iso_bj(opened_at_str)}（已持仓 {hold_txt}）"},
                    {"项目": "开仓手续费", "数值": f"{entry_fee:.4f} U"},
                    {"项目": "保本止损状态", "数值": "✅ 已上移保本" if be_armed else "⏳ 未激活"},
                ]
                st.dataframe(info_rows, use_container_width=True, hide_index=True)

            with col_orders:
                st.markdown("**🛡️ 交易所保护单与分批止盈**")
                if tp_filled:
                    tp_status = "✅ 已成交"
                elif tp_oid:
                    tp_status = "⏳ 挂单中"
                else:
                    tp_status = "— 未挂单"
                protect_rows = [
                    {
                        "类型": "保本止损单" if be_armed else "灾难硬止损 (STOP_MARKET)",
                        "触发/目标价": f"{stop_px:.2f} U" if stop_px is not None else "—",
                        "距现价": _dist_txt(stop_px),
                        "数量(ETH)": f"{qty:g}",
                        "状态": "✅ 已挂单" if stop_oid else "— 未挂单",
                        "币安订单号": str(stop_oid) if stop_oid else "—",
                    },
                    {
                        "类型": "分批止盈 (半仓)",
                        "触发/目标价": f"{tp_px:.2f} U" if tp_px is not None else "—",
                        "距现价": _dist_txt(tp_px),
                        "数量(ETH)": f"{tp_qty:g}" if tp_qty is not None else "—",
                        "状态": tp_status,
                        "币安订单号": str(tp_oid) if tp_oid else "—",
                    },
                ]
                st.dataframe(protect_rows, use_container_width=True, hide_index=True)

            with st.expander("🔍 查看原始持仓 JSON", expanded=False):
                st.json(ap)
        else:
            st.info("当前 ETHUSDT 空仓，等待整点 1h 结构信号 + 1m 脉冲确认与 DVOL 排雷放行。")

        if data["worker_info"] or hb:
            st.markdown("**⚙️ Worker 运行状态**")
            with st.container(border=True):
                w1, w2, w3, w4 = st.columns(4)
                wi = data["worker_info"] or {}
                w1.metric("运行模式", str(wi.get("mode") or "—"))
                w2.metric("进程 PID", str(wi.get("pid") or "—"))
                w3.metric("启动时间", _fmt_iso_bj(str(wi.get("started_at") or "")) if wi.get("started_at") else "—")
                w4.metric("最近心跳", _fmt_iso_bj(str(hb.get("time") or "")) if hb.get("time") else "—")

    with t_log:
        col_l, col_r = st.columns([3.2, 1.8])
        with col_l:
            st.subheader("最近 1h 评估日志")
            if data["hourly_runs"]:
                hr_rows = [
                    {
                        "时间": _fmt_iso_bj(r["cutoff_utc"]),
                        "收盘价": f"{float(r['close_price']):.2f}",
                        "日线方向": r.get("daily_direction") or "—",
                        "最大1m实体%": f"{float(r['max_1m_body_pct']):.2f}%",
                        "脉冲": "✅" if int(r["has_pulse"]) else "—",
                        "动作": r["action"],
                        "原始信号": r.get("raw_signal_reason") or "—",
                        "过滤/出场说明": r.get("exit_note") or r.get("filter_note") or "—",
                    }
                    for r in data["hourly_runs"][:48]
                ]
                st.dataframe(hr_rows, use_container_width=True, hide_index=True)
            else:
                st.caption("暂无每小时评估日志。")
        with col_r:
            st.subheader("⚙️ ETH 1m 脉冲实盘规则")
            stop_txt = f"{ep_cfg.disaster_stop_pct*100:.1f}%" if ep_cfg.disaster_stop_pct else "关闭"
            st.markdown(
                f"""
                - **标的与杠杆**：`ETHUSDT` · 全仓 `10x`（普通仓 `1.0 ETH` / 轻仓 `0.5 ETH`）
                - **1m 脉冲质检**：信号当小时最大 `|close-open|/open ≥ 0.5%`
                - **宏观双排雷**：ETH DVOL 门控 `{'开启' if ep_cfg.dvol_gate_enabled else '关闭'}`（`DVOL < 60d P75` 且 `DVOL ≥ RV7`）
                - **灾难硬止损**：盘中兜底 `STOP_MARKET` `{stop_txt}`
                - **整点调度**：每小时整点 `+12s` 评估收盘结构与持仓失效位
                """
            )


def _render_h3b_mr_live_body(mirror_db: Path, local_db: Path) -> None:
    """🔄 H3b 4h 顺势均值回归 · 实盘专属收益与开仓记录视图。"""
    db_path = mirror_db if mirror_db.is_file() else local_db
    source_tag = "🇸🇬 新加坡镜像" if db_path == mirror_db else "💻 本地实盘库"
    data = load_h3b_mr_live_summary(db_path)
    if data is None:
        st.info(
            "尚未检测到「H3b 4h 均值回归·实盘」镜像库，请点击右上角「🔄 同步新加坡数据」拉取最新只读快照。"
        )
        return

    h_cfg = load_h3b_mr_config()
    pool = data["active_pool"] or {}
    pool_syms = pool.get("symbols") or list(h_cfg.symbols)
    last_eval = data["last_eval"]
    st.caption(
        f"数据源：{source_tag}（`{db_path.name}`）｜同步于 `{fmt_ts(data['mtime_ms'])}`"
        + (f"｜最近 4h 评估：`{fmt_ts(int(last_eval['bar_close_ms']), with_sec=False)}`" if last_eval else "")
        + (f"｜币池刷新：`{_fmt_iso_bj(str(pool.get('updated_at', '')))}`" if pool.get("updated_at") else "")
    )

    tot_notional = sum(float(p["notional_usd"]) for p in data["open_positions"])
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("实盘镜像状态", "🇸🇬 LIVE 只读", f"同步于 {fmt_ts(data['mtime_ms'], with_sec=False)}")
    c2.metric(
        "累计已实现净利",
        f"{data['realized_pnl_usd']:+.2f} U",
        f"最大回撤 {data['max_dd_usd']:.2f} U",
    )
    c3.metric(
        "当前持仓槽位",
        f"{data['open_count']} / {h_cfg.max_slots}",
        f"总名义 {tot_notional:.0f} U · 参考浮盈 {data['est_unreal_pnl_usd']:+.2f} U",
    )
    c4.metric(
        "实盘已平仓笔数",
        f"{data['closed_count']} 笔",
        f"胜率 {data['win_rate']*100:.1f}% · PF {data['pf']:.2f}" if data["closed_count"] else "等待首笔平仓",
    )
    c5.metric(
        "动态标的池",
        f"{len(pool_syms)} 币",
        f"单边上限 {h_cfg.max_per_side} 槽",
    )
    c6.metric(
        "单笔风控口径",
        f"R = {h_cfg.risk_usd:.0f} U",
        f"名义上限 {h_cfg.max_notional_usd:.0f} U · {h_cfg.leverage}x",
    )

    t1, t2, t3 = st.tabs(["📌 当前持仓与动态币池", "📈 收益曲线与开平仓记录", "📋 4h 评估日志与策略规则"])
    with t1:
        st.subheader("🔴 当前实盘持仓")
        if data["open_positions"]:
            p_rows = []
            for p in data["open_positions"]:
                side = str(p["side"]).upper()
                p_rows.append(
                    {
                        "币种": p["symbol"],
                        "方向": "🟢 多" if side == "LONG" else "🔴 空",
                        "数量": p["quantity"],
                        "名义(U)": round(float(p["notional_usd"]), 1),
                        "开仓价": f"{float(p['entry_price']):.6g}",
                        "最新4h参考价": f"{float(p['ref_price']):.6g}",
                        "参考浮盈(U)": round(float(p["ref_unreal_pnl_usd"]), 2),
                        "参考浮盈%": f"{float(p['ref_ret_pct'])*100:+.2f}%",
                        "止损价": f"{float(p['sl_price']):.6g} ({float(p['sl_pct'])*100:.1f}%)",
                        "止盈价(MA20)": f"{float(p['tp_price']):.6g}",
                        "开仓时间": fmt_ts(int(p["opened_at_ms"]), with_sec=False),
                        "已持仓(h)": round(float(p["hold_hours"]), 1),
                        "距72h超时": fmt_countdown(int(p["rem_sec"])),
                        "TP / SL 订单号": f"{p.get('tp_order_id') or '—'} / {p.get('sl_order_id') or '—'}",
                    }
                )
            st.dataframe(p_rows, use_container_width=True, hide_index=True)
        else:
            st.caption("当前无实盘持仓（等待 4h 收盘出现顺势 EMA60 且 |Z| ≥ 1.8 的偏离回归机会）。")

        st.subheader(f"🌐 当前动态币池（共 {len(pool_syms)} 币）")
        st.code(", ".join(pool_syms), language=None)

    with t2:
        closed = data["closed_trades"]
        if closed:
            xs = [
                datetime.fromtimestamp(int(t["closed_at_ms"]) / 1000, tz=UTC).astimezone(DISPLAY_ZONE).replace(tzinfo=None)
                for t in closed
            ]
            ys = [t["cum_pnl_usd"] for t in closed]
            notes = [f"{t['symbol']} {t['side']} {t['pnl_usd_f']:+.2f} U ({t['reason']})" for t in closed]
            st.plotly_chart(_make_cum_pnl_chart(xs, ys, notes, color="#58A6FF"), use_container_width=True)

        st.subheader("🧾 实盘已平仓记录")
        if closed:
            c_rows = [
                {
                    "ID": t["id"],
                    "币种": t["symbol"],
                    "方向": "🟢 多" if str(t["side"]).upper() == "LONG" else "🔴 空",
                    "数量": t["quantity"],
                    "名义(U)": round(float(t["notional_usd"]), 1),
                    "开仓价": f"{float(t['entry_price']):.6g}",
                    "平仓价": f"{float(t['exit_price']):.6g}",
                    "开仓时间": fmt_ts(int(t["opened_at_ms"]), with_sec=False),
                    "平仓时间": fmt_ts(int(t["closed_at_ms"]), with_sec=False),
                    "持仓(h)": round(float(t["hold_hours"]), 1),
                    "净盈亏(U)": round(float(t["pnl_usd_f"]), 2),
                    "净收益率": f"{float(t['ret_pct'])*100:+.2f}%",
                    "累计净利(U)": round(float(t["cum_pnl_usd"]), 2),
                    "平仓原因": t["reason"],
                }
                for t in reversed(closed)
            ]
            st.dataframe(c_rows, use_container_width=True, hide_index=True)
        else:
            st.caption("暂无已平仓实盘记录（当前持仓平仓后会自动记入此处）。")

    with t3:
        col_l, col_r = st.columns([3.2, 1.8])
        with col_l:
            st.subheader("最近 4h 评估日志")
            only_action = st.checkbox("仅看非 HOLD/SKIP 动作", value=False, key="h3b_eval_only_action")
            ev_rows = data["eval_logs"]
            if only_action:
                ev_rows = [
                    r for r in ev_rows
                    if str(r.get("action") or "").upper() not in ("HOLD", "SKIP", "NONE", "NO_SIGNAL")
                ]
            if ev_rows:
                show_ev = [
                    {
                        "4h收盘": fmt_ts(int(r["bar_close_ms"]), with_sec=False),
                        "币种": r["symbol"],
                        "收盘价": f"{float(r['close_price']):.6g}",
                        "EMA60": f"{float(r['ema60']):.6g}",
                        "MA20": f"{float(r['ma20']):.6g}",
                        "Z-Score": f"{float(r['z_score']):+.2f}",
                        "动作": r["action"],
                        "说明": r["note"],
                    }
                    for r in ev_rows[:80]
                ]
                st.dataframe(show_ev, use_container_width=True, hide_index=True)
            else:
                st.caption("暂无符合条件的评估日志。")
        with col_r:
            st.subheader("⚙️ H3b 4h 均值回归规则")
            st.markdown(
                f"""
                - **趋势顺势**：4h `EMA60` 定大方向，剔除 `ETHUSDT` / `ZECUSDT` 避免与主线冲突
                - **偏离入场**：4h `|Z-Score| ≥ 1.8`（顺势回调/反抽），按 `|Z|` 降序择优开仓
                - **反波动率定仓**：全仓 `{h_cfg.leverage}x`，单笔固定风险 `R = {h_cfg.risk_usd:.0f} U`，单笔名义上限 `{h_cfg.max_notional_usd:.0f} U`
                - **并发风控**：总槽位 `{h_cfg.max_slots}`，单边同向最多 `{h_cfg.max_per_side}` 槽
                - **服务端止盈止损**：止盈挂 `MA20`（Maker），硬止损 `2.0×ATR14`（限幅 `2%~8%`），最长持仓 `72h` 超时平仓
                """
            )


def main() -> None:
    st.set_page_config(page_title="策略监控面板 · 实盘分策略 & 模拟盘", page_icon="📡", layout="wide")
    st.markdown(
        "<style>[data-testid='stAppViewContainer'] * { opacity: 1 !important; transition: none !important; }</style>",
        unsafe_allow_html=True,
    )
    cfg = load_config()

    col_title, col_mode, col_btn = st.columns([4.6, 3.6, 1.8])
    with col_mode:
        st.write("")
        mode_choice = st.radio(
            "监控模式",
            ["🔴 实盘监控 (6策略)", "🧪 模拟盘监控 (3策略)"],
            horizontal=True,
            label_visibility="collapsed",
            key="dashboard_mode_choice",
        )
    is_live_mode = mode_choice.startswith("🔴")

    with col_btn:
        st.write("")
        if st.button("🔄 同步新加坡数据", use_container_width=True, type="primary"):
            with st.spinner("正在一次同步新加坡全部 9 个策略快照（6实盘 + 3模拟）..."):
                try:
                    sync_all_vps_snapshots(
                        VPS_MIRROR_DB,
                        VPS_CS_MOM_MIRROR_DB,
                        MULTI_MM_SIM_MIRROR_DB,
                        DONCHIAN_MIRROR_DB,
                        PAIRS_SIM_MIRROR_DB,
                        ETH_PULSE_MIRROR_DB,
                        H3B_MR_MIRROR_DB,
                        CS_MOM_LIVE_MIRROR_DB,
                        SPOT_VHB_MIRROR_DB,
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"同步失败: {exc}")

    if is_live_mode:
        live_choice = st.radio(
            "实盘策略",
            [
                "📋 实盘分策略总览",
                "📊 8h截面动量",
                "🔄 H3b 4h均值回归",
                "📉 1h破位纯空",
                "⚡ ETH 1m脉冲",
                "📡 极端资费反空",
                "🪙 现货价值维持",
            ],
            horizontal=True,
            label_visibility="collapsed",
            key="dashboard_live_strategy",
        )
        with col_title:
            if live_choice.startswith("📋"):
                st.title("🔴 实盘监控 · 分策略总览")
            elif live_choice.startswith("📊"):
                st.title("🔴 实盘 · 8h 截面动量")
            elif live_choice.startswith("🔄"):
                st.title("🔴 实盘 · H3b 4h 均值回归")
            elif live_choice.startswith("📉"):
                st.title("🔴 实盘 · 1h 破位纯空")
            elif live_choice.startswith("⚡"):
                st.title("🔴 实盘 · ETH 1m 脉冲")
            elif live_choice.startswith("🪙"):
                st.title("🔴 实盘 · 现货价值维持")
            else:
                st.title("🔴 实盘 · 极端资费反空")

        if live_choice.startswith("📋"):
            _render_live_overview_body(
                cfg,
                ETH_PULSE_MIRROR_DB,
                H3B_MR_MIRROR_DB,
                VPS_MIRROR_DB,
                CS_MOM_LIVE_MIRROR_DB,
                DONCHIAN_MIRROR_DB,
            )
        elif live_choice.startswith("📊"):
            _render_cs_mom_body(CS_MOM_LIVE_MIRROR_DB, is_live_view=True, local_db=CS_MOM_LIVE_LOCAL_DB)
        elif live_choice.startswith("🔄"):
            _render_h3b_mr_live_body(H3B_MR_MIRROR_DB, H3B_MR_LOCAL_DB)
        elif live_choice.startswith("📉"):
            _render_donchian_short_body(DONCHIAN_MIRROR_DB, DONCHIAN_LOCAL_DB)
        elif live_choice.startswith("⚡"):
            _render_eth_pulse_live_body(ETH_PULSE_MIRROR_DB, ETH_PULSE_LOCAL_DB)
        elif live_choice.startswith("🪙"):
            _render_spot_vhb_live_body(SPOT_VHB_MIRROR_DB, SPOT_VHB_LOCAL_DB)
        else:
            _render_live_body(cfg, VPS_MIRROR_DB)
    else:
        n_pairs = len(PAIRS_UNIVERSE)
        sim_choice = st.radio(
            "模拟策略",
            ["📊 截面动量", f"🔗 {n_pairs}对配对", "⚖️ 6币轻量做市"],
            horizontal=True,
            label_visibility="collapsed",
            key="dashboard_sim_strategy",
        )
        with col_title:
            if sim_choice.startswith("📊"):
                st.title("🧪 模拟盘 · 截面动量")
            elif sim_choice.startswith("🔗"):
                st.title(f"🧪 模拟盘 · {n_pairs} 对配对")
            else:
                st.title("🧪 模拟盘 · 6 币轻量做市")

        if sim_choice.startswith("📊"):
            _render_cs_mom_body(VPS_CS_MOM_MIRROR_DB)
        elif sim_choice.startswith("🔗"):
            _render_pairs_sim_body(PAIRS_SIM_MIRROR_DB, PAIRS_LOCAL_DB)
        else:
            _render_multi_mm_sim_body(MULTI_MM_SIM_MIRROR_DB, MULTI_MM_LOCAL_DB)


if __name__ == "__main__":
    main()
