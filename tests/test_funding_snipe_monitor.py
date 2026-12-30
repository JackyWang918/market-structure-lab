"""funding_snipe_monitor 单元测试：覆盖开空触发、流动性过滤、到期平仓与硬止损核算。"""

from __future__ import annotations

from pathlib import Path

from funding_snipe_monitor.config import MonitorConfig
from funding_snipe_monitor.market import BookTop, PremiumTicker
from funding_snipe_monitor.storage import list_all_trades, list_watchlist, read_monitor_summary
from funding_snipe_monitor.worker import FundingMonitorWorker


class FakeClient:
    def __init__(self) -> None:
        self.tickers: list[PremiumTicker] = []
        self.books: dict[str, BookTop] = {}
        self.vols: dict[str, float] = {}
        self.settled_fr: dict[str, float] = {}

    def fetch_all_premium_index(self) -> list[PremiumTicker]:
        return self.tickers

    def fetch_all_book_tickers(self) -> dict[str, BookTop]:
        return self.books

    def fetch_book_ticker(self, symbol: str) -> BookTop:
        return self.books[symbol]

    def fetch_vol_30m_usdt(self, symbol: str) -> float:
        return self.vols.get(symbol, 0.0)

    def fetch_settled_funding_rate(self, symbol: str, settlement_time_ms: int) -> float | None:
        return self.settled_fr.get(symbol)


def test_open_and_close_5m_profit_and_low_liq_skip(tmp_path: Path) -> None:
    db_path = tmp_path / "test_monitor.sqlite3"
    cfg = MonitorConfig(initial_equity_usdt=1000.0, position_notional_ratio=0.50, taker_fee_rate=0.0005)
    client = FakeClient()
    worker = FundingMonitorWorker(cfg=cfg, client=client, db_path=db_path)

    settle_ms = 1_800_000_000_000
    t_open = settle_ms - 55_000  # 结前 55s，命中开仓窗口

    client.tickers = [
        PremiumTicker("HOTUSDT", 1.00, 1.01, -0.0180, settle_ms, t_open),
        PremiumTicker("THINUSDT", 2.00, 2.02, -0.0200, settle_ms, t_open),
    ]
    client.books = {
        "HOTUSDT": BookTop("HOTUSDT", bid_price=1.00, bid_qty=5000, ask_price=1.001, ask_qty=5000),
        "THINUSDT": BookTop("THINUSDT", bid_price=2.00, bid_qty=100, ask_price=2.01, ask_qty=100),
    }
    client.vols = {"HOTUSDT": 8_000_000.0, "THINUSDT": 1_200_000.0}

    res1 = worker.run_once(now_ms=t_open)
    assert res1["open_count"] == 1

    wl = {w["symbol"]: w for w in list_watchlist(db_path)}
    assert wl["HOTUSDT"]["status"] == "OPEN"
    assert wl["THINUSDT"]["status"] == "LOW_LIQ"

    # 结算后 5 分钟：HOTUSDT 砸盘 -4.0%（ask1 = 0.96），实际结算费率 -1.80%
    t_close = settle_ms + 300_000
    client.books["HOTUSDT"] = BookTop("HOTUSDT", bid_price=0.959, bid_qty=5000, ask_price=0.960, ask_qty=5000)
    client.settled_fr["HOTUSDT"] = -0.0180

    res2 = worker.run_once(now_ms=t_close)
    assert res2["open_count"] == 0

    trades = list_all_trades(db_path)
    assert len(trades) == 1
    tr = trades[0]
    assert tr["status"] == "CLOSED"
    assert tr["exit_reason"] == "TIME_5M"
    # 名义 500U：价格盈利 +4% (+20U) - 资费 1.8% (-9U) - 双边Taker 0.1% (-0.5U) = +10.5U
    assert abs(tr["price_pnl_usdt"] - 20.0) < 1e-6
    assert abs(tr["funding_pnl_usdt"] - (-9.0)) < 1e-6
    assert abs(tr["fee_usdt"] - 0.5) < 1e-6
    assert abs(tr["net_pnl_usdt"] - 10.5) < 1e-6

    summary = read_monitor_summary(db_path)
    assert abs(float(summary["equity_usdt"]) - 1010.5) < 1e-6


