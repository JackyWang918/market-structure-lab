from datetime import UTC, datetime, timedelta
from decimal import Decimal

from zec_replay.backtest import Setup
from zec_replay.deepseek import Position

from eth_pulse_live.config import LIGHT_QUANTITY, NORMAL_QUANTITY
from eth_pulse_live.storage import (
    get_dry_cash,
    load_active_position,
    save_active_position,
    set_dry_cash,
)
from eth_pulse_live.strategy import (
    ALLOWED_COMBINATIONS,
    ActivePosition,
    compute_pulse_metrics,
    map_quantity,
)


def test_pulse_metrics_detection():
    bars = [
        {"open": 2000.0, "high": 2005.0, "low": 1998.0, "close": 2002.0},  # 0.1%
        {"open": 2000.0, "high": 2015.0, "low": 1999.0, "close": 2012.0},  # 0.6% -> pulse
    ]
    m = compute_pulse_metrics(bars)
    assert m.bar_count == 2
    assert m.has_pulse is True
    assert m.pulse_count == 1
    assert abs(m.max_body_pct - 0.6) < 1e-6


def test_pulse_metrics_below_threshold():
    bars = [
        {"open": 2000.0, "high": 2012.0, "low": 1995.0, "close": 2008.0},  # 0.4% < 0.5%
    ]
    m = compute_pulse_metrics(bars)
    assert m.has_pulse is False
    assert m.pulse_count == 0


def test_whitelist_and_quantity_mapping():
    assert ALLOWED_COMBINATIONS == {
        "横盘收破下沿": True,
    }
    assert map_quantity(1.0) == NORMAL_QUANTITY == Decimal("1.0")
    assert map_quantity(1.0 / 3.0) == LIGHT_QUANTITY == Decimal("0.5")


def test_storage_roundtrip(tmp_path):
    db = tmp_path / "test.sqlite3"
    assert get_dry_cash(db) == 1000.0
    set_dry_cash(1050.5, db)
    assert get_dry_cash(db) == 1050.5

    pos = ActivePosition(
        side="SHORT",
        quantity=Decimal("0.3"),
        entry_price=2500.0,
        opened_at=datetime(2026, 12, 16, 2, 0, tzinfo=UTC),
        reason="横盘收破下沿",
        invalidation=2530.0,
        entry_fee=0.375,
    )
    save_active_position("DRY_RUN", pos, db)
    loaded = load_active_position("DRY_RUN", db)
    assert loaded == pos
    save_active_position("DRY_RUN", None, db)
    assert load_active_position("DRY_RUN", db) is None


def test_end_to_end_dry_run_signal_and_execution(tmp_path):
    """使用本地 2026 真实 K 线（2026-01-31 09:00 UTC 大空单）验证完整 DRY_RUN 决策与账本流转。"""
    from pathlib import Path
    from zec_replay.klines_2026 import KLINES_DB_PATH, query_klines
    from research.verify_eth_1m_report import load_dataset
    from eth_pulse_live.config import RuntimeConfig
    from eth_pulse_live.engine import _execute_decision
    from eth_pulse_live.storage import list_recent_orders
    from eth_pulse_live.strategy import evaluate_hour

    if not KLINES_DB_PATH.is_file():
        return

    candles, _, _, _ = load_dataset()
    # 2026-01-31 09:00 UTC 是 08:00-09:00 信号小时收盘点（报告中第一大盈利空单）
    target_cutoff = datetime(2026, 1, 31, 9, 0, tzinfo=UTC)
    idx = next(i for i, c in enumerate(candles) if c.close_time == target_cutoff)
    window_1h = candles[: idx + 1]
    sig_start_ms = int((target_cutoff - timedelta(hours=1)).timestamp() * 1000)
    sig_end_ms = int(target_cutoff.timestamp() * 1000)
    rows_1m = query_klines("1m", sig_start_ms, sig_end_ms, KLINES_DB_PATH)

    decision = evaluate_hour(window_1h, rows_1m, active_position=None)
    assert decision.pulse.has_pulse is True
    assert decision.action == "OPEN_SHORT"
    assert decision.open_reason == "横盘收破下沿"
    assert decision.open_quantity == Decimal("1.0")

    db = tmp_path / "e2e.sqlite3"
    cfg = RuntimeConfig(mode="DRY_RUN")
    pos_after, exec_res = _execute_decision(
        cfg, None, target_cutoff, window_1h[-1].close, None, decision, db_path=db
    )
    assert pos_after is not None
    assert pos_after.side == "SHORT"
    assert pos_after.quantity == Decimal("1.0")
    assert exec_res["opened_order"]["status"] == "SIMULATED"
    assert len(list_recent_orders(path=db)) == 1


def test_order_book_parse_and_storage(tmp_path):
    from eth_pulse_live.order_book import format_order_book_line, parse_order_book
    from eth_pulse_live.storage import list_recent_order_books, save_order_book_snapshot

    raw = {
        "T": 1765857600000,
        "bids": [["2000.00", "500.0"], ["1999.90", "1500.0"]],
        "asks": [["2000.10", "300.0"], ["2000.20", "700.0"]],
    }
    book = parse_order_book(raw)
    assert book["best_bid"] == 2000.0
    assert book["best_ask"] == 2000.1
    assert book["top_bid_wall"]["price"] == 1999.9
    assert book["top_ask_wall"]["price"] == 2000.2
    assert book["depth_imbalance"] > 0
    line = format_order_book_line(book)
    assert line and "最大买墙 1999.90" in line

    db = tmp_path / "ob.sqlite3"
    save_order_book_snapshot(book, cutoff_utc="2026-12-16T04:00:00+00:00", path=db)
    rows = list_recent_order_books(limit=5, path=db)
    assert len(rows) == 1
    assert rows[0]["best_bid"] == 2000.0


