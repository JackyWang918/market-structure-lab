"""方向 2（cs_mom_live）核心策略逻辑与持久化单元测试。"""

from __future__ import annotations

from pathlib import Path

from cs_mom_live.storage import OpenLeg, close_leg_and_record, get_realized_summary, load_open_legs, upsert_open_leg
from cs_mom_live.strategy import (
    CoinCandidate,
    calc_unrealized_pnl,
    compute_stop_price,
    is_stop_triggered,
    select_rebalance_actions,
)


def _make_candidates(n: int = 16, bad_short_sym: str | None = None) -> list[CoinCandidate]:
    # S00 最强 (+30%) -> S15 最弱 (-30%)
    out = []
    for i in range(n):
        sym = f"S{i:02d}USDT"
        mom = 0.30 - i * (0.60 / max(1, n - 1))
        fr = -0.0025 if sym == bad_short_sym else 0.0001
        out.append(
            CoinCandidate(
                symbol=sym,
                vol_rank=15 + i,
                vol_30d_usd=1e8,
                mom_14d=mom,
                mark_price=10.0,
                last_funding_rate=fr,
            )
        )
    return out


def test_initial_selection_and_funding_shield() -> None:
    cands = _make_candidates(16, bad_short_sym="S15USDT")
    dec = select_rebalance_actions(cands, {}, k_legs=5, rank_buffer=5, short_min_funding_8h=-0.001)
    assert dec.target_longs == ("S00USDT", "S01USDT", "S02USDT", "S03USDT", "S04USDT")
    # S15USDT 因极端负资费被屏蔽，空头顺延取 S14~S10
    assert "S15USDT" in dec.skipped_funding_shorts
    assert dec.target_shorts == ("S14USDT", "S13USDT", "S12USDT", "S11USDT", "S10USDT")
    assert len(dec.to_open) == 10
    assert len(dec.to_close) == 0


def test_rank_buffer_prevents_churn() -> None:
    cands = _make_candidates(20)
    # 假设原本持多 S07USDT（当前排第 8，仍在 Top 10 缓冲带内）与 S12USDT（跌出前 10）
    active = {
        "S00USDT": "LONG",
        "S01USDT": "LONG",
        "S02USDT": "LONG",
        "S07USDT": "LONG",
        "S12USDT": "LONG",
        "S19USDT": "SHORT",
        "S18USDT": "SHORT",
        "S17USDT": "SHORT",
        "S16USDT": "SHORT",
        "S15USDT": "SHORT",
    }
    dec = select_rebalance_actions(cands, active, k_legs=5, rank_buffer=5)
    assert "S07USDT" in dec.target_longs
    assert "S12USDT" not in dec.target_longs
    assert any(sym == "S12USDT" and reason == "RANK_DROP" for sym, _, reason in dec.to_close)
    assert ("S03USDT", "LONG") in dec.to_open


def test_emergency_stop_and_pnl() -> None:
    sl_long = compute_stop_price("LONG", 100.0, 0.20)
    assert abs(sl_long - 80.0) < 1e-9
    assert not is_stop_triggered("LONG", 81.0, sl_long)
    assert is_stop_triggered("LONG", 79.9, sl_long)

    sl_short = compute_stop_price("SHORT", 100.0, 0.20)
    assert abs(sl_short - 120.0) < 1e-9
    assert not is_stop_triggered("SHORT", 119.0, sl_short)
    assert is_stop_triggered("SHORT", 120.5, sl_short)

    assert abs(calc_unrealized_pnl("LONG", 100.0, 110.0, 1.0) - 10.0) < 1e-9
    assert abs(calc_unrealized_pnl("SHORT", 100.0, 90.0, 1.0) - 10.0) < 1e-9