def test_stop_loss_before_settlement_pays_zero_funding(tmp_path: Path) -> None:
    db_path = tmp_path / "test_sl.sqlite3"
    cfg = MonitorConfig(initial_equity_usdt=1000.0, position_notional_ratio=0.50, stop_loss_pct=0.05)
    client = FakeClient()
    worker = FundingMonitorWorker(cfg=cfg, client=client, db_path=db_path)

    settle_ms = 1_800_000_000_000
    t_open = settle_ms - 50_000
    client.tickers = [PremiumTicker("PUMPUSDT", 10.0, 10.1, -0.0200, settle_ms, t_open)]
    client.books = {"PUMPUSDT": BookTop("PUMPUSDT", 10.0, 1000, 10.01, 1000)}
    client.vols = {"PUMPUSDT": 10_000_000.0}

    worker.run_once(now_ms=t_open)

    # 结算前 10 秒就暴拉 +6% 触发 5% 硬止损 -> 未经过结算，资费支出应为 0
    t_sl = settle_ms - 10_000
    client.books["PUMPUSDT"] = BookTop("PUMPUSDT", 10.58, 1000, 10.60, 1000)
    worker.run_once(now_ms=t_sl)

    tr = list_all_trades(db_path)[0]
    assert tr["status"] == "CLOSED"
    assert tr["exit_reason"] == "STOP_LOSS_5%"
    assert tr["funding_pnl_usdt"] == 0.0
    assert abs(tr["price_pnl_usdt"] - (-30.0)) < 1e-6


class FakeLiveExchange:
    def __init__(
        self,
        wallet: float = 400.0,
        available: float = 300.0,
        existing_positions: set[str] | None = None,
    ) -> None:
        self.wallet = wallet
        self.available = available
        self.existing_positions: set[str] = set(existing_positions or ())
        self.opened: list[dict] = []
        self.closed: list[dict] = []
        self.already_closed_by_sl = False

    def read_usdt_balance(self) -> dict[str, float]:
        return {"wallet": self.wallet, "available": self.available}

    def has_any_position(self, symbol: str) -> bool:
        return symbol in self.existing_positions

    def open_short_with_stop(
        self,
        *,
        symbol: str,
        notional_usdt: float,
        ref_price: float,
        stop_loss_pct: float,
        client_tag: str,
    ) -> dict:
        fill_px = ref_price * 0.999  # 模拟 10bps 滑点
        fill_qty = notional_usdt / fill_px
        self.opened.append({"symbol": symbol, "notional": notional_usdt, "fill_px": fill_px})
        return {
            "order_id": "ord_123",
            "fill_price": fill_px,
            "fill_qty": fill_qty,
            "notional_usdt": notional_usdt,
            "sl_price": fill_px * (1.0 + stop_loss_pct),
            "sl_algo_id": "algo_456",
            "sl_error": "",
        }

    def close_short_market(
        self,
        *,
        symbol: str,
        qty: float,
        sl_algo_id: str | None,
        client_tag: str,
        fallback_price: float,
    ) -> dict:
        self.closed.append({"symbol": symbol, "sl_algo_id": sl_algo_id})
        if self.already_closed_by_sl:
            return {"already_closed_by_sl": True, "fill_price": fallback_price, "fill_qty": qty, "order_id": ""}
        return {"already_closed_by_sl": False, "fill_price": fallback_price, "fill_qty": qty, "order_id": "ord_999"}