def test_disaster_stop_price_and_dry_run_trigger(tmp_path):
    from eth_pulse_live.config import DISASTER_STOP_PCT
    from eth_pulse_live.engine import _check_dry_run_disaster_stop
    from eth_pulse_live.storage import list_recent_orders
    from eth_pulse_live.strategy import compute_disaster_stop_price

    assert DISASTER_STOP_PCT == 0.03
    assert compute_disaster_stop_price("LONG", 2000.0, 0.03) == 1940.0
    assert compute_disaster_stop_price("SHORT", 2000.0, 0.03) == 2060.0
    assert compute_disaster_stop_price("LONG", 2000.0, None) is None

    db = tmp_path / "dstop.sqlite3"
    cutoff = datetime(2026, 12, 17, 3, 0, tzinfo=UTC)
    pos = ActivePosition(
        side="SHORT",
        quantity=Decimal("0.3"),
        entry_price=2000.0,
        opened_at=datetime(2026, 12, 17, 2, 0, tzinfo=UTC),
        reason="横盘收破下沿",
        invalidation=2020.0,
        entry_fee=0.3,
        disaster_stop_price=2060.0,
    )
    save_active_position("DRY_RUN", pos, db)

    # 1m bar breaches 2060.0 -> should trigger disaster stop
    bars = [
        {"open": 2010.0, "high": 2030.0, "low": 2005.0, "close": 2025.0},
        {"open": 2025.0, "high": 2065.0, "low": 2020.0, "close": 2050.0},
    ]
    after, order_rec = _check_dry_run_disaster_stop(pos, bars, cutoff, db_path=db)
    assert after is None
    assert order_rec is not None
    assert order_rec["price"] == 2060.0
    assert order_rec["reason"] == "盘中灾难硬止损触发"
    assert load_active_position("DRY_RUN", db) is None
    assert len(list_recent_orders(path=db)) == 1