def test_storage_roundtrip(tmp_path: Path) -> None:
    db_file = tmp_path / "test_cs_mom.sqlite3"
    leg = OpenLeg(
        symbol="TAOUSDT",
        side="LONG",
        entry_price=500.0,
        stop_price=400.0,
        notional_usd=100.0,
        qty=0.2,
        opened_at="2026-12-23T10:00:00+00:00",
        entry_mom_14d=0.25,
        entry_vol_rank=18,
        funding_pnl_usd=0.05,
        last_mark_price=550.0,
        unrealized_pnl_usd=10.0,
    )
    upsert_open_leg(leg, path=db_file)
    loaded = load_open_legs(path=db_file)
    assert "TAOUSDT" in loaded

    net = close_leg_and_record(leg, 550.0, "2026-12-23T18:00:00+00:00", 0.0005, "RANK_DROP", path=db_file)
    # gross = +10.0, funding = +0.05, fee = (500+550)*0.2*0.0005 = 0.105 -> net = 9.945
    assert abs(net - 9.945) < 1e-6
    assert len(load_open_legs(path=db_file)) == 0
    summary = get_realized_summary(path=db_file)
    assert summary["count"] == 1.0
    assert summary["wins"] == 1.0


def test_wecom_empty_webhook_returns_false(monkeypatch) -> None:
    from cs_mom_live.notify import send_wecom

    called = []

    class _Resp:
        status_code = 200

    def _fake_post(*args, **kwargs):
        called.append((args, kwargs))
        return _Resp()

    monkeypatch.setattr("cs_mom_live.notify.requests.post", _fake_post)

    assert send_wecom("", "测试标题", ["行1"], mode="LIVE") is False
    # 模拟盘（DRY_RUN）静默跳过企业微信发送
    assert send_wecom("https://example.invalid/hook", "测试标题", ["行1"], mode="DRY_RUN") is False
    assert called == []
    # 实盘（LIVE）正常发送
    assert send_wecom("https://example.invalid/hook", "测试标题", ["行1"], mode="LIVE") is True
    assert len(called) == 1


def test_effective_leverage_clamps_to_exchange_cap() -> None:
    from cs_mom_live.exchange import resolve_effective_leverage

    caps = {"HOMEUSDT": 5, "RIVERUSDT": 20, "SKYAIUSDT": 8}
    assert resolve_effective_leverage(10, caps, "HOMEUSDT") == 5
    assert resolve_effective_leverage(10, caps, "RIVERUSDT") == 10
    assert resolve_effective_leverage(10, caps, "SKYAIUSDT") == 8
    assert resolve_effective_leverage(10, caps, "UNKNOWNUSDT") == 10


def test_pool_exit_rank_buffer_in_exchange_selection() -> None:
    from cs_mom_live.exchange import _select_pool_candidates

    # 构造 55 个币按 30d 成交额递减（R01USDT 为第 1 名，R55USDT 为第 55 名）
    raw_stats = [
        (f"R{rank:02d}USDT", float(1000 - rank), 0.0, 1.0, 0.0001)
        for rank in range(1, 56)
    ]
    # 已持仓覆盖：R12（进入 H3b Top12 必须踢出）、R14（上界缓冲保留）、R48（下界缓冲保留）、R51（超出下界踢出）
    active = {"R12USDT", "R14USDT", "R48USDT", "R51USDT"}
    selected = _select_pool_candidates(
        raw_stats,
        rank_min=15,
        rank_max=45,
        pool_exit_rank_min=13,
        pool_exit_rank_max=50,
        active_symbols=active,
    )
    by_sym = {c.symbol: c for c in selected}

    # 入池区间 15~45 共 31 个，全部 in_entry_pool=True
    entry_syms = [c.symbol for c in selected if c.in_entry_pool]
    assert len(entry_syms) == 31
    assert "R15USDT" in entry_syms and "R45USDT" in entry_syms

    # 缓冲带内已持仓被保留且标记 in_entry_pool=False
    assert "R14USDT" in by_sym and by_sym["R14USDT"].in_entry_pool is False
    assert "R48USDT" in by_sym and by_sym["R48USDT"].in_entry_pool is False

    # 未持仓的缓冲带币（如 R13/R46）不进入候选；超界的已持仓（R12/R51）被剔除
    assert "R13USDT" not in by_sym
    assert "R46USDT" not in by_sym
    assert "R12USDT" not in by_sym
    assert "R51USDT" not in by_sym


