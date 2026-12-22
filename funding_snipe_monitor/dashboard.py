"""极端资金费率监听与模拟/新加坡实盘本地监控面板。

启动方式：
    uv run python -m funding_snipe_monitor dashboard --port 8520
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import plotly.graph_objects as go
import streamlit as st

from funding_snipe_monitor.config import DB_PATH, DISPLAY_ZONE, load_config
from funding_snipe_monitor.storage import (
    list_all_trades,
    list_equity_curve,
    list_recent_logs,
    list_watchlist,
    read_monitor_summary,
)
from funding_snipe_monitor.vps_sync import VPS_MIRROR_DB, sync_vps_snapshot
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

    ref_init_eq = float(curve[0]["equity_usdt"]) if curve else cfg.initial_equity_usdt
    current_equity = float(summary.get("equity_usdt", ref_init_eq))
    stats = compute_stats(trades, ref_init_eq, current_equity)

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
                unrl_px = (ep - lp) * qty
                est_fr = notional * float(t["trigger_fr"])
                est_fee = notional * (cfg.taker_fee_rate * 2.0)
                est_net = unrl_px + est_fr - est_fee
                exit_rem = max(0, (int(t["settlement_time_ms"]) + cfg.hold_after_settle_sec * 1000 - now_ms) // 1000)
                open_rows.append(
                    {
                        "币种": t["symbol"],
                        "开仓时间": fmt_ts(t["entry_time_ms"]),
                        "预测资费": f"{float(t['trigger_fr'])*100:+.3f}%",
                        "开空均价": f"{ep:.6g}",
                        "最新卖一": f"{lp:.6g}",
                        "硬止损价(+5%)": f"{float(t['sl_price']):.6g}",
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

        with st.expander(f"📊 极端正资金费率对照观察榜（≥ +{cfg.watch_pos_fr*100:.2f}%，共 {len(pos_list)} 个）", expanded=False):
            if pos_list:
                pos_rows = [
                    {
                        "币种": w["symbol"],
                        "预测资费": f"{float(w['funding_rate'])*100:+.4f}%",
                        "结算倒计时": fmt_countdown(max(0, (int(w["next_funding_time_ms"]) - now_ms) // 1000)),
                        "标记价": f"{float(w['mark_price']):.6g}",
                        "基差(标-指)": f"{float(w['basis_pct'])*100:+.3f}%",
                        "盘口点差": f"{float(w['spread_pct'])*100:.3f}%" if w["spread_pct"] is not None else "—",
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
        if trades:
            t_rows = []
            for t in trades:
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
            st.info("暂无成交记录。")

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
                    """
                )


@st.fragment(run_every=5)
def _live_body_auto(cfg, db_path: Path, is_vps_view: bool) -> None:
    _render_live_body(cfg, db_path, is_vps_view)


def main() -> None:
    st.set_page_config(page_title="资费反空 · 本地模拟 & 新加坡实盘面板", page_icon="📡", layout="wide")
    st.markdown(
        "<style>[data-testid='stAppViewContainer'] * { opacity: 1 !important; transition: none !important; }</style>",
        unsafe_allow_html=True,
    )
    cfg = load_config()

    col_title, col_view, col_btn = st.columns([5, 2.5, 1.8])
    with col_title:
        st.title("📡 「资费反空」监控与收益面板")
    with col_view:
        st.write("")
        view_choice = st.radio(
            "数据源",
            ["🇸🇬 新加坡实盘 (只读)", "🖥️ 本地模拟盘"],
            horizontal=True,
            label_visibility="collapsed",
        )
    is_vps_view = view_choice.startswith("🇸🇬")
    active_db = VPS_MIRROR_DB if is_vps_view else DB_PATH

    with col_btn:
        st.write("")
        if is_vps_view:
            if st.button("🔄 同步新加坡实盘", use_container_width=True, type="primary"):
                with st.spinner("正在经由 SSH 拉取只读快照..."):
                    try:
                        sync_vps_snapshot(VPS_MIRROR_DB)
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

    if is_vps_view:
        # 实盘只读镜像不需要 5s 轮询本地文件（点按钮时即刻同步刷新）
        _render_live_body(cfg, active_db, is_vps_view=True)
    else:
        _live_body_auto(cfg, active_db, is_vps_view=False)


if __name__ == "__main__":
    main()