def test_live_disaster_stop_place_cancel_and_reconcile(tmp_path):
    from eth_pulse_live.config import RuntimeConfig
    from eth_pulse_live.engine import _execute_decision, _reconcile_live_position
    from eth_pulse_live.storage import list_recent_orders
    from eth_pulse_live.strategy import PulseMetrics, StrategyDecision

    class FakeClient:
        def __init__(self):
            self.placed_stops = []
            self.placed_tps = []
            self.canceled = []
            self.positions = []
            self.queried_orders = {}

        def ensure_account_settings(self, symbol):
            return {"margin_type": "CROSSED", "leverage": 10, "hedge_mode": False}

        def read_usdt_balance(self):
            return {"wallet": 1000.0, "available": 1000.0}

        def place_market_order(self, **kwargs):
            return {
                "order_id": "1001",
                "client_order_id": kwargs["client_order_id"],
                "status": "FILLED",
                "executed_quantity": float(kwargs["quantity"]),
                "average_price": 2000.0,
            }

        def place_disaster_stop_order(self, **kwargs):
            oid = str(2002 + len(self.placed_stops))
            self.placed_stops.append({**kwargs, "order_id": oid})
            return {
                "order_id": oid,
                "client_order_id": kwargs["client_order_id"],
                "status": "NEW",
                "stop_price": kwargs["stop_price"],
            }

        def place_partial_tp_limit_order(self, **kwargs):
            oid = str(3003 + len(self.placed_tps))
            self.placed_tps.append({**kwargs, "order_id": oid})
            return {
                "order_id": oid,
                "client_order_id": kwargs["client_order_id"],
                "status": "NEW",
                "tp_price": kwargs["tp_price"],
                "quantity": str(kwargs["quantity"]),
            }

        def cancel_order(self, **kwargs):
            self.canceled.append(kwargs)
            return True

        def read_positions(self, symbol):
            return self.positions

        def query_order(self, **kwargs):
            return self.queried_orders.get(str(kwargs.get("order_id")))

    db = tmp_path / "live_dstop.sqlite3"
    cfg = RuntimeConfig(mode="LIVE", disaster_stop_pct=0.03, partial_tp_pct=0.02)
    client = FakeClient()
    pulse = PulseMetrics(60, 0.7, 1.0, 1, True)
    cutoff = datetime(2026, 12, 17, 4, 0, tzinfo=UTC)

    open_dec = StrategyDecision(
        action="OPEN_SHORT",
        daily_direction="整体向下",
        raw_signal=None,
        filtered_signal=None,
        filter_note="ok",
        exit_note=None,
        open_quantity=Decimal("1.0"),
        open_side="SHORT",
        open_reason="横盘收破下沿",
        open_invalidation=2020.0,
        pulse=pulse,
    )
    pos, exec_open = _execute_decision(cfg, client, cutoff, 2000.0, None, open_dec, db_path=db)
    assert pos is not None
    assert pos.disaster_stop_price == 2060.0
    assert pos.disaster_stop_order_id == "2002"
    assert pos.partial_tp_price == 1960.0
    assert pos.partial_tp_quantity == Decimal("0.5")
    assert pos.partial_tp_order_id == "3003"
    assert len(client.placed_stops) == 1
    assert len(client.placed_tps) == 1
    assert exec_open["disaster_stop_order"]["stop_price"] == 2060.0
    assert exec_open["partial_tp_order"]["tp_price"] == 1960.0

    # Normal hourly close cancels BOTH disaster stop and partial TP order
    close_dec = StrategyDecision(
        action="CLOSE",
        daily_direction="整体向下",
        raw_signal=None,
        filtered_signal=None,
        filter_note="",
        exit_note="收盘越过入场失效位",
        open_quantity=None,
        open_side=None,
        open_reason=None,
        open_invalidation=None,
        pulse=pulse,
    )
    pos_after, _ = _execute_decision(cfg, client, cutoff + timedelta(hours=1), 2025.0, pos, close_dec, db_path=db)
    assert pos_after is None
    assert client.canceled == [
        {"order_id": "2002", "symbol": "ETHUSDT", "algo": True},
        {"order_id": "3003", "symbol": "ETHUSDT"},
    ]

    # Reconcile when exchange filled the partial TP (1.0 -> 0.5): moves remaining 0.5 stop to breakeven (2000.0)
    save_active_position("LIVE", pos, db)
    client.positions = [{"symbol": "ETHUSDT", "side": "SHORT", "quantity": "0.5", "entry_price": 2000.0}]
    client.queried_orders["3003"] = {
        "orderId": "3003",
        "clientOrderId": "ep-2026121704-tp",
        "status": "FILLED",
        "avgPrice": "1960.00",
        "executedQty": "0.5",
    }
    moved = _reconcile_live_position(client, pos, cutoff + timedelta(hours=1), db_path=db, cfg=cfg)
    assert moved is not None
    assert moved.quantity == Decimal("0.5")
    assert moved.partial_tp_filled is True
    assert moved.breakeven_armed is True
    assert moved.disaster_stop_price == 2000.0
    assert moved.disaster_stop_order_id == "2003"
    assert client.placed_stops[-1]["stop_price"] == 2000.0
    assert client.placed_stops[-1]["quantity"] == Decimal("0.5")

    # Reconcile when exchange subsequently filled the breakeven stop
    client.positions = []
    client.queried_orders["2003"] = {
        "orderId": "2003",
        "clientOrderId": "ep-2026121705-be",
        "status": "FILLED",
        "avgPrice": "2000.00",
        "executedQty": "0.5",
    }
    reconciled = _reconcile_live_position(client, moved, cutoff + timedelta(hours=2), db_path=db, cfg=cfg)
    assert reconciled is None
    orders = list_recent_orders(path=db)
    assert orders[0]["reason"] == "余半保本止损触发"
    assert orders[1]["reason"] == "浮盈限价平半止盈"

    # Light position (0.5 ETH) should NOT place a partial TP order
    light_dec = StrategyDecision(
        action="OPEN_LONG",
        daily_direction="整体向下",
        raw_signal=None,
        filtered_signal=None,
        filter_note="ok",
        exit_note=None,
        open_quantity=Decimal("0.5"),
        open_side="LONG",
        open_reason="两根强反弹",
        open_invalidation=1950.0,
        pulse=pulse,
    )
    tp_count_before = len(client.placed_tps)
    light_pos, light_exec = _execute_decision(cfg, client, cutoff + timedelta(hours=3), 2000.0, None, light_dec, db_path=db)
    assert light_pos is not None
    assert light_pos.partial_tp_price is None
    assert light_pos.partial_tp_order_id is None
    assert light_exec["partial_tp_order"] is None
    assert len(client.placed_tps) == tp_count_before


def test_option5_helpers_and_dry_run_partial_tp_breakeven(tmp_path):
    from eth_pulse_live.engine import _check_dry_run_disaster_stop
    from eth_pulse_live.storage import list_recent_orders
    from eth_pulse_live.strategy import compute_partial_tp_price, compute_partial_tp_quantity

    assert compute_partial_tp_price("SHORT", 2000.0, 0.02) == 1960.0
    assert compute_partial_tp_price("LONG", 2000.0, 0.02) == 2040.0
    assert compute_partial_tp_quantity(Decimal("1.0")) == Decimal("0.5")
    assert compute_partial_tp_quantity(Decimal("0.5")) is None

    db = tmp_path / "opt5_dry.sqlite3"
    pos = ActivePosition(
        side="SHORT",
        quantity=Decimal("0.6"),
        entry_price=2000.0,
        opened_at=datetime(2026, 12, 17, 2, 0, tzinfo=UTC),
        reason="横盘收破下沿",
        invalidation=2020.0,
        entry_fee=0.6,
        disaster_stop_price=2060.0,
        partial_tp_price=1960.0,
        partial_tp_quantity=Decimal("0.3"),
    )
    save_active_position("DRY_RUN", pos, db)

    # Hour 1: price drops to 1955 -> fills 0.3 partial TP @ 1960, arms breakeven @ 2000 at hour close
    bars_h1 = [{"open": 1980.0, "high": 1985.0, "low": 1955.0, "close": 1970.0}]
    after_h1, stop_ord = _check_dry_run_disaster_stop(pos, bars_h1, datetime(2026, 12, 17, 3, 0, tzinfo=UTC), db_path=db)
    assert stop_ord is None
    assert after_h1 is not None
    assert after_h1.quantity == Decimal("0.3")
    assert after_h1.partial_tp_filled is True
    assert after_h1.breakeven_armed is True
    assert after_h1.disaster_stop_price == 2000.0

    # Hour 2: price bounces back to 2005 -> triggers breakeven stop @ 2000 for remaining 0.15 ETH
    bars_h2 = [{"open": 1985.0, "high": 2005.0, "low": 1980.0, "close": 2002.0}]
    after_h2, be_ord = _check_dry_run_disaster_stop(after_h1, bars_h2, datetime(2026, 12, 17, 4, 0, tzinfo=UTC), db_path=db)
    assert after_h2 is None
    assert be_ord is not None
    assert be_ord["price"] == 2000.0
    assert be_ord["reason"] == "余半保本止损触发"
    orders = list_recent_orders(path=db)
    assert len(orders) == 2
    assert orders[0]["reason"] == "余半保本止损触发"
    assert orders[1]["reason"] == "浮盈限价平半止盈"