def test_pool_buffer_candidate_can_hold_but_never_open_or_flip() -> None:
    cands = _make_candidates(20)
    # 模拟 FIGHTUSDT 暂时滑到 Rank 14（仅出池缓冲），但 14d 动量 -35% 仍极弱
    cands.append(
        CoinCandidate(
            symbol="FIGHTUSDT",
            vol_rank=14,
            vol_30d_usd=5e9,
            mom_14d=-0.35,
            mark_price=0.02,
            last_funding_rate=0.0001,
            in_entry_pool=False,
        )
    )
    # 模拟一个不在持仓的缓冲带极强币，绝对不能新开多
    cands.append(
        CoinCandidate(
            symbol="BUFNEWUSDT",
            vol_rank=13,
            vol_30d_usd=5.5e9,
            mom_14d=0.90,
            mark_price=1.0,
            last_funding_rate=0.0001,
            in_entry_pool=False,
        )
    )
    # 模拟原空头在缓冲带内但动量反转为 +80%：应平空，且不能反手新开多
    cands.append(
        CoinCandidate(
            symbol="BUFFLIPUSDT",
            vol_rank=48,
            vol_30d_usd=1e7,
            mom_14d=0.80,
            mark_price=1.0,
            last_funding_rate=0.0001,
            in_entry_pool=False,
        )
    )

    active = {
        "S00USDT": "LONG",
        "S01USDT": "LONG",
        "S02USDT": "LONG",
        "S03USDT": "LONG",
        "S04USDT": "LONG",
        "FIGHTUSDT": "SHORT",
        "BUFFLIPUSDT": "SHORT",
        "S19USDT": "SHORT",
        "S18USDT": "SHORT",
        "S17USDT": "SHORT",
    }
    dec = select_rebalance_actions(cands, active, k_legs=5, rank_buffer=5)

    # FIGHTUSDT 继续持有空单，不被误踢
    assert "FIGHTUSDT" in dec.target_shorts
    assert ("FIGHTUSDT", "SHORT") in dec.to_hold

    # BUFNEWUSDT 不在入池区间，即使 14d 涨幅最高也不能新开多
    assert "BUFNEWUSDT" not in dec.target_longs

    # BUFFLIPUSDT 动量反转应平空，且因为不在入池区间禁止反手开多
    assert "BUFFLIPUSDT" not in dec.target_shorts
    assert "BUFFLIPUSDT" not in dec.target_longs
    assert any(sym == "BUFFLIPUSDT" and reason == "RANK_DROP" for sym, _, reason in dec.to_close)


