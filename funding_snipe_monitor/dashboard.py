"""极端资金费率监听与模拟/新加坡实盘本地监控面板。

启动方式：
    uv run python -m funding_snipe_monitor dashboard --port 8520
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import importlib
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import plotly.graph_objects as go
import streamlit as st

from cs_mom_live.config import load_config as load_cs_mom_config
from cs_mom_live.storage import get_realized_summary as cs_mom_realized_summary, load_open_legs, open_db as open_cs_mom_db
from cs_mom_live.vps_sync import VPS_CS_MOM_MIRROR_DB, sync_cs_mom_snapshot
from funding_snipe_monitor.config import DB_PATH, DISPLAY_ZONE, load_config
from funding_snipe_monitor.storage import (
    list_all_trades,
    list_equity_curve,
    list_recent_logs,
    list_watchlist,
    read_monitor_summary,
)
from funding_snipe_monitor import vps_sync as _vps_sync_mod
if not hasattr(_vps_sync_mod, "sync_all_vps_snapshots"):
    importlib.reload(_vps_sync_mod)
VPS_MIRROR_DB = _vps_sync_mod.VPS_MIRROR_DB
sync_all_vps_snapshots = _vps_sync_mod.sync_all_vps_snapshots
from funding_snipe_monitor.worker import FundingMonitorWorker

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


def _render_live_body(cfg, db_path: Path, is_vps_view: bool) -> None:
    if is_vps_view and not db_path.is_file():
        st.info("尚未拉取新加坡实盘镜像，请点击右上角「🔄 同步新加坡实盘」拉取最新只读快照。")
        return

    summary = read_monitor_summary(db_path)
    watchlist = list_watchlist(db_path)
    trades = list_all_trades(db_path, limit=200)
    curve = list_equity_curve(db_path)
    logs = list_recent_logs(db_path, limit=120)

    last_scan_ms = int(summary.get("last_scan_ms", "0"))
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    heartbeat_age = (now_ms - last_scan_ms) // 1000 if last_scan_ms else 999999
    worker_alive = heartbeat_age <= 60

    main_trades = [t for t in trades if t.get("mode") != "POS_DRY_RUN"]
    pos_dryrun_trades = [t for t in trades if t.get("mode") == "POS_DRY_RUN"]

    ref_init_eq = float(curve[0]["equity_usdt"]) if curve else cfg.initial_equity_usdt
    current_equity = float(summary.get("equity_usdt", ref_init_eq))
    stats = compute_stats(main_trades, ref_init_eq, current_equity)

    # 核心指标卡片
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    with c1:
        if is_vps_view:
            mtime_ms = int(db_path.stat().st_mtime * 1000)
            st.metric(
                "新加坡镜像快照",
                "🇸🇬 LIVE 只读",
                f"同步于 {fmt_ts(mtime_ms)}",
            )
        else:
            st.metric(
                "后台监听状态",
                "🟢 运行中" if worker_alive else "🔴 未运行/超时",
                f"心跳 {heartbeat_age}s 前 · {summary.get('data_source', 'WS')}" if last_scan_ms else "尚未扫描",
            )
    with c2:
        st.metric(
            "全市场覆盖 / 观察池",
            f"{summary.get('total_symbols_scanned', '0')} 币",
            f"观察 {summary.get('watch_count', '0')} ｜ 准触发 {summary.get('qualified_count', '0')}",
        )
    with c3:
        st.metric(
            "合约钱包余额" if is_vps_view else "模拟账户净值",
            f"{current_equity:.2f} U",
            f"策略累计 {stats['total_pnl']:+.2f} U ({stats['total_ret']*100:+.2f}%)",
        )
    with c4:
        st.metric(
            "实盘成交笔数" if is_vps_view else "模拟成交笔数",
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
        size_hint = f"固定 {cfg.live_notional_usdt:.0f}U · 逐仓{cfg.live_leverage}x" if is_vps_view else f"单笔名义 {cfg.position_notional_ratio:.1f}x"
        st.metric(
            "策略最大回撤",
            f"{stats['max_dd']*100:.2f}%",
            size_hint,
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

        title_sub = "🧾 新加坡实盘成交台账（含实测滑点与币安订单号）" if is_vps_view else "🧾 本地模拟成交记录"
        st.subheader(title_sub)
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
            if is_vps_view:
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
            else:
                st.markdown(
                    f"""
                    - **视图模式**：🖥️ 本地模拟盘（DRY_RUN）
                    - **开空条件**：结前 `20s ~ 65s` · 预测资费 `≤ {cfg.trigger_neg_fr*100:.2f}%` · 30m量 `≥ {cfg.min_vol_30m_usdt/1e6:.1f}M U`
                    - **模拟仓位**：初始 `{cfg.initial_equity_usdt:.0f} U`，单笔 `{cfg.position_notional_ratio:.1f}x` 净值，最多 `{cfg.max_concurrent_positions}` 笔
                    - **出场风控**：盘中 `ask1` `+{cfg.stop_loss_pct*100:.0f}%` 止损，否则结后 `{cfg.hold_after_settle_sec // 60}m` 平仓
                    - **正费率副策略（仅 DRY_RUN）**：预测资费 `≥ +{cfg.trigger_pos_fr*100:.2f}%` · 30m量 `≥ {cfg.pos_min_vol_30m_usdt/1e6:.1f}M U` · `ask1` 开多 / `bid1` 平多 · 固定 `{cfg.pos_dryrun_notional_usdt:.0f} U` 独立模拟记账
                    """
                )


@st.fragment(run_every=5)
def _live_body_auto(cfg, db_path: Path, is_vps_view: bool) -> None:
    _render_live_body(cfg, db_path, is_vps_view)


def _fmt_iso_bj(iso_str: str) -> str:
    try:
        return datetime.fromisoformat(iso_str).astimezone(DISPLAY_ZONE).strftime("%m-%d %H:%M")
    except Exception:
        return iso_str


def _render_cs_mom_body(db_path: Path) -> None:
    if not db_path.is_file():
        st.info("尚未拉取新加坡截面动量模拟盘镜像，请点击右上角「🔄 同步新加坡模拟盘」拉取最新只读快照。")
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


def main() -> None:
    st.set_page_config(page_title="策略监控面板 · 资费反空 & 截面动量", page_icon="📡", layout="wide")
    st.markdown(
        "<style>[data-testid='stAppViewContainer'] * { opacity: 1 !important; transition: none !important; }</style>",
        unsafe_allow_html=True,
    )
    cfg = load_config()

    col_title, col_view, col_btn = st.columns([4.2, 3.8, 1.8])
    with col_view:
        st.write("")
        view_choice = st.radio(
            "数据源",
            ["🇸🇬 资费反空·实盘", "🖥️ 资费反空·本地", "📊 截面动量·SG模拟"],
            horizontal=True,
            label_visibility="collapsed",
        )
    is_cs_mom = view_choice.startswith("📊")
    is_vps_view = view_choice.startswith("🇸🇬")
    active_db = VPS_MIRROR_DB if is_vps_view else DB_PATH

    with col_title:
        if is_cs_mom:
            st.title("📊 截面动量 · 新加坡模拟")
        else:
            st.title("📡 「资费反空」监控与收益面板")

    with col_btn:
        st.write("")
        if is_cs_mom or is_vps_view:
            if st.button("🔄 同步新加坡数据", use_container_width=True, type="primary"):
                with st.spinner("正在一次同步新加坡「资费反空 + 截面动量」两份快照..."):
                    try:
                        sync_all_vps_snapshots(VPS_MIRROR_DB, VPS_CS_MOM_MIRROR_DB)
                        st.rerun()
                    except Exception as exc:
                        st.error(f"同步失败: {exc}")
        else:
            if st.button("🔄 立即手动扫描", use_container_width=True):
                try:
                    FundingMonitorWorker(cfg=cfg).run_once()
                    st.rerun()
                except Exception as exc:
                    st.error(f"手动扫描失败: {exc}")

    if is_cs_mom:
        _render_cs_mom_body(VPS_CS_MOM_MIRROR_DB)
    elif is_vps_view:
        # 实盘只读镜像不需要 5s 轮询本地文件（点按钮时即刻同步刷新）
        _render_live_body(cfg, active_db, is_vps_view=True)
    else:
        _live_body_auto(cfg, active_db, is_vps_view=False)


if __name__ == "__main__":
    main()