def test_collect_hourly_news_keeps_items_seen_after_cutoff(monkeypatch):
    from eth_pulse_live import news_feed
    from eth_pulse_live.config import RuntimeConfig
    from zec_replay.news import BINANCE_SQUARE, FED, NewsItem, NewsSnapshot

    # Simulate evaluating a closed hour 12 seconds after the top of the hour:
    # item.seen is captured during prefetch_news (after cutoff_utc).
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=12)
    published = cutoff - timedelta(minutes=20)
    item = NewsItem(
        source=BINANCE_SQUARE,
        title="Ethereum mainnet upgrade scheduled",
        url="https://www.binance.com/en/square/post/123456",
        published=published,
        seen=now,
        category="ETH 直接事件",
        summary="ETH upgrade details.",
    )

    def fake_prefetch(_news_cfg, snap_cutoff):
        assert snap_cutoff == cutoff
        return NewsSnapshot(
            cutoff=snap_cutoff,
            items=(item,),
            sources={BINANCE_SQUARE: "已取得", FED: "已取得"},
            scheduled_fomc=False,
        )

    monkeypatch.setattr(news_feed, "prefetch_news", fake_prefetch)
    cfg = RuntimeConfig(news_enabled=True, news_ai_summary=False)
    result = news_feed.collect_hourly_news(cfg, cutoff)

    assert result["enabled"] is True
    assert result["error"] is None
    assert len(result["items"]) == 1
    assert result["items"][0]["title"] == "Ethereum mainnet upgrade scheduled"


def test_combo_b2_pulse_pullback_entry_and_daily_filter():
    from zec_replay.data import Candle
    from zec_replay.price_action import Direction
    from eth_pulse_live.strategy import (
        PULSE_PULLBACK_REASON,
        evaluate_hour,
        find_pulse_pullback_entry,
        needs_prev_hour_1m_check,
    )

    # 构造 48 根 1h K 线（整体平缓上行，保证日线方向不为整体向下）
    base_time = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    candles: list[Candle] = []
    px = 2000.0
    for i in range(46):
        ot = base_time + timedelta(hours=i)
        o = px
        c = px + 1.0
        candles.append(Candle(ot, ot + timedelta(hours=1), o, c + 2.0, o - 2.0, c, 100.0))
        px = c
    # 信号小时（index -2）：收阳 2046 -> 2070（中位 2058），低点 2042
    sig_t = base_time + timedelta(hours=46)
    candles.append(Candle(sig_t, sig_t + timedelta(hours=1), 2046.0, 2074.0, 2042.0, 2070.0, 500.0))
    # 确认小时（index -1）：回踩低点 2060 >= 中位 2058，收盘 2068 >= 2070 * 0.998 (2065.86)
    conf_t = base_time + timedelta(hours=47)
    candles.append(Candle(conf_t, conf_t + timedelta(hours=1), 2070.0, 2076.0, 2060.0, 2068.0, 300.0))
    tup = tuple(candles)

    assert needs_prev_hour_1m_check(tup) is True

    # 上小时含向上 1m 脉冲 (+0.7%)
    prev_1m_up = [
        {"open": 2050.0, "high": 2066.0, "low": 2049.0, "close": 2064.5},  # +0.71%
    ]
    # 上小时只有向下 1m 脉冲 (-0.7%) -> 不应触发
    prev_1m_dn = [
        {"open": 2065.0, "high": 2066.0, "low": 2049.0, "close": 2050.0},  # -0.73%
    ]
    cur_1m_flat = [{"open": 2068.0, "high": 2070.0, "low": 2066.0, "close": 2068.0}]

    # 1. 仅向下脉冲 -> 不触发
    sig_dn, _ = find_pulse_pullback_entry(tup, prev_1m_dn, Direction.UP)
    assert sig_dn is None

    # 2. 日线整体向下 -> 被过滤，且返回过滤说明
    sig_bear, note_bear = find_pulse_pullback_entry(tup, prev_1m_up, Direction.DOWN)
    assert sig_bear is None
    assert note_bear and "日线整体向下已过滤" in note_bear

    # 3. 日线向上/震荡 -> 触发 1.0 ETH 多单，失效位 = min(2042, 2060) = 2042
    dec = evaluate_hour(tup, cur_1m_flat, active_position=None, candles_1m_prev_hour=prev_1m_up)
    assert dec.action == "OPEN_LONG"
    assert dec.open_reason == PULSE_PULLBACK_REASON
    assert dec.open_quantity == NORMAL_QUANTITY == Decimal("1.0")
    assert dec.open_invalidation == 2042.0

    # 4. 确认小时跌破中位 (2055 < 2058) -> 不触发
    broken_conf = Candle(conf_t, conf_t + timedelta(hours=1), 2070.0, 2072.0, 2055.0, 2068.0, 300.0)
    tup_broken = tup[:-1] + (broken_conf,)
    assert needs_prev_hour_1m_check(tup_broken) is False
    dec_broken = evaluate_hour(tup_broken, cur_1m_flat, active_position=None, candles_1m_prev_hour=prev_1m_up)
    assert dec_broken.action == "HOLD_FLAT"