class _FakeLiveClient:
    """用于全链路单测的假币安实盘客户端（记录所有下单/撤单/杠杆调用）。"""

    def __init__(self, *, avail_usdt: float = 800.0, initial_positions: dict | None = None) -> None:
        from decimal import Decimal
        from cs_mom_live.exchange import SymbolFilter

        self.avail_usdt = avail_usdt
        self.positions: dict[tuple[str, str], dict] = dict(initial_positions or {})
        self.opened: list[dict] = []
        self.closed: list[dict] = []
        self.sl_placed: list[dict] = []
        self.sl_canceled: list[str] = []
        self.settings_called: list[tuple[str, str, int]] = []
        self.close_prices: dict[str, float] = {}
        self._sf = SymbolFilter(
            step_size=Decimal("0.1"),
            tick_size=Decimal("0.01"),
            min_notional=5.0,
            min_qty=Decimal("0.1"),
        )
        self._oid = 1000
        self._aid = 9000

    def get_symbol_filter(self, symbol: str):
        return self._sf

    def get_max_leverage(self, symbol: str, default_max: int = 10) -> int:
        return 5 if symbol == "S01USDT" else 10

    def get_account_summary(self) -> dict[str, float]:
        return {
            "wallet_balance": self.avail_usdt + 100.0,
            "available_balance": self.avail_usdt,
            "margin_balance": self.avail_usdt + 100.0,
            "unrealized_pnl": 0.0,
        }

    def get_all_positions(self) -> dict[tuple[str, str], dict]:
        return dict(self.positions)

    def has_any_position(self, symbol: str, positions_cache: dict | None = None) -> bool:
        pm = positions_cache if positions_cache is not None else self.positions
        return any(s == symbol for (s, _) in pm)

    def ensure_symbol_settings(self, symbol: str, margin_type: str, target_leverage: int) -> int:
        eff = min(target_leverage, self.get_max_leverage(symbol, target_leverage))
        self.settings_called.append((symbol, margin_type, eff))
        return eff

    def place_market_open(self, *, symbol: str, side: str, quantity, client_order_id: str) -> dict:
        self._oid += 1
        px = 10.05 if side == "LONG" else 9.95
        self.positions[(symbol, side)] = {
            "symbol": symbol,
            "side": side,
            "qty": quantity,
            "entry_price": px,
            "mark_price": px,
            "unrealized_pnl": 0.0,
        }
        rec = {"symbol": symbol, "side": side, "qty": quantity, "avg_price": px, "order_id": str(self._oid)}
        self.opened.append(rec)
        return {"order_id": str(self._oid), "avg_price": px, "executed_qty": quantity}

    def place_market_close(self, *, symbol: str, side: str, quantity, client_order_id: str) -> dict:
        self._oid += 1
        px = self.close_prices.get(symbol, 10.5)
        pos = self.positions.get((symbol, side))
        if pos is not None:
            rem = pos["qty"] - quantity
            if rem > 0:
                pos["qty"] = rem
            else:
                self.positions.pop((symbol, side), None)
        rec = {"symbol": symbol, "side": side, "qty": quantity, "avg_price": px, "order_id": str(self._oid)}
        self.closed.append(rec)
        return {"order_id": str(self._oid), "avg_price": px, "executed_qty": quantity}

    def place_sl_stop_market(self, *, symbol: str, side: str, quantity, stop_price: float, client_order_id: str) -> dict:
        self._aid += 1
        sp = round(stop_price, 2)
        rec = {"symbol": symbol, "side": side, "qty": quantity, "stop_price": sp, "order_id": str(self._aid)}
        self.sl_placed.append(rec)
        return {"order_id": str(self._aid), "stop_price": sp}

    def cancel_algo_order(self, order_id: str | None) -> bool:
        if not order_id:
            return False
        self.sl_canceled.append(str(order_id))
        return True

    def fetch_recent_close_price(self, symbol: str, pos_side: str, start_time_ms: int) -> float | None:
        return self.close_prices.get(symbol)


def test_load_config_live_uses_separate_db_path(tmp_path: Path) -> None:
    from cs_mom_live.config import DB_PATH, LIVE_DB_PATH, load_config

    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    cfg_dry = load_config("DRY_RUN", env_path=env_file)
    cfg_live = load_config("LIVE", env_path=env_file)
    assert cfg_dry.is_live is False
    assert cfg_live.is_live is True
    assert cfg_dry.db_path == DB_PATH
    assert cfg_live.db_path == LIVE_DB_PATH
    assert cfg_dry.db_path != cfg_live.db_path


def test_live_initial_open_collision_and_margin_guard(tmp_path: Path, monkeypatch) -> None:
    from decimal import Decimal
    import json
    from cs_mom_live.config import RuntimeConfig
    from cs_mom_live.engine import run_rebalance_cycle
    from cs_mom_live.storage import get_state

    cands = _make_candidates(16)
    monkeypatch.setattr("cs_mom_live.engine.fetch_ranked_candidates", lambda cfg, active_symbols=None: cands)
    monkeypatch.setattr(
        "cs_mom_live.engine.fetch_premium_index_map",
        lambda: {c.symbol: (c.mark_price, c.last_funding_rate) for c in cands},
    )
    monkeypatch.setattr("cs_mom_live.engine.send_wecom", lambda *a, **kw: False)

    # S00USDT 已被主账户其他策略占用（防撞必须跳过，且不得改动它的杠杆/保证金）
    fake = _FakeLiveClient(
        avail_usdt=165.0,  # 扣安全垫 120U 后仅剩 45U 可用保证金
        initial_positions={
            ("S00USDT", "LONG"): {"symbol": "S00USDT", "side": "LONG", "qty": Decimal("5.0"), "entry_price": 10.0, "mark_price": 10.0, "unrealized_pnl": 0.0}
        },
    )
    cfg = RuntimeConfig(
        mode="LIVE",
        k_legs=3,
        leg_notional_usd=100.0,
        target_leverage=10,
        margin_type="CROSSED",
        min_avail_usdt=120.0,
        db_path=tmp_path / "cs_mom_real.sqlite3",
    )

    res = run_rebalance_cycle(cfg, force=True, live_client=fake)
    assert "S00USDT" in res["skipped_collision"]
    assert all(sym != "S00USDT" for sym, _, _ in fake.settings_called)
    assert all(o["symbol"] != "S00USDT" for o in fake.opened)

    # S01USDT 最高杠杆 5x 占 20U 保证金，随后每腿 10x 占 10U：20 + 10 + 10 = 40U <= 45U，后续腿因安全垫跳过
    assert len(fake.opened) == 3
    assert len(fake.sl_placed) == 3
    assert len(res["skipped_margin"]) == 2

    legs = load_open_legs(cfg.db_path)
    assert len(legs) == 3
    assert legs["S01USDT"].leverage == 5
    assert legs["S01USDT"].sl_order_id != ""
    meta = json.loads(get_state("runtime_meta", path=cfg.db_path))
    assert meta["mode"] == "LIVE"
    assert meta["margin_type"] == "CROSSED"