def test_live_mode_guards_and_execution(tmp_path: Path) -> None:
    db_path = tmp_path / "test_live.sqlite3"
    cfg = MonitorConfig(
        mode="LIVE",
        live_notional_usdt=100.0,
        live_leverage=5,
        live_min_avail_usdt=120.0,
        max_concurrent_positions=5,
        wecom_webhook_url="",
    )
    client = FakeClient()
    exch = FakeLiveExchange(wallet=400.0, available=280.0)
    worker = FundingMonitorWorker(cfg=cfg, client=client, db_path=db_path, live_exchange=exch)

    settle_ms = 1_800_000_000_000
    t_open = settle_ms - 50_000
    client.tickers = [
        # ETHUSDT 在黑名单，绝不可开仓
        PremiumTicker("ETHUSDT", 2000.0, 2020.0, -0.0200, settle_ms, t_open),
        PremiumTicker("ALTUSDT", 1.00, 1.02, -0.0180, settle_ms, t_open),
    ]
    client.books = {
        "ETHUSDT": BookTop("ETHUSDT", 2000.0, 100, 2000.1, 100),
        "ALTUSDT": BookTop("ALTUSDT", 1.00, 5000, 1.001, 5000),
    }
    client.vols = {"ETHUSDT": 99_000_000.0, "ALTUSDT": 12_000_000.0}

    res = worker.run_once(now_ms=t_open)
    assert res["open_count"] == 1
    assert len(exch.opened) == 1
    assert exch.opened[0]["symbol"] == "ALTUSDT"
    assert exch.opened[0]["notional"] == 100.0

    # 结后 5 分钟平仓，自动撤 algo_456 止损单
    t_close = settle_ms + 300_000
    client.books["ALTUSDT"] = BookTop("ALTUSDT", 0.949, 5000, 0.950, 5000)
    client.settled_fr["ALTUSDT"] = -0.0180
    exch.wallet = 403.0
    worker.run_once(now_ms=t_close)

    assert len(exch.closed) == 1
    assert exch.closed[0]["sl_algo_id"] == "algo_456"
    tr = list_all_trades(db_path)[0]
    assert tr["mode"] == "LIVE"
    assert tr["open_order_id"] == "ord_123"
    assert tr["close_order_id"] == "ord_999"
    assert tr["sl_algo_id"] == "algo_456"
    assert abs(tr["entry_slippage_bps"] - 10.0) < 0.1
    assert tr["status"] == "CLOSED"


def test_live_mode_respects_min_available_balance(tmp_path: Path) -> None:
    db_path = tmp_path / "test_live_bal.sqlite3"
    cfg = MonitorConfig(mode="LIVE", live_notional_usdt=100.0, live_min_avail_usdt=120.0)
    client = FakeClient()
    exch = FakeLiveExchange(wallet=400.0, available=95.0)  # 低于 120U 留底线
    worker = FundingMonitorWorker(cfg=cfg, client=client, db_path=db_path, live_exchange=exch)

    settle_ms = 1_800_000_000_000
    t_open = settle_ms - 50_000
    client.tickers = [PremiumTicker("ALT2USDT", 1.00, 1.02, -0.0190, settle_ms, t_open)]
    client.books = {"ALT2USDT": BookTop("ALT2USDT", 1.00, 5000, 1.001, 5000)}
    client.vols = {"ALT2USDT": 15_000_000.0}

    res = worker.run_once(now_ms=t_open)
    assert res["open_count"] == 0
    assert len(exch.opened) == 0


def test_live_mode_blocks_eth_and_existing_main_account_position_while_allowing_zec(tmp_path: Path) -> None:
    """LIVE 模式应屏蔽 ETHUSDT/BTCUSDT（已放开 ZECUSDT），并在主账户已有该币种持仓时跳过开仓以防撞仓。"""
    db_path = tmp_path / "test_live_collision_guard.sqlite3"
    cfg = MonitorConfig(mode="LIVE", live_notional_usdt=100.0)
    assert cfg.live_min_avail_usdt == 250.0
    assert "ETHUSDT" in cfg.blacklist_symbols
    assert "ZECUSDT" not in cfg.blacklist_symbols

    client = FakeClient()
    exch = FakeLiveExchange(wallet=500.0, available=300.0, existing_positions={"INITUSDT"})
    worker = FundingMonitorWorker(cfg=cfg, client=client, db_path=db_path, live_exchange=exch)

    settle_ms = 1_800_000_000_000
    t_open = settle_ms - 50_000
    client.tickers = [
        PremiumTicker("ETHUSDT", 3000.0, 3010.0, -0.0200, settle_ms, t_open),
        PremiumTicker("ZECUSDT", 800.0, 810.0, -0.0200, settle_ms, t_open),
        PremiumTicker("INITUSDT", 0.50, 0.51, -0.0200, settle_ms, t_open),
        PremiumTicker("CLEANUSDT", 1.00, 1.02, -0.0180, settle_ms, t_open),
    ]
    client.books = {
        "ETHUSDT": BookTop("ETHUSDT", 3000.0, 100, 3000.1, 100),
        "ZECUSDT": BookTop("ZECUSDT", 800.0, 100, 800.1, 100),
        "INITUSDT": BookTop("INITUSDT", 0.50, 5000, 0.501, 5000),
        "CLEANUSDT": BookTop("CLEANUSDT", 1.00, 5000, 1.001, 5000),
    }
    client.vols = {
        "ETHUSDT": 50_000_000.0,
        "ZECUSDT": 50_000_000.0,
        "INITUSDT": 20_000_000.0,
        "CLEANUSDT": 15_000_000.0,
    }

    res = worker.run_once(now_ms=t_open)
    assert res["open_count"] == 2
    assert [o["symbol"] for o in exch.opened] == ["ZECUSDT", "CLEANUSDT"]