def test_lightweight_mode_config_flags(tmp_path, monkeypatch):
    from eth_pulse_live.config import load_config

    for k in (
        "ETH_PULSE_MODE",
        "ETH_PULSE_NEWS_ENABLED",
        "ETH_PULSE_NEWS_AI",
        "ETH_PULSE_WS_ENABLED",
        "ETH_PULSE_ORDERBOOK_ENABLED",
    ):
        monkeypatch.delenv(k, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "ETH_PULSE_MODE=LIVE\n"
        "ETH_PULSE_NEWS_ENABLED=0\n"
        "ETH_PULSE_NEWS_AI=0\n"
        "ETH_PULSE_WS_ENABLED=0\n"
        "ETH_PULSE_ORDERBOOK_ENABLED=0\n",
        encoding="utf-8",
    )
    cfg = load_config(env_path=env_file)
    assert cfg.is_live is True
    assert cfg.news_enabled is False
    assert cfg.news_ai_summary is False
    assert cfg.ws_enabled is False
    assert cfg.orderbook_enabled is False


def test_disaster_stop_uses_algo_order_api_and_preserves_post_error(monkeypatch):
    from eth_pulse_live.exchange import BinanceFuturesClient, ExchangeApiError

    calls: list[tuple[str, str, dict]] = []
    client = BinanceFuturesClient("k", "s")
    monkeypatch.setattr(client, "read_hedge_mode", lambda: True)

    def fake_signed(path, *, method="GET", **params):
        calls.append((method, path, dict(params)))
        if method == "POST" and path == "/fapi/v1/algoOrder":
            return {
                "algoId": 998877,
                "clientAlgoId": params["clientAlgoId"],
                "algoStatus": "NEW",
                "triggerPrice": params["triggerPrice"],
            }
        if method == "GET" and path == "/fapi/v1/algoOrder":
            return {
                "algoId": 998877,
                "clientAlgoId": "ep-test-stop",
                "algoStatus": "TRIGGERED",
                "actualOrderId": "555111",
                "actualPrice": "1451.20",
                "triggerPrice": "1451.54",
                "quantity": "0.2",
            }
        if method == "DELETE" and path == "/fapi/v1/algoOrder":
            return {"algoId": 998877, "code": "200"}
        raise AssertionError(f"Unexpected call: {method} {path} {params}")

    monkeypatch.setattr(client, "_signed", fake_signed)

    placed = client.place_disaster_stop_order(
        position_side="LONG",
        quantity=Decimal("0.2"),
        stop_price=1451.54,
        client_order_id="ep-test-stop",
    )
    assert placed["order_id"] == "998877"
    assert placed["status"] == "NEW"
    assert placed["stop_price"] == 1451.54
    assert calls[0][0] == "POST" and calls[0][1] == "/fapi/v1/algoOrder"
    assert calls[0][2]["algoType"] == "CONDITIONAL"
    assert calls[0][2]["type"] == "STOP_MARKET"
    assert calls[0][2]["triggerPrice"] == "1451.54"
    assert calls[0][2]["positionSide"] == "LONG"

    queried = client.query_order(order_id="998877", algo=True)
    assert queried is not None
    assert queried["status"] == "FILLED"
    assert queried["avgPrice"] == "1451.2"
    assert queried["executedQty"] == "0.2"

    assert client.cancel_order(order_id="998877", algo=True) is True

    # Verify original POST error is NOT masked by -2013 from fallback GET
    def failing_signed(path, *, method="GET", **params):
        if method == "POST":
            raise ExchangeApiError("POST failed (-4000)", code=-4000)
        raise ExchangeApiError("Order does not exist", code=-2013)

    monkeypatch.setattr(client, "_signed", failing_signed)
    try:
        client.place_disaster_stop_order(
            position_side="LONG",
            quantity=Decimal("0.2"),
            stop_price=1451.54,
            client_order_id="ep-fail-stop",
        )
        raise AssertionError("Expected ExchangeApiError")
    except ExchangeApiError as exc:
        assert exc.code == -4000