def test_live_poll_exchange_stop_loss_and_backfill_sl(tmp_path: Path, monkeypatch) -> None:
    from decimal import Decimal
    from cs_mom_live.config import RuntimeConfig
    from cs_mom_live.engine import poll_once

    db_file = tmp_path / "cs_mom_real.sqlite3"
    # A 腿：交易所端已止损平仓；B 腿：仍在持仓但缺失 sl_order_id；C 腿：价格穿破止损超 0.5% 触发兜底
    upsert_open_leg(
        OpenLeg(
            symbol="AAAUSDT",
            side="LONG",
            entry_price=10.0,
            stop_price=8.0,
            notional_usd=100.0,
            qty=10.0,
            opened_at="2026-12-29T00:00:00+00:00",
            entry_mom_14d=0.5,
            entry_vol_rank=20,
            sl_order_id="algo_aaa",
        ),
        path=db_file,
    )
    upsert_open_leg(
        OpenLeg(
            symbol="BBBUSDT",
            side="SHORT",
            entry_price=10.0,
            stop_price=12.0,
            notional_usd=100.0,
            qty=10.0,
            opened_at="2026-12-29T00:00:00+00:00",
            entry_mom_14d=-0.4,
            entry_vol_rank=25,
            sl_order_id="",
        ),
        path=db_file,
    )
    upsert_open_leg(
        OpenLeg(
            symbol="CCCUSDT",
            side="LONG",
            entry_price=10.0,
            stop_price=8.0,
            notional_usd=100.0,
            qty=10.0,
            opened_at="2026-12-29T00:00:00+00:00",
            entry_mom_14d=0.3,
            entry_vol_rank=30,
            sl_order_id="algo_ccc",
        ),
        path=db_file,
    )

    fake = _FakeLiveClient(
        initial_positions={
            ("BBBUSDT", "SHORT"): {"symbol": "BBBUSDT", "side": "SHORT", "qty": Decimal("10.0"), "entry_price": 10.0, "mark_price": 9.5, "unrealized_pnl": 5.0},
            ("CCCUSDT", "LONG"): {"symbol": "CCCUSDT", "side": "LONG", "qty": Decimal("10.0"), "entry_price": 10.0, "mark_price": 7.9, "unrealized_pnl": -21.0},
        }
    )
    fake.close_prices["AAAUSDT"] = 7.98
    fake.close_prices["CCCUSDT"] = 7.89

    monkeypatch.setattr(
        "cs_mom_live.engine.fetch_premium_index_map",
        lambda: {"AAAUSDT": (7.95, 0.0), "BBBUSDT": (9.5, 0.0), "CCCUSDT": (7.9, 0.0)},
    )
    monkeypatch.setattr("cs_mom_live.engine.send_wecom", lambda *a, **kw: False)

    cfg = RuntimeConfig(mode="LIVE", db_path=db_file)
    poll_once(cfg, live_client=fake)

    legs = load_open_legs(db_file)
    assert "AAAUSDT" not in legs
    assert "CCCUSDT" not in legs
    assert "BBBUSDT" in legs
    assert legs["BBBUSDT"].sl_order_id != ""
    assert abs(legs["BBBUSDT"].unrealized_pnl_usd - 5.0) < 1e-6
    assert "algo_aaa" in fake.sl_canceled
    assert "algo_ccc" in fake.sl_canceled
    assert any(c["symbol"] == "CCCUSDT" for c in fake.closed)

    summary = get_realized_summary(db_file)
    assert summary["count"] == 2.0


