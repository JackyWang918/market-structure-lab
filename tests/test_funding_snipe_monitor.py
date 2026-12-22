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