def test_f2_rebound_dynamic_sizing_and_reverse_downgrade(monkeypatch):
    from zec_replay.data import Candle
    from zec_replay.price_action import Direction
    from eth_pulse_live import strategy as strat

    base_time = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    candles = tuple(
        Candle(
            base_time + timedelta(hours=i),
            base_time + timedelta(hours=i + 1),
            2000.0,
            2005.0,
            1995.0,
            2000.0,
            100.0,
        )
        for i in range(48)
    )
    pulse_bars = [{"open": 2000.0, "high": 2015.0, "low": 1999.0, "close": 2012.0}]  # 0.6% pulse

    # 1. Helper boundary check: 2.5% -> NORMAL (1.0), 2.55% -> LIGHT (0.5)
    qty_exact, note_exact = strat.resolve_entry_quantity(
        Setup(Position.LONG, 1.0 / 3.0, "两根强反弹", 1950.0), 2000.0
    )
    assert qty_exact == NORMAL_QUANTITY == Decimal("1.0")
    assert note_exact and "2.50%" in note_exact

    qty_wide, note_wide = strat.resolve_entry_quantity(
        Setup(Position.LONG, 1.0 / 3.0, "两根强反弹", 1949.0), 2000.0
    )
    assert qty_wide == LIGHT_QUANTITY == Decimal("0.5")
    assert note_wide and "2.55%" in note_wide

    # 2. evaluate_hour: 「两根强反弹」已移除白名单，空仓时应拦截为 HOLD_FLAT
    monkeypatch.setattr(
        strat, "find_entry", lambda _w, _d: Setup(Position.LONG, 1.0 / 3.0, "两根强反弹", 1960.0)
    )
    dec_blocked = strat.evaluate_hour(candles, pulse_bars, active_position=None)
    assert dec_blocked.action == "HOLD_FLAT"
    assert dec_blocked.filtered_signal is None
    assert "不在实盘白名单内" in dec_blocked.filter_note

    # 3. evaluate_hour: 持有空单时遇到「两根强反弹」仅触发正常平仓（CLOSE），不再反手做多
    short_pos = ActivePosition(
        side="SHORT",
        quantity=NORMAL_QUANTITY,
        entry_price=2020.0,
        opened_at=base_time + timedelta(hours=40),
        reason="横盘收破下沿",
        invalidation=2030.0,
    )
    dec_close = strat.evaluate_hour(candles, pulse_bars, active_position=short_pos)
    assert dec_close.action == "CLOSE"
    assert dec_close.exit_note is not None


def test_filter_counter_trend_breakdown_short_when_daily_up(monkeypatch):
    from types import SimpleNamespace
    from zec_replay.data import Candle
    from zec_replay.price_action import Direction
    from eth_pulse_live import strategy as strat

    base_time = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    candles = tuple(
        Candle(
            base_time + timedelta(hours=i),
            base_time + timedelta(hours=i + 1),
            2000.0,
            2005.0,
            1995.0,
            2000.0,
            100.0,
        )
        for i in range(48)
    )
    pulse_bars = [{"open": 2000.0, "high": 2001.0, "low": 1985.0, "close": 1988.0}]  # 0.6% pulse

    monkeypatch.setattr(
        strat, "find_entry", lambda _w, _d: Setup(Position.SHORT, 1.0 / 3.0, "横盘收破下沿", 2010.0)
    )
    monkeypatch.setattr(strat, "describe_price_action", lambda _d: SimpleNamespace(direction=Direction.UP))

    # 1. Flat + daily UP -> filtered out
    dec_flat = strat.evaluate_hour(candles, pulse_bars, active_position=None)
    assert dec_flat.action == "HOLD_FLAT"
    assert dec_flat.filtered_signal is None
    assert "日线整体向上逆势做空已过滤" in dec_flat.filter_note

    # 2. Holding LONG that breaches invalidation + daily UP -> CLOSE only (no REVERSE_SHORT)
    long_pos = ActivePosition(
        side="LONG",
        quantity=NORMAL_QUANTITY,
        entry_price=2020.0,
        opened_at=base_time + timedelta(hours=40),
        reason="脉冲回踩确认",
        invalidation=2005.0,  # current close 2000 < 2005 -> exits
    )
    dec_exit = strat.evaluate_hour(candles, pulse_bars, active_position=long_pos)
    assert dec_exit.action == "CLOSE"
    assert dec_exit.open_side is None

    # 3. Daily DOWN -> still opens 1.0 ETH short normally
    monkeypatch.setattr(
        strat, "find_entry", lambda _w, _d: Setup(Position.SHORT, 1.0, "横盘收破下沿", 2010.0)
    )
    monkeypatch.setattr(strat, "describe_price_action", lambda _d: SimpleNamespace(direction=Direction.DOWN))
    dec_down = strat.evaluate_hour(candles, pulse_bars, active_position=None)
    assert dec_down.action == "OPEN_SHORT"
    assert dec_down.open_quantity == NORMAL_QUANTITY == Decimal("1.0")


def test_place_market_order_requeries_when_avg_price_zero(monkeypatch):
    from eth_pulse_live import exchange as ex

    client = ex.BinanceFuturesClient("k", "s")
    monkeypatch.setattr(client, "read_hedge_mode", lambda: True)
    monkeypatch.setattr(ex.time, "sleep", lambda _sec: None)

    calls = []

    def fake_signed(path, *, method="GET", **params):
        calls.append((method, path, params))
        if method == "POST" and path == "/fapi/v1/order":
            return {
                "orderId": 8389766347452574406,
                "clientOrderId": params["newClientOrderId"],
                "status": "NEW",
                "executedQty": "0.000",
                "avgPrice": "0.00",
            }
        raise AssertionError(f"Unexpected _signed call: {method} {path} {params}")

    query_responses = iter([
        {
            "orderId": 8389766347452574406,
            "clientOrderId": "ep-2026122109-open",
            "status": "NEW",
            "executedQty": "0.000",
            "avgPrice": "0.00",
        },
        {
            "orderId": 8389766347452574406,
            "clientOrderId": "ep-2026122109-open",
            "status": "FILLED",
            "executedQty": "0.600",
            "avgPrice": "1493.26000",
        },
    ])
    query_calls = []

    def fake_query_order(**kwargs):
        query_calls.append(kwargs)
        return next(query_responses)

    monkeypatch.setattr(client, "_signed", fake_signed)
    monkeypatch.setattr(client, "query_order", fake_query_order)

    res = client.place_market_order(
        side="SELL",
        position_side="SHORT",
        quantity=Decimal("0.6"),
        client_order_id="ep-2026122109-open",
    )
    assert res["order_id"] == 8389766347452574406
    assert res["status"] == "FILLED"
    assert res["executed_quantity"] == 0.6
    assert res["average_price"] == 1493.26
    assert len(query_calls) == 2
    assert query_calls[0]["order_id"] == 8389766347452574406