def test_long_entry_overheat_cap_skips_new_but_keeps_held() -> None:
    cands = _make_candidates(16)
    # S00USDT 已持多头且 14d 涨幅飙到 +800%（老仓不受 CAP 约束，继续持有）
    cands[0] = CoinCandidate("S00USDT", 15, 1e8, 8.0, 10.0, 0.0001)
    # S01USDT 未持仓但 14d 涨幅 +350% > +200%（新开多应被屏蔽，顺延选 S02~S05）
    cands[1] = CoinCandidate("S01USDT", 16, 1e8, 3.5, 10.0, 0.0001)

    dec = select_rebalance_actions(
        cands,
        active_positions={"S00USDT": "LONG"},
        k_legs=5,
        rank_buffer=5,
        max_long_entry_mom_14d=2.0,
    )
    assert "S00USDT" in dec.target_longs
    assert ("S00USDT", "LONG") in dec.to_hold
    assert "S01USDT" not in dec.target_longs
    assert "S01USDT" in dec.skipped_overheat_longs
    assert "S05USDT" in dec.target_longs


def test_compute_long_trim_qty_and_storage_conservation(tmp_path: Path) -> None:
    from cs_mom_live.storage import trim_leg_and_record
    from cs_mom_live.strategy import compute_long_trim_qty

    # 未到 2x（190U < 200U）不触发
    assert compute_long_trim_qty("LONG", 10.0, 19.0, 100.0, 2.0) == 0.0
    # 空头不触发
    assert compute_long_trim_qty("SHORT", 10.0, 25.0, 100.0, 2.0) == 0.0
    # 涨到 2.5x（10 枚 * 25U = 250U >= 200U），保留 100U/25U = 4 枚，减仓 6 枚
    trim_qty = compute_long_trim_qty("LONG", 10.0, 25.0, 100.0, 2.0)
    assert abs(trim_qty - 6.0) < 1e-9

    db_file = tmp_path / "trim_test.sqlite3"
    leg = OpenLeg(
        symbol="MAGMAUSDT",
        side="LONG",
        entry_price=10.0,
        stop_price=8.0,
        notional_usd=100.0,
        qty=10.0,
        opened_at="2026-12-29T08:00:00+00:00",
        entry_mom_14d=1.2,
        entry_vol_rank=20,
        leverage=10,
        margin_usd=10.0,
        funding_pnl_usd=-1.0,
        last_mark_price=25.0,
        unrealized_pnl_usd=150.0,
        sl_order_id="algo_old",
    )
    upsert_open_leg(leg, path=db_file)

    net = trim_leg_and_record(
        leg,
        trim_qty=6.0,
        exit_price=25.0,
        closed_at="2026-12-30T00:00:00+00:00",
        taker_fee_rate=0.0005,
        reason="PROFIT_TRIM_2X",
        new_sl_order_id="algo_new",
        path=db_file,
    )
    # gross = (25-10)*6 = 90.0; funding = -1.0 * 0.6 = -0.6; fee = (10+25)*6*0.0005 = 0.105 -> net = 89.295
    assert abs(net - 89.295) < 1e-6

    reloaded = load_open_legs(db_file)["MAGMAUSDT"]
    assert abs(reloaded.qty - 4.0) < 1e-9
    assert abs(reloaded.notional_usd - 40.0) < 1e-9
    assert abs(reloaded.funding_pnl_usd - (-0.4)) < 1e-9
    assert abs(reloaded.unrealized_pnl_usd - 60.0) < 1e-9
    assert reloaded.entry_price == 10.0
    assert reloaded.stop_price == 8.0
    assert reloaded.sl_order_id == "algo_new"

    # 总盈亏守恒校验：抽利前 150 - 1 = 149；抽利后 realized(89.295) + unreal(60) + rem_funding(-0.4) + fee(0.105) = 149.0
    summary = get_realized_summary(db_file)
    assert abs((summary["net"] + reloaded.unrealized_pnl_usd + reloaded.funding_pnl_usd + summary["fee"]) - 149.0) < 1e-6