def test_pos_dryrun_open_and_close_5m_profit_and_low_liq_skip(tmp_path: Path) -> None:
    db_path = tmp_path / "test_pos_dryrun.sqlite3"
    cfg = MonitorConfig(
        initial_equity_usdt=1000.0,
        enable_pos_dryrun=True,
        trigger_pos_fr=0.0075,
        pos_min_vol_30m_usdt=2_000_000.0,
        pos_dryrun_notional_usdt=100.0,
        taker_fee_rate=0.0005,
    )
    client = FakeClient()
    worker = FundingMonitorWorker(cfg=cfg, client=client, db_path=db_path)

    settle_ms = 1_800_000_000_000
    t_open = settle_ms - 50_000

    client.tickers = [
        PremiumTicker("SQZUSDT", 1.00, 0.99, 0.0090, settle_ms, t_open),
        PremiumTicker("THINPOSUSDT", 2.00, 1.98, 0.0120, settle_ms, t_open),
    ]
    client.books = {
        "SQZUSDT": BookTop("SQZUSDT", bid_price=0.999, bid_qty=5000, ask_price=1.000, ask_qty=5000),
        "THINPOSUSDT": BookTop("THINPOSUSDT", bid_price=1.99, bid_qty=100, ask_price=2.00, ask_qty=100),
    }
    client.vols = {"SQZUSDT": 3_500_000.0, "THINPOSUSDT": 800_000.0}

    res1 = worker.run_once(now_ms=t_open)
    assert res1["open_count"] == 1

    wl = {w["symbol"]: w for w in list_watchlist(db_path)}
    assert wl["SQZUSDT"]["status"] == "OPEN"
    assert wl["THINPOSUSDT"]["status"] == "LOW_LIQ"

    # 结后 5m：SQZUSDT 逼空拉升 +3.0%（bid1 = 1.030），实结正资费 +0.90%
    t_close = settle_ms + 300_000
    client.books["SQZUSDT"] = BookTop("SQZUSDT", bid_price=1.030, bid_qty=5000, ask_price=1.031, ask_qty=5000)
    client.settled_fr["SQZUSDT"] = 0.0090

    res2 = worker.run_once(now_ms=t_close)
    assert res2["open_count"] == 0

    trades = list_all_trades(db_path)
    assert len(trades) == 1
    tr = trades[0]
    assert tr["mode"] == "POS_DRY_RUN"
    assert tr["side"] == "LONG"
    assert tr["status"] == "CLOSED"
    assert tr["exit_reason"] == "TIME_5M"
    assert tr["equity_after"] is None
    # 名义 100U：价格盈利 +3% (+3.0U) - 正资费支出 0.9% (-0.9U) - 双边Taker 0.1% (-0.1U) = +2.0U
    assert abs(tr["price_pnl_usdt"] - 3.0) < 1e-6
    assert abs(tr["funding_pnl_usdt"] - (-0.9)) < 1e-6
    assert abs(tr["fee_usdt"] - 0.1) < 1e-6
    assert abs(tr["net_pnl_usdt"] - 2.0) < 1e-6

    # 独立记账：绝不污染主线账户净值
    summary = read_monitor_summary(db_path)
    assert abs(float(summary["equity_usdt"]) - 1000.0) < 1e-6


