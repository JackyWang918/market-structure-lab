"""H3b 4h 顺势回调均值回归实盘模块单元测试。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import time

from h3b_mr_live.config import RuntimeConfig
from h3b_mr_live.engine import H3bEngine
from h3b_mr_live.storage import ManagedPosition, Storage
from h3b_mr_live.strategy import Bar4h, SymbolFilter, compute_order_quantity, evaluate_4h_bars, round_price


def _make_bars(prices: list[float], spread: float = 0.01) -> list[Bar4h]:
    step = 4 * 3_600_000
    base = 1_700_000_000_000
    bars: list[Bar4h] = []
    for i, p in enumerate(prices):
        bars.append(
            Bar4h(
                open_time_ms=base + i * step,
                close_time_ms=base + (i + 1) * step - 1,
                open=p,
                high=p * (1.0 + spread),
                low=p * (1.0 - spread),
                close=p,
                volume=1000.0,
            )
        )
    return bars


def test_long_signal_in_uptrend() -> None:
    # Steady uptrend from 100 -> 140, then sharp dip to 135 (still > EMA60 ~132.5, Z <= -1.8)
    prices = [100.0 + i * 0.5 for i in range(80)]
    prices.extend([140.0] * 19)
    prices.append(135.0)
    ev = evaluate_4h_bars("BTCUSDT", _make_bars(prices, spread=0.012))
    assert ev.side == "LONG"
    assert ev.close > ev.ema60
    assert ev.z_score <= -1.8
    assert ev.tp_price is not None and ev.tp_price > ev.close
    assert ev.sl_price is not None and ev.sl_price < ev.close
    assert ev.sl_pct is not None and 0.02 <= ev.sl_pct <= 0.08


def test_short_signal_in_downtrend() -> None:
    # Steady downtrend from 200 -> 120, then sharp rip to 130 (still < EMA60, Z >= +1.8)
    prices = [200.0 - i * 1.0 for i in range(80)]
    prices.extend([120.0] * 19)
    prices.append(130.0)
    ev = evaluate_4h_bars("SOLUSDT", _make_bars(prices, spread=0.015))
    assert ev.side == "SHORT"
    assert ev.close < ev.ema60
    assert ev.z_score >= 1.8
    assert ev.tp_price is not None and ev.tp_price < ev.close
    assert ev.sl_price is not None and ev.sl_price > ev.close


def test_counter_trend_dip_is_filtered() -> None:
    # Downtrend 200 -> 120, then crash to 110 (Z <= -1.8, but close < EMA60 -> MUST NOT LONG)
    prices = [200.0 - i * 1.0 for i in range(80)]
    prices.extend([120.0] * 19)
    prices.append(110.0)
    ev = evaluate_4h_bars("BTCUSDT", _make_bars(prices, spread=0.01))
    assert ev.side is None
    assert ev.z_score <= -1.8


def test_quantity_sizing_and_min_notional() -> None:
    btc_filt = SymbolFilter(step_size=Decimal("0.001"), tick_size=Decimal("0.1"), min_notional=100.0, min_qty=Decimal("0.001"))
    # R=10U, sl=2.5% -> raw notional 400U -> at 80,000U = 0.005 BTC
    qty, notional, note = compute_order_quantity(80000.0, 0.025, 10.0, 400.0, btc_filt)
    assert note == "OK"
    assert qty == Decimal("0.005")
    assert notional == 400.0

    # Risk=4.5U, sl=5% -> raw 90U -> 0.001 BTC = 80U < 100U min_notional -> rejected cleanly
    qty2, _, note2 = compute_order_quantity(80000.0, 0.05, 4.5, 400.0, btc_filt)
    assert qty2 is None
    assert "最小额" in note2

    assert round_price(123.456, Decimal("0.01")) == Decimal("123.45")


class _FakeClient:
    def __init__(self, bars_map: dict[str, list[Bar4h]], prices: dict[str, float]) -> None:
        self.bars_map = bars_map
        self.prices = prices
        self.filt = SymbolFilter(step_size=Decimal("0.01"), tick_size=Decimal("0.01"), min_notional=5.0)

    def fetch_closed_4h_bars(self, symbol: str) -> list[Bar4h]:
        return self.bars_map[symbol]

    def fetch_latest_price(self, symbol: str) -> float:
        return self.prices[symbol]

    def get_symbol_filter(self, symbol: str) -> SymbolFilter:
        return self.filt


def test_engine_max_slots_priority_and_dry_run_lifecycle(tmp_path: Path) -> None:
    # Build 3 simultaneous LONG signals; max_slots=2 -> BTC and SOL open, ZEC skipped
    prices = [100.0 + i * 0.5 for i in range(80)] + [140.0] * 19 + [135.0]
    bars = _make_bars(prices, spread=0.012)
    client = _FakeClient(
        {"BTCUSDT": bars, "SOLUSDT": bars, "ZECUSDT": bars},
        {"BTCUSDT": 135.0, "SOLUSDT": 135.0, "ZECUSDT": 135.0},
    )
    storage = Storage(tmp_path / "test_h3b.sqlite3")
    cfg = RuntimeConfig(mode="DRY_RUN", symbols=("BTCUSDT", "SOLUSDT", "ZECUSDT"), risk_usd=10.0, max_notional_usd=400.0, max_slots=2)
    engine = H3bEngine(cfg, storage=storage, client=client)

    res = engine.evaluate_once()
    actions = {r["symbol"]: r["action"] for r in res}
    assert actions == {"BTCUSDT": "DRY_OPEN_LONG", "SOLUSDT": "DRY_OPEN_LONG", "ZECUSDT": "SKIP_MAX_SLOTS"}
    assert len(storage.list_open_positions()) == 2

    # Price rebounds to MA20 -> BTC takes profit; SOL hits SL
    btc_pos = storage.get_open_position("BTCUSDT")
    sol_pos = storage.get_open_position("SOLUSDT")
    assert btc_pos is not None and sol_pos is not None
    client.prices["BTCUSDT"] = btc_pos.tp_price + 1.0
    client.prices["SOLUSDT"] = sol_pos.sl_price - 1.0

    engine.reconcile_positions()
    assert len(storage.list_open_positions()) == 0
    stats = storage.summary_stats()
    assert stats["closed_count"] == 2
    assert stats["win_rate"] == 0.5


def test_h3b_signed_get_retries_and_close_delay_staggered(monkeypatch) -> None:
    from datetime import timedelta
    import pytest
    import requests
    from h3b_mr_live.config import CLOSE_DELAY
    import h3b_mr_live.exchange as h3b_ex

    assert CLOSE_DELAY == timedelta(seconds=25)

    client = h3b_ex.BinanceFuturesClient("k", "s")
    monkeypatch.setattr(h3b_ex.time, "sleep", lambda _s: None)

    class _FakeResp:
        def __init__(self, status_code: int = 200, payload=None) -> None:
            self.status_code = status_code
            self._payload = payload if payload is not None else []

        def json(self):
            return self._payload

    calls = {"GET": 0, "POST": 0}

    def fake_request(method, url, timeout=None):
        calls[method] += 1
        if method == "GET" and calls["GET"] == 1:
            raise requests.ReadTimeout("read timeout=12")
        if method == "POST":
            raise requests.ReadTimeout("read timeout=12")
        return _FakeResp(200, [{"symbol": "BTCUSDT", "positionAmt": "0"}])

    monkeypatch.setattr(client.session, "request", fake_request)
    res = client._signed("/fapi/v3/positionRisk", "GET", symbol="BTCUSDT")
    assert calls["GET"] == 2
    assert isinstance(res, list) and len(res) == 1

    with pytest.raises(h3b_ex.ExchangeApiError, match="网络异常"):
        client._signed("/fapi/v1/order", "POST", symbol="BTCUSDT")
    assert calls["POST"] == 1