def test_place_market_order_skips_requery_when_fill_present(monkeypatch):
    from eth_pulse_live import exchange as ex

    client = ex.BinanceFuturesClient("k", "s")
    monkeypatch.setattr(client, "read_hedge_mode", lambda: False)
    monkeypatch.setattr(
        client,
        "_signed",
        lambda path, *, method="GET", **params: {
            "orderId": 12345,
            "clientOrderId": params["newClientOrderId"],
            "status": "FILLED",
            "executedQty": "0.600",
            "avgPrice": "1500.50",
        },
    )

    def fail_if_called(**_kwargs):
        raise AssertionError("query_order should not be called when avgPrice > 0")

    monkeypatch.setattr(client, "query_order", fail_if_called)

    res = client.place_market_order(
        side="SELL",
        position_side="SHORT",
        quantity=Decimal("0.6"),
        client_order_id="ep-test-open",
    )
    assert res["average_price"] == 1500.5
    assert res["executed_quantity"] == 0.6


def test_dvol_gate_rules_and_rv7_fallback():
    import math
    from eth_pulse_live.dvol_gate import (
        compute_rv7_from_closes,
        evaluate_dvol_gate,
        evaluate_rv7_fallback_gate,
    )

    # 1440 hourly points linearly from 40 to 80
    hist = [(i * 3_600_000, 40.0 + (40.0 * i / 1439.0)) for i in range(1440)]
    # Case 1: latest DVOL = 55 (~P38 < P75) and DVOL >= RV7 (50) -> PASS
    hist_pass = hist[:-1] + [(hist[-1][0], 55.0)]
    snap_pass = evaluate_dvol_gate(hist_pass, rv7=50.0)
    assert snap_pass.allow_entry is True
    assert snap_pass.source == "deribit_dvol"
    assert "通过" in snap_pass.reason

    # Case 2: latest DVOL = 75 (~P88 >= P75) -> BLOCK (high vol)
    hist_high = hist[:-1] + [(hist[-1][0], 75.0)]
    snap_high = evaluate_dvol_gate(hist_high, rv7=50.0)
    assert snap_high.allow_entry is False
    assert "高波区" in snap_high.reason

    # Case 3: latest DVOL = 55 (< P75) but RV7 = 62 -> BLOCK (IV inversion)
    snap_inv = evaluate_dvol_gate(hist_pass, rv7=62.0)
    assert snap_inv.allow_entry is False
    assert "倒挂" in snap_inv.reason

    # Case 4: local RV7 fallback (quiet -> spike at end -> high percentile -> BLOCK)
    closes_quiet = [2000.0 * math.exp(0.002 * ((i % 2) * 2 - 1)) for i in range(1650)]
    rv7_q = compute_rv7_from_closes(closes_quiet)
    assert rv7_q is not None and rv7_q > 0

    closes_spike = list(closes_quiet)
    for i in range(1500, 1650):
        closes_spike[i] = 2000.0 * math.exp(0.02 * ((i % 2) * 2 - 1))
    fb_block = evaluate_rv7_fallback_gate(closes_spike)
    assert fb_block.source == "local_rv7_fallback"
    assert fb_block.allow_entry is False

    # Reverse: high vol earlier, quiet at the end -> low percentile -> PASS
    closes_calm = [2000.0 * math.exp(0.02 * ((i % 2) * 2 - 1)) for i in range(1450)] + [
        2000.0 * math.exp(0.001 * ((i % 2) * 2 - 1)) for i in range(200)
    ]
    fb_pass = evaluate_rv7_fallback_gate(closes_calm)
    assert fb_pass.source == "local_rv7_fallback"
    assert fb_pass.allow_entry is True