def test_pos_dryrun_stop_loss_before_settlement_pays_zero_funding(tmp_path: Path) -> None:
    db_path = tmp_path / "test_pos_sl.sqlite3"
    cfg = MonitorConfig(
        enable_pos_dryrun=True,
        trigger_pos_fr=0.0075,
        pos_min_vol_30m_usdt=2_000_000.0,
        pos_dryrun_notional_usdt=100.0,
        stop_loss_pct=0.05,
    )
    client = FakeClient()
    worker = FundingMonitorWorker(cfg=cfg, client=client, db_path=db_path)

    settle_ms = 1_800_000_000_000
    t_open = settle_ms - 50_000
    client.tickers = [PremiumTicker("DUMPUSDT", 10.0, 9.9, 0.0150, settle_ms, t_open)]
    client.books = {"DUMPUSDT": BookTop("DUMPUSDT", 9.99, 1000, 10.0, 1000)}
    client.vols = {"DUMPUSDT": 5_000_000.0}

    worker.run_once(now_ms=t_open)

    # 结算前 10 秒暴跌 -6% 触发 -5% 硬止损 -> 未经历资费结算，资费支出应为 0
    t_sl = settle_ms - 10_000
    client.books["DUMPUSDT"] = BookTop("DUMPUSDT", 9.40, 1000, 9.41, 1000)
    worker.run_once(now_ms=t_sl)

    tr = list_all_trades(db_path)[0]
    assert tr["mode"] == "POS_DRY_RUN"
    assert tr["side"] == "LONG"
    assert tr["status"] == "CLOSED"
    assert tr["exit_reason"] == "STOP_LOSS_5%"
    assert tr["funding_pnl_usdt"] == 0.0
    assert abs(tr["price_pnl_usdt"] - (-6.0)) < 1e-6


def test_pos_dryrun_never_places_live_orders_in_live_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "test_pos_live_isolation.sqlite3"
    cfg = MonitorConfig(
        mode="LIVE",
        enable_pos_dryrun=True,
        trigger_pos_fr=0.0075,
        pos_min_vol_30m_usdt=2_000_000.0,
        pos_dryrun_notional_usdt=100.0,
        live_notional_usdt=100.0,
        live_min_avail_usdt=120.0,
        wecom_webhook_url="",
    )
    client = FakeClient()
    exch = FakeLiveExchange(wallet=400.0, available=300.0)
    worker = FundingMonitorWorker(cfg=cfg, client=client, db_path=db_path, live_exchange=exch)

    settle_ms = 1_800_000_000_000
    t_open = settle_ms - 50_000
    client.tickers = [PremiumTicker("POSONLYUSDT", 1.00, 0.99, 0.0100, settle_ms, t_open)]
    client.books = {"POSONLYUSDT": BookTop("POSONLYUSDT", 0.999, 5000, 1.000, 5000)}
    client.vols = {"POSONLYUSDT": 4_000_000.0}

    res = worker.run_once(now_ms=t_open)
    assert res["open_count"] == 1
    # 关键约束：即使在 LIVE 模式下，正费率副策略也绝不调用实盘交易所下单
    assert len(exch.opened) == 0

    t_close = settle_ms + 300_000
    client.books["POSONLYUSDT"] = BookTop("POSONLYUSDT", 1.020, 5000, 1.021, 5000)
    client.settled_fr["POSONLYUSDT"] = 0.0100
    worker.run_once(now_ms=t_close)
    assert len(exch.closed) == 0

    tr = list_all_trades(db_path)[0]
    assert tr["mode"] == "POS_DRY_RUN"
    assert tr["side"] == "LONG"
    assert tr["status"] == "CLOSED"
    assert tr["open_order_id"] is None
    assert tr["close_order_id"] is None


