"""donchian_short_live 单元测试：覆盖破位信号、移动止损、防拥挤选币、持久化及整点调度。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from donchian_short_live.config import load_config
from donchian_short_live.engine import current_funding_slot, current_hour_key, is_hourly_scan_due
from donchian_short_live.storage import (
    OpenPosition,
    close_position_and_record,
    get_realized_summary,
    load_open_positions,
    record_scan_log,
    upsert_open_position,
)
from donchian_short_live.strategy import (
    Bar1h,
    ShortSignal,
    calc_short_unrealized_pnl,
    compute_atr14,
    compute_ema,
    compute_initial_short_stop,
    evaluate_short_signal,
    is_short_stop_hit,
    select_entries,
    update_short_trailing_stop,
)


def _make_1h_bars(
    n: int = 60,
    *,
    base_price: float = 100.0,
    last_close: float = 94.0,
    last_qvol: float = 2000.0,
    last_tbr: float = 0.35,
) -> list[Bar1h]:
    bars: list[Bar1h] = []
    t0 = 1_700_000_000_000
    for i in range(n - 1):
        bars.append(
            Bar1h(
                open_time_ms=t0 + i * 3_600_000,
                close_time_ms=t0 + (i + 1) * 3_600_000 - 1,
                open=base_price,
                high=base_price + 1.0,
                low=base_price - 1.0,
                close=base_price,
                quote_volume=1000.0,
                taker_buy_quote_volume=500.0,
            )
        )
    bars.append(
        Bar1h(
            open_time_ms=t0 + (n - 1) * 3_600_000,
            close_time_ms=t0 + n * 3_600_000 - 1,
            open=base_price,
            high=base_price,
            low=last_close - 0.5,
            close=last_close,
            quote_volume=last_qvol,
            taker_buy_quote_volume=last_qvol * last_tbr,
        )
    )
    return bars


def _bearish_4h_closes(n: int = 80) -> list[float]:
    return [120.0 - i * 0.3 for i in range(n)]


def _bullish_4h_closes(n: int = 80) -> list[float]:
    return [80.0 + i * 0.3 for i in range(n)]


def test_ema_and_atr14_basic() -> None:
    vals = [100.0] * 60
    assert compute_ema(vals, 60) == pytest.approx(100.0)
    assert compute_ema(vals[:30], 60) is None

    bars = _make_1h_bars(30, base_price=100.0, last_close=100.0)
    # 前 13 根 TR=2.0，最后一根 high=100, low=99.5, prev_close=100 -> TR=0.5
    atr = compute_atr14(bars, period=14)
    assert atr is not None
    assert atr == pytest.approx((13 * 2.0 + 0.5) / 14.0)


def test_evaluate_short_signal_all_conditions() -> None:
    bars = _make_1h_bars(60, base_price=100.0, last_close=95.0, last_qvol=1800.0, last_tbr=0.40)
    bear_4h = _bearish_4h_closes()

    sig = evaluate_short_signal(
        symbol="DOGEUSDT",
        vol_rank=5,
        closed_1h=bars,
        closed_4h_closes=bear_4h,
        donchian_len=48,
        vol_mult=1.5,
        tbr_max_short=0.44,
    )
    assert sig is not None
    assert sig.symbol == "DOGEUSDT"
    assert sig.donchian_low == pytest.approx(99.0)
    assert sig.vol_ratio == pytest.approx(1.8)
    assert sig.tbr == pytest.approx(0.40)

    # 1. 4h 多头趋势必须拦截
    assert evaluate_short_signal(
        symbol="DOGEUSDT", vol_rank=5, closed_1h=bars, closed_4h_closes=_bullish_4h_closes()
    ) is None

    # 2. 未跌破 48h 最低价 (99.0) 必须拦截
    no_break = _make_1h_bars(60, base_price=100.0, last_close=99.2, last_qvol=1800.0, last_tbr=0.40)
    assert evaluate_short_signal(
        symbol="DOGEUSDT", vol_rank=5, closed_1h=no_break, closed_4h_closes=bear_4h
    ) is None

    # 3. 放量不足 (< 1.5x) 必须拦截
    low_vol = _make_1h_bars(60, base_price=100.0, last_close=95.0, last_qvol=1200.0, last_tbr=0.40)
    assert evaluate_short_signal(
        symbol="DOGEUSDT", vol_rank=5, closed_1h=low_vol, closed_4h_closes=bear_4h
    ) is None

    # 4. 主动卖盘不够 (TBR > 44%) 必须拦截
    weak_sell = _make_1h_bars(60, base_price=100.0, last_close=95.0, last_qvol=1800.0, last_tbr=0.48)
    assert evaluate_short_signal(
        symbol="DOGEUSDT", vol_rank=5, closed_1h=weak_sell, closed_4h_closes=bear_4h
    ) is None


def test_trailing_stop_monotonic_and_hit() -> None:
    init_sl = compute_initial_short_stop(entry_price=100.0, atr14=2.0, sl_atr=2.0)
    assert init_sl == pytest.approx(104.0)

    # 价格跌到 96 -> 候选止损 96 + 4.5*2 = 105 > 104，不能上移，维持 104
    sl1, low1 = update_short_trailing_stop(
        current_stop=init_sl, lowest_price=100.0, new_low=96.0, atr14=2.0, trail_atr=4.5
    )
    assert sl1 == pytest.approx(104.0)
    assert low1 == pytest.approx(96.0)

    # 价格深跌到 88 -> 候选止损 88 + 9 = 97 < 104，成功下移锁定利润
    sl2, low2 = update_short_trailing_stop(
        current_stop=sl1, lowest_price=low1, new_low=88.0, atr14=2.0, trail_atr=4.5
    )
    assert sl2 == pytest.approx(97.0)
    assert low2 == pytest.approx(88.0)

    # 价格反弹到 95 -> 最低价不变、止损绝不回松
    sl3, low3 = update_short_trailing_stop(
        current_stop=sl2, lowest_price=low2, new_low=95.0, atr14=2.0, trail_atr=4.5
    )
    assert sl3 == pytest.approx(97.0)
    assert low3 == pytest.approx(88.0)

    assert not is_short_stop_hit(96.9, sl3)
    assert is_short_stop_hit(97.0, sl3)
    assert calc_short_unrealized_pnl(100.0, 90.0, 2.0) == pytest.approx(20.0)


def test_select_entries_crowding_and_slot_caps() -> None:
    def _sig(sym: str, vr: float) -> ShortSignal:
        return ShortSignal(sym, 1, 0, 10.0, 10.5, 0.3, vr, 0.35, 11.0, 10.0)

    sigs = [_sig("AUSDT", 1.7), _sig("BUSDT", 3.2), _sig("CUSDT", 2.4), _sig("DUSDT", 2.9)]
    # 已持仓 B，总槽位 3（剩 2 槽），单小时最多开 2 币 -> 按放量降序选 D、C
    chosen = select_entries(sigs, active_symbols={"BUSDT"}, max_slots=3, same_bar_max_entries=2)
    assert [s.symbol for s in chosen] == ["DUSDT", "CUSDT"]

    # 单小时防拥挤限 1 币
    chosen1 = select_entries(sigs, active_symbols=set(), max_slots=3, same_bar_max_entries=1)
    assert [s.symbol for s in chosen1] == ["BUSDT"]


def test_storage_roundtrip_and_pnl(tmp_path: Path) -> None:
    db = tmp_path / "donchian.sqlite3"
    pos = OpenPosition(
        symbol="XRPUSDT",
        entry_price=2.0,
        stop_price=2.1,
        initial_stop_price=2.1,
        lowest_price=2.0,
        atr14=0.05,
        notional_usd=200.0,
        qty=100.0,
        leverage=5,
        margin_usd=40.0,
        opened_at="2026-12-25T01:00:00+00:00",
        opened_bar_ms=1_700_000_000_000,
        entry_vol_rank=2,
        entry_vol_ratio=2.1,
        entry_tbr=0.38,
        funding_pnl_usd=0.15,
        last_mark_price=1.9,
        unrealized_pnl_usd=10.0,
    )
    upsert_open_position(pos, path=db)
    loaded = load_open_positions(path=db)
    assert "XRPUSDT" in loaded
    assert loaded["XRPUSDT"].qty == pytest.approx(100.0)

    # 平仓在 1.80 -> 毛利 +20.0 + 资费 0.15 - 手续费 (2.0+1.8)*100*0.0005=0.19 = +19.96
    net = close_position_and_record(
        loaded["XRPUSDT"],
        exit_price=1.80,
        closed_at="2026-12-25T10:00:00+00:00",
        hold_hours=9.0,
        taker_fee_rate=0.0005,
        reason="TRAIL_STOP",
        path=db,
    )
    assert net == pytest.approx(19.96)
    assert load_open_positions(path=db) == {}

    real = get_realized_summary(path=db)
    assert real["count"] == 1.0
    assert real["wins"] == 1.0
    assert real["net"] == pytest.approx(19.96)

    record_scan_log(
        run_at="2026-12-25T10:00:35+00:00",
        hour_key="2026-12-25T10:00Z",
        pool_size=30,
        vol_gate_allow=True,
        vol_gate_source="deribit_dvol",
        vol_gate_reason="ok",
        dvol=55.0,
        rv7=48.0,
        signals_found=1,
        opened_count=0,
        closed_count=1,
        open_count=0,
        opened_detail="",
        closed_detail="XRPUSDT(TRAIL_STOP,+19.96U)",
        signal_detail="",
        realized_pnl_usd=19.96,
        unrealized_pnl_usd=0.0,
        equity_usd=1019.96,
        path=db,
    )


def test_schedule_helpers() -> None:
    dt_early = datetime(2026, 12, 25, 9, 0, 20, tzinfo=UTC)
    due, hk = is_hourly_scan_due(dt_early, "2026-12-25T08:00Z")
    assert hk == "2026-12-25T09:00Z"
    assert due is False

    dt_ready = datetime(2026, 12, 25, 9, 0, 40, tzinfo=UTC)
    due2, hk2 = is_hourly_scan_due(dt_ready, "2026-12-25T08:00Z")
    assert due2 is True
    assert hk2 == current_hour_key(dt_ready)

    due3, _ = is_hourly_scan_due(dt_ready, "2026-12-25T09:00Z")
    assert due3 is False
    assert current_funding_slot(dt_ready) == "2026-12-25T08Z"


def test_default_config_expanded_slots_and_capital(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "DONCHIAN_MODE",
        "DONCHIAN_INITIAL_CAPITAL_USD",
        "DONCHIAN_SLOT_NOTIONAL_USD",
        "DONCHIAN_MAX_SLOTS",
        "DONCHIAN_SAME_BAR_MAX_ENTRIES",
        "DONCHIAN_EXCLUDE_SYMBOLS",
    ):
        monkeypatch.delenv(key, raising=False)
    cfg = load_config(env_path=tmp_path / "missing.env")
    assert cfg.mode == "DRY_RUN"
    assert cfg.initial_capital_usd == pytest.approx(5000.0)
    assert cfg.slot_notional_usd == pytest.approx(200.0)
    assert cfg.max_slots == 20
    assert cfg.same_bar_max_entries == 20
    assert "BTCUSDT" in cfg.exclude_symbols


def test_live_config_reads_honey_keys_and_unlocks_top30(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "DONCHIAN_MODE",
        "DONCHIAN_BINANCE_API_KEY",
        "DONCHIAN_BINANCE_API_SECRET",
        "HONEY_BINANCE_API_KEY",
        "HONEY_BINANCE_API_SECRET",
        "DONCHIAN_EXCLUDE_SYMBOLS",
        "DONCHIAN_LEVERAGE",
        "DONCHIAN_MAX_SLOTS",
        "DONCHIAN_SLOT_NOTIONAL_USD",
    ):
        monkeypatch.delenv(key, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DONCHIAN_MODE=LIVE\n"
        "HONEY_BINANCE_API_KEY=test_k\n"
        "HONEY_BINANCE_API_SECRET=test_s\n"
        "DONCHIAN_LEVERAGE=10\n"
        "DONCHIAN_MAX_SLOTS=10\n"
        "DONCHIAN_SLOT_NOTIONAL_USD=100\n",
        encoding="utf-8",
    )
    cfg = load_config(env_path=env_file)
    assert cfg.mode == "LIVE"
    assert cfg.binance_api_key == "test_k"
    assert cfg.binance_api_secret == "test_s"
    assert cfg.target_leverage == 10
    assert cfg.max_slots == 10
    assert cfg.slot_notional_usd == pytest.approx(100.0)
    assert cfg.margin_type == "CROSSED"
    # LIVE 独立子账户解锁完整 Top 30（不再排除 BTC/ETH/SOL/ZEC，仅排除稳定币/商品）
    assert "BTCUSDT" not in cfg.exclude_symbols
    assert "ETHUSDT" not in cfg.exclude_symbols
    assert "USDCUSDT" in cfg.exclude_symbols


def test_live_reconcile_trailing_stop_and_external_stop_close(tmp_path: Path) -> None:
    from decimal import Decimal
    from donchian_short_live.config import RuntimeConfig
    from donchian_short_live.engine import _reconcile_live_positions
    from donchian_short_live.exchange import round_price_tick, round_qty_down

    assert round_qty_down(12.3456, Decimal("0.1")) == Decimal("12.3")
    assert round_price_tick(1.23456, Decimal("0.001")) == Decimal("1.235")

    db = tmp_path / "live.sqlite3"
    cfg = RuntimeConfig(mode="LIVE", db_path=db, trail_atr=3.5, trail_modify_min_pct=0.002)

    pos = OpenPosition(
        symbol="AVAXUSDT",
        entry_price=10.0,
        stop_price=10.4,
        initial_stop_price=10.4,
        lowest_price=10.0,
        atr14=0.2,
        notional_usd=100.0,
        qty=10.0,
        leverage=10,
        margin_usd=10.0,
        opened_at="2026-12-28T01:00:00+00:00",
        opened_bar_ms=1_798_419_600_000,
        entry_vol_rank=12,
        entry_vol_ratio=2.0,
        entry_tbr=0.38,
        sl_order_id="algo_old_1",
    )
    upsert_open_position(pos, path=db)

    class FakeClient:
        def __init__(self) -> None:
            self.ex_pos: dict[str, dict] = {
                "AVAXUSDT": {
                    "side": "SHORT",
                    "qty": Decimal("10"),
                    "entry_price": 10.0,
                    "mark_price": 9.0,
                    "unrealized_pnl": 10.0,
                }
            }
            self.placed_sl: list[float] = []
            self.cancelled: list[str] = []

        def get_all_short_positions(self) -> dict[str, dict]:
            return dict(self.ex_pos)

        def place_short_sl_stop_market(self, *, symbol: str, quantity: Decimal, stop_price: float, client_order_id: str) -> dict:
            self.placed_sl.append(stop_price)
            return {"order_id": "algo_new_2", "stop_price": round(stop_price, 4)}

        def cancel_algo_order(self, order_id: str | None) -> bool:
            if order_id:
                self.cancelled.append(order_id)
            return True

        def fetch_recent_buy_close_price(self, symbol: str, start_time_ms: int) -> float | None:
            return 9.71

    client = FakeClient()
    now_utc = datetime(2026, 12, 28, 4, 0, tzinfo=UTC)
    open_map = load_open_positions(path=db)

    # 1. 跌到 9.0 -> 移动止损下移至 9.0 + 3.5*0.2 = 9.7 < 10.4 -> 先挂新单再撤旧单
    closed1 = _reconcile_live_positions(
        cfg, client, open_map, {"AVAXUSDT": (9.0, 0.0)}, now_utc, now_utc.isoformat(), send_notify=False  # type: ignore[arg-type]
    )
    assert closed1 == []
    assert client.placed_sl == [pytest.approx(9.7)]
    assert client.cancelled == ["algo_old_1"]
    reloaded = load_open_positions(path=db)
    assert reloaded["AVAXUSDT"].sl_order_id == "algo_new_2"
    assert reloaded["AVAXUSDT"].stop_price == pytest.approx(9.7)

    # 2. 交易所止损触发，仓位归零 -> 记为 TRAIL_STOP 并按 userTrades 均价 9.71 结账
    client.ex_pos.clear()
    closed2 = _reconcile_live_positions(
        cfg, client, reloaded, {"AVAXUSDT": (9.72, 0.0)}, now_utc, now_utc.isoformat(), send_notify=False  # type: ignore[arg-type]
    )
    assert len(closed2) == 1
    assert "TRAIL_STOP" in closed2[0]
    assert load_open_positions(path=db) == {}
    real = get_realized_summary(path=db)
    assert real["count"] == 1.0
    assert real["wins"] == 1.0


def test_donchian_signed_handles_string_algo_code(monkeypatch) -> None:
    from donchian_short_live.exchange import DonchianFuturesClient

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict:
            return self._payload

    client = DonchianFuturesClient(api_key="k", api_secret="s")
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: _FakeResp(200, {"code": "200", "msg": "success"}))
    assert client.cancel_algo_order("4000002") is True

    monkeypatch.setattr(client.session, "request", lambda *a, **kw: _FakeResp(400, {"code": "-4003", "msg": "Already closed"}))
    assert client.cancel_algo_order("4000002") is False


def test_fetch_funding_fee_sum_and_history_backfill(tmp_path: Path, monkeypatch) -> None:
    from donchian_short_live.config import RuntimeConfig
    from donchian_short_live.engine import _reconcile_live_positions, sync_live_funding_history
    from donchian_short_live.exchange import DonchianFuturesClient
    from donchian_short_live.storage import get_state

    # 1. 测试 DonchianFuturesClient.fetch_funding_fee_sum 累加
    client = DonchianFuturesClient(api_key="k", api_secret="s")
    monkeypatch.setattr(
        client,
        "_signed",
        lambda path, **kw: [
            {"symbol": "OUSDT", "income": "-0.12", "time": 1_700_000_000_000},
            {"symbol": "OUSDT", "income": "-0.18", "time": 1_700_003_600_000},
        ],
    )
    assert client.fetch_funding_fee_sum("OUSDT", 1_699_999_000_000, 1_700_004_000_000) == pytest.approx(-0.30)

    # 2. 测试平仓对账与历史回填均使用真实资费
    db = tmp_path / "backfill.sqlite3"
    cfg = RuntimeConfig(mode="LIVE", db_path=db)

    p1 = OpenPosition(
        symbol="OUSDT",
        entry_price=0.15,
        stop_price=0.16,
        initial_stop_price=0.16,
        lowest_price=0.15,
        atr14=0.004,
        notional_usd=100.0,
        qty=666.0,
        leverage=10,
        margin_usd=10.0,
        opened_at="2026-12-28T09:01:00+00:00",
        opened_bar_ms=1_798_448_400_000,
        entry_vol_rank=29,
        entry_vol_ratio=1.6,
        entry_tbr=0.40,
        funding_pnl_usd=-0.10,
    )
    upsert_open_position(p1, path=db)
    close_position_and_record(
        p1,
        exit_price=0.16,
        closed_at="2026-12-29T02:47:00+00:00",
        hold_hours=17.8,
        taker_fee_rate=0.0005,
        reason="HARD_STOP",
        path=db,
    )

    p2 = OpenPosition(
        symbol="OUSDT",
        entry_price=0.145,
        stop_price=0.154,
        initial_stop_price=0.154,
        lowest_price=0.143,
        atr14=0.004,
        notional_usd=100.0,
        qty=689.0,
        leverage=10,
        margin_usd=10.0,
        opened_at="2026-12-29T16:01:00+00:00",
        opened_bar_ms=1_798_556_400_000,
        entry_vol_rank=29,
        entry_vol_ratio=1.8,
        entry_tbr=0.41,
        funding_pnl_usd=-0.20,
    )
    upsert_open_position(p2, path=db)

    class _FakeLiveClient:
        def fetch_funding_fee_sum(self, symbol: str, start_time_ms: int, end_time_ms: int | None = None) -> float:
            # 区分第一笔已平仓与第二笔持仓
            return -1.30 if start_time_ms < 1_798_500_000_000 else -1.95

        def get_account_summary(self) -> dict[str, float]:
            return {"margin_balance": 359.10}

        def get_all_short_positions(self) -> dict[str, dict]:
            return {}

        def fetch_recent_buy_close_price(self, symbol: str, start_time_ms: int) -> float:
            return 0.144

        def cancel_algo_order(self, order_id: str | None) -> bool:
            return True

    fake = _FakeLiveClient()
    res = sync_live_funding_history(cfg, client=fake)  # type: ignore[arg-type]
    assert len(res["closed_updates"]) == 1
    assert res["closed_updates"][0]["new_funding"] == pytest.approx(-1.30)
    assert len(res["open_updates"]) == 1
    assert res["open_updates"][0]["new_funding"] == pytest.approx(-1.95)
    assert get_state("live_equity_usd", path=db) == "359.10000000"

    reloaded = load_open_positions(path=db)
    assert reloaded["OUSDT"].funding_pnl_usd == pytest.approx(-1.95)

    # 3. 模拟第二笔平仓：应同样拉取真实资费 -1.95 入账
    now_utc = datetime(2026, 12, 31, 7, 15, tzinfo=UTC)
    closed = _reconcile_live_positions(
        cfg, fake, reloaded, {"OUSDT": (0.144, 0.0)}, now_utc, now_utc.isoformat(), send_notify=False  # type: ignore[arg-type]
    )
    assert len(closed) == 1
    real = get_realized_summary(path=db)
    assert real["count"] == 2.0
    assert real["funding"] == pytest.approx(-3.25)