def test_evaluate_hour_dvol_gate_blocks_open_but_keeps_exit():
    from zec_replay.klines_2026 import KLINES_DB_PATH, query_klines
    from research.verify_eth_1m_report import load_dataset
    from eth_pulse_live.dvol_gate import VolatilityGateSnapshot
    from eth_pulse_live.strategy import evaluate_hour

    if not KLINES_DB_PATH.is_file():
        return

    candles, _, _, _ = load_dataset()
    target_cutoff = datetime(2026, 1, 31, 9, 0, tzinfo=UTC)
    idx = next(i for i, c in enumerate(candles) if c.close_time == target_cutoff)
    window_1h = candles[: idx + 1]
    sig_start_ms = int((target_cutoff - timedelta(hours=1)).timestamp() * 1000)
    sig_end_ms = int(target_cutoff.timestamp() * 1000)
    rows_1m = query_klines("1m", sig_start_ms, sig_end_ms, KLINES_DB_PATH)

    block_gate = VolatilityGateSnapshot(
        enabled=True,
        allow_entry=False,
        source="deribit_dvol",
        dvol=78.0,
        dvol_pct_60d=0.88,
        rv7=85.0,
        rv7_pct_60d=None,
        reason="波动率排雷拦截：DVOL 78.0 处于高波区",
    )

    # 1) Flat -> OPEN_SHORT should be blocked to HOLD_FLAT
    dec_flat = evaluate_hour(window_1h, rows_1m, active_position=None, vol_gate=block_gate)
    assert dec_flat.action == "HOLD_FLAT"
    assert "波动率排雷拦截" in dec_flat.filter_note
    assert dec_flat.to_dict()["vol_gate"]["allow_entry"] is False

    # 2) Holding LONG with invalidation above current close -> must CLOSE (NOT blocked, and NOT REVERSE_SHORT)
    pos_long = ActivePosition(
        side="LONG",
        quantity=Decimal("0.6"),
        entry_price=window_1h[-1].close + 100.0,
        opened_at=target_cutoff - timedelta(hours=4),
        reason="两根强反弹",
        invalidation=window_1h[-1].close + 50.0,
    )
    dec_exit = evaluate_hour(window_1h, rows_1m, active_position=pos_long, vol_gate=block_gate)
    assert dec_exit.action == "CLOSE"
    assert dec_exit.exit_note is not None


def test_signed_get_retries_on_timeout_and_post_does_not(monkeypatch):
    import pytest
    import requests
    import eth_pulse_live.exchange as ex_mod

    client = ex_mod.BinanceFuturesClient("k", "s")
    time_calls = {"n": 0}

    def fake_server_time():
        time_calls["n"] += 1
        return 1_700_000_000_000 + time_calls["n"] * 1000, datetime.now(UTC)

    monkeypatch.setattr(ex_mod, "read_server_time", fake_server_time)
    monkeypatch.setattr(ex_mod.time, "sleep", lambda _s: None)

    class _FakeResp:
        def __init__(self, status_code=200, payload=None):
            self.status_code = status_code
            self._payload = payload if payload is not None else []
            self.text = str(self._payload)

        def json(self):
            return self._payload

    # 1) GET: first call times out, second succeeds -> should retry & refresh timestamp
    get_calls = {"n": 0}

    def fake_get(url, headers=None, timeout=None):
        get_calls["n"] += 1
        if get_calls["n"] == 1:
            raise requests.ReadTimeout("read timeout=12")
        return _FakeResp(200, [{"symbol": "ETHUSDT", "positionAmt": "0"}])

    monkeypatch.setattr(ex_mod._SESSION, "get", fake_get)
    rows = client._signed("/fapi/v3/positionRisk", symbol="ETHUSDT")
    assert get_calls["n"] == 2
    assert time_calls["n"] == 2
    assert isinstance(rows, list) and len(rows) == 1

    # 2) POST: must NOT retry on timeout (prevent duplicate orders)
    post_calls = {"n": 0}

    def fake_post(url, data=None, headers=None, timeout=None):
        post_calls["n"] += 1
        raise requests.ReadTimeout("read timeout=12")

    monkeypatch.setattr(ex_mod._SESSION, "post", fake_post)
    with pytest.raises(ex_mod.ExchangeApiError, match="币安签名请求连接失败"):
        client._signed("/fapi/v1/order", method="POST", symbol="ETHUSDT")
    assert post_calls["n"] == 1


def test_live_open_skips_when_below_min_avail_usdt(tmp_path):
    from eth_pulse_live.config import MIN_AVAIL_USDT, RuntimeConfig
    from eth_pulse_live.engine import _execute_decision
    from eth_pulse_live.strategy import PulseMetrics, StrategyDecision

    assert MIN_AVAIL_USDT == 300.0

    class LowAvailClient:
        def __init__(self, available: float):
            self.available = available
            self.orders_placed = 0

        def read_usdt_balance(self):
            return {"wallet": self.available, "available": self.available}

        def ensure_account_settings(self, symbol):
            return {"margin_type": "CROSSED", "leverage": 10, "hedge_mode": False}

        def place_market_order(self, **kwargs):
            self.orders_placed += 1
            return {
                "order_id": "999",
                "client_order_id": kwargs["client_order_id"],
                "status": "FILLED",
                "executed_quantity": float(kwargs["quantity"]),
                "average_price": 2000.0,
            }

    db = tmp_path / "live_low_avail.sqlite3"
    cfg = RuntimeConfig(mode="LIVE", min_avail_usdt=300.0)
    # 1.0 ETH @ 2000U / 10x = 200U margin; available=450U -> 450-200=250 < 300 -> skip!
    client = LowAvailClient(available=450.0)
    pulse = PulseMetrics(60, 0.7, 1.0, 1, True)
    cutoff = datetime(2026, 12, 30, 1, 0, tzinfo=UTC)
    open_dec = StrategyDecision(
        action="OPEN_LONG",
        daily_direction="整体向上",
        raw_signal=None,
        filtered_signal=None,
        filter_note="ok",
        exit_note=None,
        open_quantity=Decimal("1.0"),
        open_side="LONG",
        open_reason="突破上沿",
        open_invalidation=1950.0,
        pulse=pulse,
    )
    pos, execution = _execute_decision(cfg, client, cutoff, 2000.0, None, open_dec, db_path=db)
    assert pos is None
    assert client.orders_placed == 0
    assert "skipped_low_avail" in execution