def test_dashboard_eth_pulse_and_h3b_live_summaries(tmp_path: Path) -> None:
    from eth_pulse_live.storage import open_db as open_eth_db, record_order, save_hourly_run, set_state
    from funding_snipe_monitor.dashboard import (
        load_eth_pulse_live_summary,
        load_h3b_mr_live_summary,
    )
    from h3b_mr_live.storage import ManagedPosition, Storage as H3bStorage

    # 1) ETH 1m 脉冲实盘摘要（含开平配对、剔除 DRY_RUN 单）
    eth_db = tmp_path / "eth_pulse.sqlite3"
    open_eth_db(eth_db).close()
    record_order(
        {
            "cutoff_utc": "2026-12-20T01:00:00+00:00",
            "mode": "DRY_RUN",
            "client_order_id": "dry-1",
            "action": "平多",
            "side": "SELL",
            "quantity": "1.0",
            "price": 2000.0,
            "fee": 1.0,
            "realized_pnl": 999.0,
            "reason": "模拟单不应计入实盘",
            "status": "FILLED",
            "created_at": "2026-12-20T01:00:12+00:00",
        },
        eth_db,
    )
    record_order(
        {
            "cutoff_utc": "2026-12-21T01:00:00+00:00",
            "mode": "LIVE",
            "client_order_id": "ep-open-1",
            "exchange_order_id": "1001",
            "action": "开多",
            "side": "BUY",
            "quantity": "1.0",
            "price": 1500.0,
            "fee": 0.75,
            "realized_pnl": None,
            "reason": "两根强反弹",
            "status": "FILLED",
            "created_at": "2026-12-21T01:00:12+00:00",
        },
        eth_db,
    )
    record_order(
        {
            "cutoff_utc": "2026-12-21T05:00:00+00:00",
            "mode": "LIVE",
            "client_order_id": "ep-close-1",
            "exchange_order_id": "1002",
            "action": "平多",
            "side": "SELL",
            "quantity": "1.0",
            "price": 1550.0,
            "fee": 0.775,
            "realized_pnl": 48.475,
            "reason": "趋势止盈",
            "status": "FILLED",
            "created_at": "2026-12-21T05:00:12+00:00",
        },
        eth_db,
    )
    save_hourly_run(
        {
            "cutoff_utc": "2026-12-21T06:00:00+00:00",
            "mode": "LIVE",
            "evaluated_at": "2026-12-21T06:00:12+00:00",
            "close_price": 1560.0,
            "daily_direction": "整体向上",
            "max_1m_body_pct": 0.25,
            "max_1m_range_pct": 0.40,
            "has_pulse": False,
            "action": "HOLD_FLAT",
            "filter_note": "无信号",
            "decision": {},
        },
        eth_db,
    )
    set_state("active_position_LIVE", None, eth_db)

    ep = load_eth_pulse_live_summary(eth_db)
    assert ep is not None
    assert ep["closed_count"] == 1
    assert ep["wins"] == 1
    assert abs(ep["realized_pnl_usd"] - 48.475) < 1e-6
    assert abs(ep["total_fee_usd"] - 1.525) < 1e-6
    assert len(ep["round_trips"]) == 1
    assert ep["round_trips"][0]["open_reason"] == "两根强反弹"
    assert abs(ep["round_trips"][0]["hold_hours"] - 4.0) < 1e-4

    # 2) H3b 4h 均值回归实盘摘要（含在持参考浮盈 + 已平仓净利）
    h3b_db = tmp_path / "h3b_mr.sqlite3"
    st = H3bStorage(h3b_db)
    open_pos = ManagedPosition(
        symbol="SOLUSDT",
        side="SHORT",
        quantity="10",
        entry_price=100.0,
        notional_usd=1000.0,
        sl_pct=0.05,
        sl_price=105.0,
        tp_price=92.0,
        opened_at_ms=1_800_000_000_000,
        deadline_ms=1_800_259_200_000,
        tp_order_id="tp1",
        sl_order_id="sl1",
        mode="LIVE",
    )
    st.save_open_position(open_pos)
    st.log_eval(1_800_014_400_000, "SOLUSDT", 96.0, 102.0, 95.0, 1.2, 2.0, "HOLD", "持仓观察")
    closed_pos = ManagedPosition(
        symbol="BTCUSDT",
        side="LONG",
        quantity="0.01",
        entry_price=50000.0,
        notional_usd=500.0,
        sl_pct=0.03,
        sl_price=48500.0,
        tp_price=52000.0,
        opened_at_ms=1_799_000_000_000,
        deadline_ms=1_799_259_200_000,
        mode="LIVE",
    )
    st.save_open_position(closed_pos)
    st.close_position_record(closed_pos, exit_price=51500.0, pnl_usd=14.65, reason="tp", closed_at_ms=1_799_050_000_000)
    st.set_kv("active_pool", {"symbols": ["BTCUSDT", "SOLUSDT"], "updated_at": "2026-12-21T00:00:00+00:00"})

    h3 = load_h3b_mr_live_summary(h3b_db)
    assert h3 is not None
    assert h3["open_count"] == 1
    assert h3["closed_count"] == 1
    assert abs(h3["realized_pnl_usd"] - 14.65) < 1e-6
    # SOLUSDT 空单 10 个 @ 100，最新参考价 96 -> 浮盈 +40 U
    assert abs(h3["est_unreal_pnl_usd"] - 40.0) < 1e-6
    assert h3["active_pool"]["symbols"] == ["BTCUSDT", "SOLUSDT"]


