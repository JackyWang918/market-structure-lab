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
    from h3b_mr_live.config import CLOSE_DELAY, DEFAULT_EXCLUDE_SYMBOLS, DEFAULT_MIN_AVAIL_USDT
    import h3b_mr_live.exchange as h3b_ex

    assert CLOSE_DELAY == timedelta(seconds=30)
    assert "ZECUSDT" not in DEFAULT_EXCLUDE_SYMBOLS
    assert DEFAULT_MIN_AVAIL_USDT == 150.0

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


def test_engine_z_priority_and_max_per_side(tmp_path: Path) -> None:
    # 3 simultaneous LONG signals with different |Z| (ZEC deepest > SOL > BTC) + 1 SHORT signal (DOGE)
    # With max_slots=6 and max_per_side=2: ZEC & SOL open LONG, BTC is SKIP_MAX_PER_SIDE, DOGE opens SHORT!
    base_up = [100.0 + i * 0.5 for i in range(80)] + [140.0 + (i % 2) * 1.0 for i in range(19)]
    bars_btc = _make_bars(base_up + [138.0], spread=0.012)   # mild dip -> smaller |Z| (~2.5)
    bars_sol = _make_bars(base_up + [136.0], spread=0.012)   # deeper dip -> medium |Z| (~3.4)
    bars_zec = _make_bars(base_up + [133.5], spread=0.012)   # deepest dip -> largest |Z| (~3.9)

    base_dn = [200.0 - i * 1.0 for i in range(80)] + [120.0] * 19
    bars_doge = _make_bars(base_dn + [130.0], spread=0.015)  # SHORT signal

    client = _FakeClient(
        {"BTCUSDT": bars_btc, "SOLUSDT": bars_sol, "ZECUSDT": bars_zec, "DOGEUSDT": bars_doge},
        {"BTCUSDT": 135.5, "SOLUSDT": 134.5, "ZECUSDT": 133.0, "DOGEUSDT": 130.0},
    )
    storage = Storage(tmp_path / "test_z_side.sqlite3")
    cfg = RuntimeConfig(
        mode="DRY_RUN",
        symbols=("BTCUSDT", "SOLUSDT", "ZECUSDT", "DOGEUSDT"),
        risk_usd=15.0,
        max_notional_usd=600.0,
        max_slots=6,
        max_per_side=2,
    )
    engine = H3bEngine(cfg, storage=storage, client=client)

    res = engine.evaluate_once()
    actions = {r["symbol"]: r["action"] for r in res}
    assert actions["ZECUSDT"] == "DRY_OPEN_LONG"
    assert actions["SOLUSDT"] == "DRY_OPEN_LONG"
    assert actions["BTCUSDT"] == "SKIP_MAX_PER_SIDE"
    assert actions["DOGEUSDT"] == "DRY_OPEN_SHORT"
    assert len(storage.list_open_positions()) == 3


def test_dynamic_pool_refresh_cache_and_fallback(tmp_path: Path) -> None:
    prices = [100.0 + i * 0.5 for i in range(80)] + [140.0] * 20  # no signal
    bars = _make_bars(prices, spread=0.01)

    class _DynClient(_FakeClient):
        def __init__(self) -> None:
            super().__init__(
                {"BTCUSDT": bars, "SOLUSDT": bars, "SUIUSDT": bars},
                {"BTCUSDT": 140.0, "SOLUSDT": 140.0, "SUIUSDT": 140.0},
            )
            self.fetch_calls = 0
            self.should_fail = False

        def fetch_dynamic_top_symbols(self, *, top_n, min_daily_vol_usd, min_listing_days, exclude_symbols):
            self.fetch_calls += 1
            if self.should_fail:
                raise RuntimeError("api down")
            return [("BTCUSDT", 5e9), ("SOLUSDT", 2e9), ("SUIUSDT", 3e8)][:top_n]

    storage = Storage(tmp_path / "test_dyn.sqlite3")
    client = _DynClient()
    cfg = RuntimeConfig(
        mode="DRY_RUN",
        symbols=("BTCUSDT",),
        dynamic_top_n=3,
        min_daily_vol_usd=100_000_000.0,
        max_slots=6,
        max_per_side=3,
    )
    engine = H3bEngine(cfg, storage=storage, client=client)

    syms = engine.resolve_active_symbols()
    assert syms == ("BTCUSDT", "SOLUSDT", "SUIUSDT")
    assert client.fetch_calls == 1

    # Second call uses in-memory cache
    assert engine.resolve_active_symbols() == ("BTCUSDT", "SOLUSDT", "SUIUSDT")
    assert client.fetch_calls == 1

    # Fresh engine instance reuses SQLite persisted active_pool within TTL
    engine2 = H3bEngine(cfg, storage=storage, client=client)
    assert engine2.resolve_active_symbols() == ("BTCUSDT", "SOLUSDT", "SUIUSDT")
    assert client.fetch_calls == 1

    stats = storage.summary_stats()
    assert stats["active_pool"]["symbols"] == ["BTCUSDT", "SOLUSDT", "SUIUSDT"]

    # Forced refresh failure gracefully keeps previous pool
    client.should_fail = True
    assert engine2.resolve_active_symbols(force_refresh=True) == ("BTCUSDT", "SOLUSDT", "SUIUSDT")
    assert client.fetch_calls == 2