def test_live_rebalance_trims_overgrown_long_and_replaces_sl(tmp_path: Path, monkeypatch) -> None:
    from decimal import Decimal
    from cs_mom_live.config import RuntimeConfig
    from cs_mom_live.engine import run_rebalance_cycle

    db_file = tmp_path / "cs_mom_real_trim.sqlite3"
    # 已持多头 S00USDT：原 10 枚 @ 10U（100U），现涨至 25U（250U >= 2.0x），应平掉 6 枚落袋并重挂 4 枚止损
    upsert_open_leg(
        OpenLeg(
            symbol="S00USDT",
            side="LONG",
            entry_price=10.0,
            stop_price=8.0,
            notional_usd=100.0,
            qty=10.0,
            opened_at="2026-12-29T00:00:00+00:00",
            entry_mom_14d=0.5,
            entry_vol_rank=15,
            leverage=10,
            margin_usd=10.0,
            sl_order_id="algo_s00_old",
        ),
        path=db_file,
    )

    cands = _make_candidates(16)
    cands[0] = CoinCandidate("S00USDT", 15, 1e8, 3.5, 25.0, 0.0001)  # 老仓 14d=+350% 继续持有并抽利
    cands[1] = CoinCandidate("S01USDT", 16, 1e8, 2.8, 10.0, 0.0001)  # 未持仓 +280% > +200% 应被过热屏蔽

    monkeypatch.setattr("cs_mom_live.engine.fetch_ranked_candidates", lambda cfg, active_symbols=None: cands)
    monkeypatch.setattr(
        "cs_mom_live.engine.fetch_premium_index_map",
        lambda: {c.symbol: (c.mark_price, c.last_funding_rate) for c in cands},
    )
    monkeypatch.setattr("cs_mom_live.engine.send_wecom", lambda *a, **kw: False)

    fake = _FakeLiveClient(
        avail_usdt=800.0,
        initial_positions={
            ("S00USDT", "LONG"): {
                "symbol": "S00USDT",
                "side": "LONG",
                "qty": Decimal("10.0"),
                "entry_price": 10.0,
                "mark_price": 25.0,
                "unrealized_pnl": 150.0,
            }
        },
    )
    fake.close_prices["S00USDT"] = 25.0

    cfg = RuntimeConfig(
        mode="LIVE",
        k_legs=3,
        leg_notional_usd=100.0,
        max_long_entry_mom_14d=2.0,
        long_trim_trigger_mult=2.0,
        db_path=db_file,
    )

    res = run_rebalance_cycle(cfg, force=True, live_client=fake)
    assert res["trimmed"] == 1
    assert "S01USDT" in res["skipped_overheat"]
    assert "algo_s00_old" in fake.sl_canceled
    # 确认 S00USDT 市价减仓 6.0 枚，并重挂了 4.0 枚的新止损单（止损价仍为 8.0）
    s00_closes = [c for c in fake.closed if c["symbol"] == "S00USDT"]
    assert len(s00_closes) == 1
    assert abs(float(s00_closes[0]["qty"]) - 6.0) < 1e-9
    s00_sls = [s for s in fake.sl_placed if s["symbol"] == "S00USDT"]
    assert len(s00_sls) == 1
    assert abs(float(s00_sls[0]["qty"]) - 4.0) < 1e-9
    assert abs(float(s00_sls[0]["stop_price"]) - 8.0) < 1e-9

    legs = load_open_legs(db_file)
    assert "S01USDT" not in legs
    assert abs(legs["S00USDT"].qty - 4.0) < 1e-9
    assert legs["S00USDT"].sl_order_id != "" and legs["S00USDT"].sl_order_id != "algo_s00_old"
    assert get_realized_summary(db_file)["count"] == 1.0




