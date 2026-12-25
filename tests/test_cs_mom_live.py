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


def test_wecom_empty_webhook_returns_false() -> None:
    from cs_mom_live.notify import send_wecom

    assert send_wecom("", "测试标题", ["行1"]) is False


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