def test_load_h3b_mr_live_summary_legacy_db_without_kv_state(tmp_path: Path) -> None:
    """兼容旧版 H3b SQLite（无 kv_state 表）时不应报错，active_pool 返回 None。"""
    import sqlite3
    from funding_snipe_monitor.dashboard import load_h3b_mr_live_summary
    from h3b_mr_live.storage import Storage as H3bStorage

    h3b_db = tmp_path / "legacy_h3b.sqlite3"
    H3bStorage(h3b_db)
    with sqlite3.connect(h3b_db) as conn:
        conn.execute("DROP TABLE kv_state")

    h3 = load_h3b_mr_live_summary(h3b_db)
    assert h3 is not None
    assert h3["active_pool"] is None
    assert h3["open_count"] == 0
    assert h3["closed_count"] == 0


def test_load_spot_vhb_live_summary(tmp_path: Path) -> None:
    """验证监控面板能正确汇总 spot_vhb_live 持仓、收益与清仓并账流水。"""
    import json
    from funding_snipe_monitor.dashboard import load_spot_vhb_live_summary
    from spot_vhb_live.storage import StateStore
    from spot_vhb_live.strategy import initialize

    db = tmp_path / "spot_vhb.sqlite3"
    store = StateStore(db)
    eth_st = initialize("1.0", "2000", "1500", 1_790_000_000_000)
    eth_st["cash"] = "150"
    eth_st["realizedProfit"] = "-50"
    eth_st["totalContributed"] = "2200"
    store.save("honey", "ETH", eth_st, "opening_mark")

    sol_st = initialize("20", "100", "1500", 1_790_000_000_000)
    sol_st["cash"] = "90"
    sol_st["realizedProfit"] = "-300"
    sol_st["totalContributed"] = "2390"
    store.save("honey", "SOL", sol_st)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO executions(account, coin, order_id) VALUES('honey', 'BNB', '999')"
        )
        conn.execute(
            "INSERT INTO events(account, coin, kind, payload) VALUES('honey', 'SOL', 'absorb_retired_loss', ?)",
            (json.dumps({"sourceCoin": "BNB", "transferredRealizedProfit": "-243.58"}),),
        )

    sv = load_spot_vhb_live_summary(db, live_prices={"ETHUSDT": 1600.0, "SOLUSDT": 60.0})
    assert sv is not None
    assert sv["account"] == "honey"
    assert sv["open_count"] == 2
    assert sv["closed_count"] == 1
    assert abs(sv["realized_pnl_usd"] - (-350.0)) < 1e-6
    assert abs(sv["est_unreal_pnl_usd"] - (-1200.0)) < 1e-6
    assert abs(sv["total_pnl_usd"] - (-1550.0)) < 1e-6
    assert abs(sv["total_cash_usd"] - 240.0) < 1e-6
    assert any(ev["kind"] == "absorb_retired_loss" for ev in sv["trade_events"])
