"""spot_vhb_live 单元测试（覆盖原 bicoin 全量记账/风控/适配器用例及新配置/调度/CLI）。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from spot_vhb_live.__main__ import cmd_status
from spot_vhb_live.config import (
    CoinConfig,
    DISPLAY_ZONE,
    RuntimeConfig,
    load_config,
    parse_coins_spec,
    parse_schedule_time,
)
from spot_vhb_live.engine import SpotVhbEngine, run_once
from spot_vhb_live.exchange import BinanceSpotClient, format_decimal_param
from spot_vhb_live.storage import StateStore
from spot_vhb_live.strategy import (
    apply_fill,
    cap_sell_quantity,
    compute_next_trigger,
    compute_sell_ratio,
    initialize,
    mark_quantity,
    metrics,
    plan,
    waterline,
)


def funded_profit_state() -> dict:
    state = initialize(10, 100, 1000, 0)
    proposal = {"side": "SELL", "signal": -1, "increment": "0"}
    return apply_fill(
        state,
        proposal,
        {"status": "FILLED", "executedQty": "2", "cummulativeQuoteQty": "400"},
    )


def reversal(signal: int = 100) -> tuple[list, list]:
    return [0, "100", 0, 0, "90", 0, 0], [signal, "90", 0, 0, "95", 0, 0]


def make_daily_rows(count: int = 367) -> list[list]:
    rows = [
        [i * 86_400_000, "100", 0, 0, "100", 0, (i + 1) * 86_400_000 - 1]
        for i in range(count)
    ]
    rows[-3][4] = "90"
    rows[-2][1] = "90"
    rows[-1][4] = "80"
    return rows


class FakeSpotClient:
    def __init__(
        self,
        quantity: str = "8",
        cash: str = "400",
        response: str = "fill",
        rows: list[list] | None = None,
    ) -> None:
        self.quantity = Decimal(quantity)
        self.cash = Decimal(cash)
        self.response = response
        self.rows = rows if rows is not None else make_daily_rows()
        self.calls = 0
        self.funding_usdt = Decimal("0")
        self.transfers: list[Decimal] = []

    def get_klines(self, symbol: str, *, interval: str = "1d", limit: int = 367, start_time: int | None = None):
        return self.rows

    def get_asset_balance(self, asset: str) -> dict[str, str]:
        return {"free": str(self.cash if asset == "USDT" else self.quantity), "locked": "0"}

    def get_funding_asset_balance(self, asset: str) -> dict[str, str]:
        return {"asset": asset, "free": str(self.funding_usdt), "locked": "0"}

    def user_universal_transfer(self, asset: str, amount: str, transfer_type: str = "FUNDING_MAIN"):
        amt = Decimal(str(amount))
        if self.funding_usdt < amt:
            return {"code": -2010, "msg": "insufficient"}
        self.funding_usdt -= amt
        self.cash += amt
        self.transfers.append(amt)
        return {"tranId": 123456}

    def get_lot_size_rules(self, symbol: str):
        return Decimal("0.001"), Decimal("1000"), Decimal("0.001")

    def get_order(self, *args, **kwargs):
        return None

    def get_order_trades(self, symbol: str, order_id):
        return []

    def market_buy(self, *, quote_order_qty: str, symbol: str, client_order_id: str | None = None):
        self.calls += 1
        if self.response == "timeout":
            return None
        amount = Decimal(quote_order_qty)
        qty = amount / Decimal("80")
        self.quantity += qty
        self.cash -= amount
        return {
            "orderId": self.calls,
            "status": "FILLED",
            "executedQty": str(qty),
            "cummulativeQuoteQty": str(amount),
            "symbol": symbol,
            "side": "BUY",
            "clientOrderId": client_order_id,
            "fills": [{"qty": str(qty), "commission": "0", "commissionAsset": symbol.replace("USDT", "")}],
        }

    def market_sell(self, *, quantity: str, symbol: str, client_order_id: str | None = None):
        self.calls += 1
        qty = Decimal(quantity)
        self.quantity -= qty
        self.cash += qty * Decimal("80")
        return {
            "orderId": self.calls,
            "status": "FILLED",
            "executedQty": str(qty),
            "cummulativeQuoteQty": str(qty * Decimal("80")),
            "symbol": symbol,
            "side": "SELL",
            "clientOrderId": client_order_id,
            "fills": [{"qty": str(qty), "commission": "0", "commissionAsset": symbol.replace("USDT", "")}],
        }


# ---------------------------------------------------------------------------
# 1. 纯策略与记账测试（与原 test_spot_value_state.py 对齐）
# ---------------------------------------------------------------------------


class TestStrategyAccounting:
    cfg = {"maintainVal": 1000, "reinvestmentRate": 0.5, "requireSellReversal": True}

    def test_current_mark_has_no_historical_profit(self):
        state = initialize("0.5", 2700, 1500, 12)
        assert state["totalContributed"] == "1350.0"
        assert metrics(state, 2700)["profit"] == 0
        assert state["realizedProfit"] == "0"

    @pytest.mark.parametrize("quantity", ["12", "8", "0", "9.99999999"])
    def test_wallet_changes_affect_returns_without_changing_capital_or_target(self, quantity: str):
        original = initialize(10, 100, 1000, 0)
        state = mark_quantity(original, quantity)
        m = metrics(state, 150)
        assert m["profit"] == Decimal(quantity) * 150 - 1000
        assert m["profit"] == m["realized"] + m["unrealized"]
        assert state["totalContributed"] == "1000"
        assert state["target"] == "1000"
        assert Decimal(state["costBasis"]) >= 0
        assert mark_quantity(state, quantity) == state
        assert original["quantity"] == "10"

    def test_empty_wallet_then_credit_and_sale_preserve_return_accounting(self):
        state = mark_quantity(initialize(10, 100, 1000, 0), 0)
        state = mark_quantity(state, 2)
        state = apply_fill(
            state,
            {"side": "SELL", "signal": 1, "increment": "0"},
            {"status": "FILLED", "executedQty": "2", "cummulativeQuoteQty": "300"},
        )
        m = metrics(state, 150)
        assert m["profit"] == -700
        assert m["realized"] == -700
        assert m["unrealized"] == 0
        assert state["totalContributed"] == "1000"

    def test_target_commit_only_on_full_buy_and_not_twice(self):
        state = funded_profit_state()
        prev, curr = reversal()
        planned, proposal = plan(state, self.cfg, 80, 100, prev, curr, 400, 1)
        assert planned["target"] == "1000"
        assert proposal is not None
        assert proposal["increment"] == "10.00"
        order = {"status": "FILLED", "executedQty": "4.625", "cummulativeQuoteQty": "370"}
        filled = apply_fill(planned, proposal, order)
        assert filled["target"] == "1010.00"
        assert filled["cycle"]["nextStage"] == 1
        assert filled["totalContributed"] == "1000"
        assert metrics(filled, 80)["realized"] == 200
        _, repeated = plan(filled, self.cfg, 70, 100, prev, curr, 400, 1)
        assert repeated is None

    def test_partial_fill_counts_but_cannot_raise_target(self):
        state, proposal = plan(funded_profit_state(), self.cfg, 80, 100, *reversal(), 400, 1)
        assert proposal is not None
        filled = apply_fill(
            state,
            proposal,
            {"status": "CANCELED", "executedQty": "1", "cummulativeQuoteQty": "80"},
        )
        assert filled["target"] == "1000"
        assert filled["cycle"]["nextStage"] == 0
        assert filled["quantity"] == "9"

    def test_base_and_quote_fees_and_capital_conservation(self):
        state = initialize(1, 100, 1000, 0)
        proposal = {"side": "BUY", "signal": 1, "increment": "0"}
        filled = apply_fill(
            state,
            proposal,
            {"status": "FILLED", "executedQty": "1", "cummulativeQuoteQty": "100"},
            base_fee=".001",
            quote_fee=".1",
            other_fee_usdt=".02",
        )
        assert Decimal(filled["quantity"]) == Decimal("1.999")
        assert Decimal(filled["totalContributed"]) == Decimal("200.12")
        assert metrics(filled, 100)["profit"] == Decimal("-0.22")

        proposal = {"side": "SELL", "signal": 2, "increment": "0"}
        sold = apply_fill(
            filled,
            proposal,
            {"status": "FILLED", "executedQty": ".5", "cummulativeQuoteQty": "75"},
            base_fee=".001",
            quote_fee=".1",
        )
        m = metrics(sold, 150)
        assert float(m["profit"]) == pytest.approx(float(m["realized"] + m["unrealized"]))

    def test_high_price_and_unrealized_profit_do_not_raise_target(self):
        state = funded_profit_state()
        planned, _ = plan(state, self.cfg, 120, 100, *reversal(), 400, 1)
        assert planned["cycle"] is None
        state = initialize(10, 100, 1000, 0)
        planned, _ = plan(state, self.cfg, 140, 200, *reversal(), 400, 1)
        assert planned["cycle"] is None

    def test_committed_target_survives_recovery(self):
        state, proposal = plan(funded_profit_state(), self.cfg, 80, 100, *reversal(), 400, 1)
        assert proposal is not None
        filled = apply_fill(
            state,
            proposal,
            {"status": "FILLED", "executedQty": "4.625", "cummulativeQuoteQty": "370"},
        )
        recovered, _ = plan(filled, self.cfg, 110, 100, *reversal(200), 400, 1)
        assert recovered["target"] == "1010.00"
        assert recovered["cycle"] is None

    def test_waterline_excludes_unclosed_candle_and_checks_gaps(self):
        rows = [
            [i * 86_400_000, "10", 0, 0, str(10 + i), 0, (i + 1) * 86_400_000 - 1]
            for i in range(4)
        ]
        rows[-1][4] = "999999"
        line, history = waterline(rows, 3, 3 * 86_400_000)
        assert line == 11
        assert len(history) == 3
        rows[1][0] += 1
        with pytest.raises(ValueError):
            waterline(rows, 3, 3 * 86_400_000)

    def test_sell_ratio_and_min_hold_quantity_floor(self):
        assert compute_sell_ratio({}, Decimal("0.05"), True) == Decimal("1.00")
        assert compute_sell_ratio({}, Decimal("0.15"), True) == Decimal("0.70")
        assert compute_sell_ratio({}, Decimal("0.25"), True) == Decimal("0.40")
        assert compute_sell_ratio({}, Decimal("0.40"), True) == Decimal("0.20")
        assert compute_sell_ratio({}, Decimal("0.40"), False) == Decimal("0.10")

        qty, amt = cap_sell_quantity({"minHoldQuantity": 10}, Decimal("20"), Decimal("100"), Decimal("50"))
        assert qty == Decimal("2") and amt == Decimal("100.00")
        qty, amt = cap_sell_quantity({"minHoldQuantity": 10}, Decimal("12"), Decimal("500"), Decimal("50"))
        assert qty == Decimal("2") and amt == Decimal("100.00")
        qty, amt = cap_sell_quantity({"minHoldQuantity": 10}, Decimal("10"), Decimal("100"), Decimal("50"))
        assert qty == Decimal("0") and amt == Decimal("0.00")
        with pytest.raises(ValueError, match="minHoldQuantity"):
            cap_sell_quantity({"minHoldQuantity": -1}, Decimal("12"), Decimal("100"), Decimal("50"))


# ---------------------------------------------------------------------------
# 2. SQLite 事务存储与去重测试
# ---------------------------------------------------------------------------


def test_restart_deduplicates_order_and_separates_coins(tmp_path: Path):
    path = tmp_path / "state.sqlite3"
    store = StateStore(path)
    state = initialize(10, 100, 1000, 0)
    store.save("honey", "ETH", state)
    store.save("honey", "SOL", initialize(5, 100, 1200, 0))
    pending = {"clientOrderId": "test", "side": "BUY", "increment": "0", "signal": 1}
    store.prepare("honey", "ETH", pending)
    assert StateStore(path).read("honey", "ETH", "pending") == pending

    order = {"orderId": 100, "status": "FILLED", "executedQty": "1", "cummulativeQuoteQty": "100"}
    filled = apply_fill(state, pending, order)
    assert store.finish("honey", "ETH", filled, order, pending) is True
    assert store.finish("honey", "ETH", filled, order, pending) is False
    assert store.read("honey", "ETH", "pending") is None
    assert store.read("honey", "SOL")["quantity"] == "5"


# ---------------------------------------------------------------------------
# 3. 执行引擎与实盘适配测试
# ---------------------------------------------------------------------------


def _make_engine(
    tmp_path: Path,
    *,
    mode: str = "LIVE",
    client: FakeSpotClient | None = None,
    coins: tuple[CoinConfig, ...] | None = None,
) -> tuple[SpotVhbEngine, StateStore, FakeSpotClient, list[str]]:
    db_path = tmp_path / "spot_vhb.sqlite3"
    store = StateStore(db_path)
    fake_client = client or FakeSpotClient()
    coin_cfgs = coins or (
        CoinConfig(
            coin="ETH",
            maintain_val=Decimal("1000"),
            max_maintain_val=Decimal("1000"),
            reinvestment_rate=Decimal("0.5"),
        ),
    )
    cfg = RuntimeConfig(
        mode=mode,
        account="honey",
        coins=coin_cfgs,
        db_path=db_path,
    )
    messages: list[str] = []
    engine = SpotVhbEngine(
        cfg,
        store=store,
        client=fake_client,
        notify_fn=lambda _acc, _coin, text: messages.append(text),
        clock_fn=lambda: 366 * 86_400,
    )
    return engine, store, fake_client, messages


class TestEngineLiveFlow:
    def test_full_live_flow_commits_once_and_refreshes_balances(self, tmp_path: Path):
        engine, store, client, _ = _make_engine(tmp_path)
        store.save("honey", "ETH", funded_profit_state())

        r1 = engine.run_coin("honey", engine.cfg.coins[0])
        r2 = engine.run_coin("honey", engine.cfg.coins[0])

        assert r1.status == "filled"
        assert r2.status == "hold"
        assert client.calls == 1
        assert store.read("honey", "ETH")["target"] == "1010.00"
        assert engine.balances["USDT"] == Decimal("30")

    def test_buy_signal_repairs_cash_gap_and_preserves_other_coin_cash(self, tmp_path: Path):
        engine, store, client, _ = _make_engine(tmp_path)
        store.save("honey", "SOL", funded_profit_state())
        eth_state = funded_profit_state()
        eth_state["target"] = "1100"
        store.save("honey", "ETH", eth_state)
        client.cash = Decimal("350")
        client.funding_usdt = Decimal("1000")

        engine.run_coin("honey", engine.cfg.coins[0])

        assert client.transfers == [Decimal("450"), Decimal("70.47")]
        assert client.calls == 1
        assert store.read("honey", "ETH")["target"] == "1110.00"
        assert client.cash >= store.account_cash("honey")

    def test_buy_stops_if_confirmed_transfer_has_not_restored_spot_cash(self, tmp_path: Path):
        engine, store, client, messages = _make_engine(tmp_path)
        store.save("honey", "ETH", funded_profit_state())
        client.cash = Decimal("350")

        with patch.object(engine, "try_transfer_funding_usdt", return_value=(True, "mock transfer")) as mock_tx:
            res = engine.run_coin("honey", engine.cfg.coins[0])

        mock_tx.assert_called_once_with(Decimal("50"), only_required=True)
        assert res.status == "cash_gap_wait"
        assert client.calls == 0
        assert store.read("honey", "ETH", "pending") is None
        assert "仍比策略现金账面少" in messages[-1]

    def test_no_transfer_for_cash_gap_without_signal_or_in_dry_run(self, tmp_path: Path):
        engine, store, client, _ = _make_engine(tmp_path)
        store.save("honey", "ETH", funded_profit_state())
        client.cash = Decimal("350")

        with patch.object(engine, "try_transfer_funding_usdt") as mock_tx:
            dry_coin = CoinConfig(coin="ETH", maintain_val=Decimal("1000"), dry_run=True)
            engine.run_coin("honey", dry_coin)
            client.rows[-2][4] = "85"
            engine.run_coin("honey", engine.cfg.coins[0])

        mock_tx.assert_not_called()
        assert client.calls == 0

    def test_timeout_does_not_retry_or_raise_target(self, tmp_path: Path):
        engine, store, client, _ = _make_engine(tmp_path, client=FakeSpotClient(response="timeout"))
        store.save("honey", "ETH", funded_profit_state())

        engine.run_coin("honey", engine.cfg.coins[0])
        engine.run_coin("honey", engine.cfg.coins[0])

        assert client.calls == 1
        assert store.read("honey", "ETH")["target"] == "1000"
        assert store.read("honey", "ETH", "pending") is not None

    def test_timeout_then_recovery_books_original_fill_once(self, tmp_path: Path):
        engine, store, client, _ = _make_engine(tmp_path)
        store.save("honey", "ETH", funded_profit_state())

        orig_buy = client.market_buy
        orders: list[dict] = []

        def delayed_buy(**kwargs):
            orders.append(orig_buy(**kwargs))
            return None

        client.market_buy = delayed_buy  # type: ignore[method-assign]
        client.get_order = lambda *args, **kwargs: orders[0]  # type: ignore[method-assign]

        engine.run_coin("honey", engine.cfg.coins[0])
        assert store.read("honey", "ETH")["target"] == "1000"
        engine.run_coin("honey", engine.cfg.coins[0])
        engine.run_coin("honey", engine.cfg.coins[0])

        assert client.calls == 1
        assert store.read("honey", "ETH")["target"] == "1010.00"
        assert store.read("honey", "ETH", "pending") is None

    def test_explicit_validation_rejection_keeps_target_without_uncertain_pending(self, tmp_path: Path):
        engine, store, client, _ = _make_engine(tmp_path)
        store.save("honey", "ETH", funded_profit_state())

        def rejected_buy(**kwargs):
            client.calls += 1
            return {"code": -1013, "msg": "Filter failure: NOTIONAL"}

        client.market_buy = rejected_buy  # type: ignore[method-assign]
        engine.run_coin("honey", engine.cfg.coins[0])
        engine.run_coin("honey", engine.cfg.coins[0])

        assert client.calls == 1
        assert store.read("honey", "ETH")["target"] == "1000"
        assert store.read("honey", "ETH", "pending") is None

    def test_insufficient_exchange_balance_notifies_and_clears_rejected_intent(self, tmp_path: Path):
        engine, store, client, messages = _make_engine(tmp_path)
        store.save("honey", "ETH", funded_profit_state())
        client.market_buy = lambda **kwargs: {  # type: ignore[method-assign]
            "code": -2010,
            "msg": "Account has insufficient balance for requested action.",
        }

        res = engine.run_coin("honey", engine.cfg.coins[0])
        assert res.status == "rejected"
        assert store.read("honey", "ETH", "pending") is None
        assert store.read("honey", "ETH")["target"] == "1000"
        assert "可用余额不足" in messages[-1]

    def test_duplicate_order_rejection_remains_uncertain(self, tmp_path: Path):
        engine, store, client, messages = _make_engine(tmp_path)
        store.save("honey", "ETH", funded_profit_state())
        client.market_buy = lambda **kwargs: {  # type: ignore[method-assign]
            "code": -2010,
            "msg": "Duplicate order sent.",
        }

        res = engine.run_coin("honey", engine.cfg.coins[0])
        assert res.status == "pending_wait"
        assert store.read("honey", "ETH", "pending") is not None
        assert "待核对" in messages[-1]

    def test_no_cash_and_partial_cash_downgrade_without_raising_target(self, tmp_path: Path):
        engine, store, client, messages = _make_engine(tmp_path)
        store.save("honey", "ETH", initialize(8, 100, 1000, 0))
        client.cash = Decimal("0")
        client.funding_usdt = Decimal("0")

        engine.run_coin("honey", engine.cfg.coins[0])
        assert client.calls == 0
        assert "本轮不提交买单" in messages[-1]
        assert "计划买入 360.00U" in messages[-1]

        client.cash = Decimal("100")
        engine.run_coin("honey", engine.cfg.coins[0])
        assert client.calls == 1
        assert any("本轮缩减为 99.90U" in m for m in messages)
        assert store.read("honey", "ETH")["target"] == "1000"

    def test_notification_failure_does_not_interrupt_trading_or_leak_secret(self, tmp_path: Path, capsys):
        db_path = tmp_path / "spot_vhb.sqlite3"
        store = StateStore(db_path)
        store.save("honey", "ETH", funded_profit_state())
        client = FakeSpotClient()
        cfg = RuntimeConfig(
            mode="LIVE",
            account="honey",
            coins=(CoinConfig(coin="ETH", maintain_val=Decimal("1000"), reinvestment_rate=Decimal("0.5")),),
            wecom_webhook_url="https://example.invalid/webhook?key=secret-webhook-token",
            db_path=db_path,
        )
        engine = SpotVhbEngine(cfg, store=store, client=client, clock_fn=lambda: 366 * 86_400)

        with patch("spot_vhb_live.engine.send_wecom", side_effect=RuntimeError("secret-webhook-token")):
            engine.run_coin("honey", cfg.coins[0])

        captured = capsys.readouterr().out
        assert store.read("honey", "ETH")["target"] == "1010.00"
        assert store.read("honey", "ETH", "pending") is None
        assert "secret-webhook-token" not in captured

    def test_dry_run_has_no_orders_or_committed_state(self, tmp_path: Path):
        engine, store, client, _ = _make_engine(tmp_path, mode="DRY_RUN")
        store.save("honey", "ETH", funded_profit_state())
        before = store.read("honey", "ETH")

        res = engine.run_coin("honey", engine.cfg.coins[0])
        assert res.status == "dry_run"
        assert client.calls == 0
        assert store.read("honey", "ETH") == before
        assert store.read("honey", "ETH", "pending") is None

    def test_transferred_in_holdings_can_sell_and_realize_gain(self, tmp_path: Path):
        coin_cfg = CoinConfig(
            coin="ETH",
            maintain_val=Decimal("1000"),
            allow_sell=True,
            require_sell_reversal=False,
            no_sell_reversal_ratio=Decimal("1"),
            sell_ratio_steps=((Decimal("0"), Decimal("1")),),
        )
        client = FakeSpotClient(quantity="20", cash="400")
        engine, store, _, _ = _make_engine(tmp_path, client=client, coins=(coin_cfg,))
        store.save("honey", "ETH", funded_profit_state())

        res = engine.run_coin("honey", coin_cfg)
        assert res.status == "filled"
        state = store.read("honey", "ETH")
        assert Decimal(state["quantity"]) == Decimal("12.5")
        assert Decimal(state["cash"]) == Decimal("1000")
        m = metrics(state, 80)
        assert m["profit"] == Decimal("1000")
        assert m["profit"] == m["realized"] + m["unrealized"]

    def test_asymmetric_sell_ratio_scales_down_on_large_rise(self, tmp_path: Path):
        # 市值 1600U (+60% >= 35%) 且无卖出反转 -> 卖出比例 0.20 * 0.50 = 0.10 -> 卖 60U = 0.75 ETH
        coin_cfg = CoinConfig(
            coin="ETH",
            maintain_val=Decimal("1000"),
            allow_sell=True,
            require_sell_reversal=False,
        )
        client = FakeSpotClient(quantity="20", cash="400")
        engine, store, _, _ = _make_engine(tmp_path, client=client, coins=(coin_cfg,))
        store.save("honey", "ETH", funded_profit_state())

        res = engine.run_coin("honey", coin_cfg)
        assert res.status == "filled"
        state = store.read("honey", "ETH")
        assert Decimal(state["quantity"]) == Decimal("19.25")
        assert Decimal(state["cash"]) == Decimal("460")
        m = metrics(state, 80)
        assert m["profit"] == Decimal("1000")
        assert m["profit"] == m["realized"] + m["unrealized"]

    def test_managed_asset_fee_skipped_and_third_asset_valued(self, tmp_path: Path):
        coins = (
            CoinConfig(coin="ETH", maintain_val=Decimal("1000")),
            CoinConfig(coin="SOL", maintain_val=Decimal("1000")),
        )
        engine, _, client, _ = _make_engine(tmp_path, coins=coins)
        sol_fee_order = {
            "orderId": 100,
            "executedQty": "1",
            "fills": [{"qty": "1", "commission": ".001", "commissionAsset": "SOL"}],
        }
        assert engine.extract_fees("ETH", sol_fee_order) == (0, 0, 0)

        # 未托管的第三币种（如退役后的 BNB 或 OTHER）按 1m 收盘价折算计入 other_fee
        third_order = {
            "orderId": 101,
            "executedQty": "1",
            "transactTime": 60_001,
            "fills": [{"qty": "1", "commission": ".001", "commissionAsset": "BNB"}],
        }
        with patch.object(client, "get_klines", return_value=[[60_000, 0, 0, 0, "600"]]):
            bf, qf, of = engine.extract_fees("ETH", third_order)
        assert (bf, qf, of) == (0, 0, Decimal("0.6"))
        assert third_order["feeConversions"][0]["minute"] == 60_000

    def test_run_once_isolates_coin_exceptions_and_alerts(self, tmp_path: Path):
        coins = (
            CoinConfig(coin="ETH", maintain_val=Decimal("1000")),
            CoinConfig(coin="SOL", maintain_val=Decimal("1000")),
        )
        engine, store, _, messages = _make_engine(tmp_path, coins=coins)
        store.save("honey", "SOL", funded_profit_state())

        orig_run = engine.run_coin

        def flaky(account: str, coin_cfg: CoinConfig):
            if coin_cfg.coin == "ETH":
                raise ValueError("mock processing error")
            return orig_run(account, coin_cfg)

        with patch.object(engine, "run_coin", side_effect=flaky):
            outcomes = run_once(engine.cfg, engine=engine)

        assert [o.status for o in outcomes] == ["error", "filled"]
        assert any("本轮策略处理异常 (ValueError)" in m for m in messages)


# ---------------------------------------------------------------------------
# 4. 配置、交易所适配器、调度与 CLI 测试
# ---------------------------------------------------------------------------


class TestConfigExchangeAndCli:
    def test_load_config_isolates_spot_keys_from_futures_keys(self, tmp_path: Path, monkeypatch):
        env_file = tmp_path / ".env"
        env_file.write_text(
            "BINANCE_API_KEY=futures-key\n"
            "BINANCE_API_SECRET=futures-secret\n"
            "WECOM_WEBHOOK_URL=https://example.invalid/wecom\n"
            "SPOT_VHB_COINS=ETH:1500,SOL:1500\n"
            "SPOT_VHB_SCHEDULE_TIME=08:03\n",
            encoding="utf-8",
        )
        for k in ("SPOT_VHB_BINANCE_API_KEY", "SPOT_VHB_BINANCE_API_SECRET", "SPOT_VHB_HONEY_API_KEY", "SPOT_VHB_HONEY_API_SECRET"):
            monkeypatch.delenv(k, raising=False)

        cfg = load_config(mode_override="LIVE", env_path=env_file)
        assert cfg.mode == "LIVE"
        assert cfg.account == "honey"
        assert [c.coin for c in cfg.coins] == ["ETH", "SOL"]
        assert [c.maintain_val for c in cfg.coins] == [Decimal("1500"), Decimal("1500")]
        # 绝不隐式回退到合约主账户密钥
        assert cfg.binance_api_key == ""
        assert cfg.binance_api_secret == ""
        assert cfg.wecom_webhook_url == "https://example.invalid/wecom"

    def test_parse_coins_and_schedule_validation(self):
        assert parse_schedule_time("8:03") == "08:03"
        with pytest.raises(ValueError):
            parse_schedule_time("25:00")
        with pytest.raises(ValueError):
            parse_coins_spec("DOGE:100")

    def test_compute_next_trigger_bj_time(self):
        before = datetime(2026, 12, 30, 8, 2, 0, tzinfo=DISPLAY_ZONE)
        after = datetime(2026, 12, 30, 8, 3, 0, tzinfo=DISPLAY_ZONE)
        assert compute_next_trigger("08:03", before) == datetime(2026, 12, 30, 8, 3, 0, tzinfo=DISPLAY_ZONE)
        assert compute_next_trigger("08:03", after) == datetime(2026, 12, 31, 8, 3, 0, tzinfo=DISPLAY_ZONE)

    def test_binance_order_params_and_no_retry_post(self):
        client = BinanceSpotClient("dummy-key", "dummy-secret")
        assert format_decimal_param(Decimal("0.00001000")) == "0.00001"
        assert format_decimal_param("25.00") == "25"

        with patch.object(client, "get_server_time", return_value=1_700_000_000_000), \
             patch.object(client, "_request_post", return_value={"orderId": 1}) as post:
            client.market_buy(quote_order_qty="25.00", symbol="ETHUSDT", client_order_id="vhb-test-id")
            args, kwargs = post.call_args
            assert args[0] == "/api/v3/order"
            assert kwargs["return_error"] is True
            assert kwargs["params"]["newClientOrderId"] == "vhb-test-id"
            assert kwargs["params"]["newOrderRespType"] == "FULL"
            assert kwargs["params"]["quoteOrderQty"] == "25"

    def test_status_cli_reads_existing_sqlite_schema(self, tmp_path: Path, capsys):
        db_path = tmp_path / "spot_vhb.sqlite3"
        store = StateStore(db_path)
        store.save("honey", "ETH", funded_profit_state(), "opening_mark")
        cfg = RuntimeConfig(mode="LIVE", account="honey", db_path=db_path)

        cmd_status(cfg, refresh=False)
        out = capsys.readouterr().out
        assert "ETH" in out
        assert "1000.00" in out
        assert "opening_mark" in out
        assert "已兑现" not in out

    def test_simplified_constant_target_buy_only_behavior(self, tmp_path: Path, monkeypatch):
        """默认配置：恒定 1800U、缺口≥200U 且前阴后阳补仓、高于不卖出、通知无已兑现。"""
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        for k in (
            "SPOT_VHB_COINS",
            "SPOT_VHB_REINVESTMENT_RATE",
            "SPOT_VHB_ALLOW_SELL",
            "SPOT_VHB_BUY_TRIGGER_GAP_USDT",
        ):
            monkeypatch.delenv(k, raising=False)
        default_cfg = load_config(env_path=env_file)
        assert [
            (c.coin, c.maintain_val, c.buy_trigger_gap_usdt, c.reinvestment_rate, c.allow_sell)
            for c in default_cfg.coins
        ] == [
            ("ETH", Decimal("1800"), Decimal("200"), Decimal("0"), False),
            ("SOL", Decimal("1800"), Decimal("200"), Decimal("0"), False),
        ]

        # 1) 高于目标 1800U 时不卖出（即使出现卖出反转）
        sell_rows = make_daily_rows()
        sell_rows[-3][1], sell_rows[-3][4] = "90", "105"  # previous 阳线
        sell_rows[-2][1], sell_rows[-2][4] = "105", "95"  # current 阴线（卖出反转）
        sell_rows[-1][4] = "100"
        coin_cfg = CoinConfig(coin="ETH", maintain_val=Decimal("1800"))
        client_high = FakeSpotClient(quantity="25", cash="400", rows=sell_rows)
        engine_high, store_high, _, msgs_high = _make_engine(
            tmp_path / "high", client=client_high, coins=(coin_cfg,)
        )
        old_st = funded_profit_state()
        old_st["target"] = "1500"
        store_high.save("honey", "ETH", old_st)
        res_high = engine_high.run_coin("honey", coin_cfg)
        assert res_high.status == "hold"
        assert client_high.calls == 0
        assert store_high.read("honey", "ETH")["target"] == "1800"
        assert all("已兑现" not in m for m in msgs_high)

        # 2) 低于目标但缺口 < 200U（21 * 80 = 1680U，缺口 120U < 200U），即使前阴后阳也不补仓
        client_small_gap = FakeSpotClient(quantity="21", cash="500")
        engine_small, store_small, _, _ = _make_engine(
            tmp_path / "small_gap", client=client_small_gap, coins=(coin_cfg,)
        )
        old_st_small = funded_profit_state()
        old_st_small["target"] = "1500"
        store_small.save("honey", "ETH", old_st_small)
        res_small = engine_small.run_coin("honey", coin_cfg)
        assert res_small.status == "hold"
        assert client_small_gap.calls == 0

        # 3) 低于目标且缺口 >= 200U（20 * 80 = 1600U，缺口 200U）+ 前阴后阳 -> 补仓至 1800U，目标保持恒定 1800U
        client_low = FakeSpotClient(quantity="20", cash="500")
        engine_low, store_low, _, msgs_low = _make_engine(
            tmp_path / "low", client=client_low, coins=(coin_cfg,)
        )
        old_st2 = funded_profit_state()
        old_st2["target"] = "1500"
        store_low.save("honey", "ETH", old_st2)
        res_low = engine_low.run_coin("honey", coin_cfg)
        assert res_low.status == "filled"
        assert client_low.calls == 1
        assert store_low.read("honey", "ETH")["target"] == "1800"
        assert all("已兑现" not in m for m in msgs_low)