def test_live_open_reapplies_symbol_settings_and_enforces_min_avail_usdt(tmp_path: Path) -> None:
    prices = [100.0 + i * 0.5 for i in range(80)] + [140.0] * 19 + [135.0]
    bars = _make_bars(prices, spread=0.012)

    class _LiveFakeClient(_FakeClient):
        def __init__(self, avail_usdt: float) -> None:
            super().__init__({"SOLUSDT": bars}, {"SOLUSDT": 135.0})
            self.avail_usdt = avail_usdt
            self.settings_calls: list[tuple[str, str, int]] = []
            self.market_orders: list[dict] = []

        def get_exchange_position(self, symbol: str):
            return None

        def get_available_balance(self, asset: str = "USDT") -> float:
            return self.avail_usdt

        def ensure_symbol_settings(self, symbol: str, margin_type: str, leverage: int) -> None:
            self.settings_calls.append((symbol, margin_type, leverage))

        def place_market_order(self, **kwargs) -> dict:
            self.market_orders.append(kwargs)
            return {"order_id": "m1", "avg_price": 135.0, "executed_qty": kwargs["quantity"]}

        def place_tp_limit_order(self, **kwargs) -> dict:
            return {"order_id": "tp1", "tp_price": kwargs["tp_price"]}

        def place_sl_stop_market(self, **kwargs) -> dict:
            return {"order_id": "sl1", "stop_price": kwargs["stop_price"]}

    storage = Storage(tmp_path / "test_h3b_live_guard.sqlite3")
    cfg = RuntimeConfig(
        mode="LIVE",
        symbols=("SOLUSDT",),
        risk_usd=15.0,
        max_notional_usd=600.0,
        max_slots=6,
        leverage=10,
        margin_type="CROSSED",
        min_avail_usdt=120.0,
    )

    # Case 1: Available balance too low after margin deduction -> skipped before touching symbol settings or placing orders
    low_client = _LiveFakeClient(avail_usdt=150.0)
    engine = H3bEngine(cfg, storage=storage, client=low_client)
    action, note = engine._open_position(
        "SOLUSDT", "LONG", Decimal("4.44"), 135.0, 599.4, 0.025, 131.6, 140.0, "sig"
    )
    assert action == "SKIP_LOW_AVAIL"
    assert "安全垫" in note
    assert low_client.settings_calls == []
    assert low_client.market_orders == []

    # Case 2: Sufficient balance -> opens and calls ensure_symbol_settings EVERY time (no stale in-memory cache)
    ok_client = _LiveFakeClient(avail_usdt=300.0)
    engine2 = H3bEngine(cfg, storage=storage, client=ok_client)
    action1, _ = engine2._open_position(
        "SOLUSDT", "LONG", Decimal("2.0"), 135.0, 270.0, 0.025, 131.6, 140.0, "sig1"
    )
    assert action1 == "LIVE_OPEN_LONG"
    assert ok_client.settings_calls == [("SOLUSDT", "CROSSED", 10)]

    # Simulate position closed later (e.g. funding_snipe switched SOLUSDT to ISOLATED 5x in between)
    pos = storage.get_open_position("SOLUSDT")
    assert pos is not None
    storage.close_position_record(pos, 140.0, 9.0, "tp", int(time.time() * 1000))

    action2, _ = engine2._open_position(
        "SOLUSDT", "LONG", Decimal("2.0"), 135.0, 270.0, 0.025, 131.6, 140.0, "sig2"
    )
    assert action2 == "LIVE_OPEN_LONG"
    assert ok_client.settings_calls == [("SOLUSDT", "CROSSED", 10), ("SOLUSDT", "CROSSED", 10)]


def test_h3b_signed_handles_string_algo_code(monkeypatch) -> None:
    from h3b_mr_live.exchange import BinanceFuturesClient

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict:
            return self._payload

    client = BinanceFuturesClient(api_key="k", api_secret="s")
    # 币安 DELETE /fapi/v1/algoOrder 成功时可能返回字符串 "200"
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: _FakeResp(200, {"code": "200", "msg": "success"}))
    assert client.cancel_order(symbol="EDENUSDT", order_id="4000001", algo=True) is True

    # 币安返回字符串错误码 "-2011"（订单不存在）时安全返回 False 而不是 TypeError
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: _FakeResp(400, {"code": "-2011", "msg": "Unknown order"}))
    assert client.cancel_order(symbol="EDENUSDT", order_id="4000001", algo=True) is False

