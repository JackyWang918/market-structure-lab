"""A/B dual virtual ledgers for 12-pair real-time orderbook Maker vs 5m-close Taker benchmark.

Ledger A (`ledger_a_maker_hedge`):
  - Places Post-Only Maker limit quote on the higher-volatility leg at top-of-book.
  - Strictly requires opposite-side penetration (`best_ask <= bid` or `best_bid >= ask`) to fill.
  - Waits `hedge_delay_ms` (default 400ms) after Maker fill, then executes Taker hedge on the
    other leg and records exact `leg_risk_bps`.
  - Exits TP via Maker-first (30s timeout -> Taker fallback); exits Hard SL / 24h TimeStop via Taker.

Ledger B (`ledger_b_kline_taker`):
  - Evaluates the exact same 12-pair universe and signal thresholds strictly on 5m bar closes.
  - Executes both legs immediately via Taker at live opposite BBO prices (apples-to-apples benchmark).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import PairsSimConfig
from .tracker import MultiSymbolTracker, PairSignal, SymbolState


@dataclass
class PendingMakerOrder:
    pair_key: str
    sym_a: str
    sym_b: str
    sector: str
    phase: str               # "ENTRY" | "EXIT"
    direction: int           # +1 LONG spread, -1 SHORT spread
    beta: float
    maker_leg: str           # "A" | "B"
    maker_symbol: str
    maker_side: str          # "BUY" | "SELL"
    quote_price: float
    notional_a: float
    notional_b: float
    placed_ts_ms: int
    z_at_place: float


@dataclass
class PendingHedgeOrder:
    pair_key: str
    sym_a: str
    sym_b: str
    sector: str
    phase: str               # "ENTRY" | "EXIT"
    direction: int
    beta: float
    maker_leg: str
    maker_fill_px: float
    maker_fill_ts_ms: int
    hedge_symbol: str
    hedge_side: str          # "BUY" | "SELL"
    hedge_ref_px: float      # Hedge leg opposite BBO at the exact instant Maker filled
    hedge_due_ms: int
    notional_a: float
    notional_b: float
    z_at_trigger: float


@dataclass
class PairPosition:
    pair_key: str
    sym_a: str
    sym_b: str
    sector: str
    direction: int           # +1 = Long A / Short B; -1 = Short A / Long B
    beta: float
    higher_vol_leg: str
    entry_ts_ms: int
    entry_z: float
    entry_pa: float
    entry_pb: float
    qty_a: float
    qty_b: float
    notional_a: float
    notional_b: float
    entry_fees: float
    entry_mode: str
    entry_leg_risk_bps: float = 0.0
    funding_pnl: float = 0.0
    last_funding_a_ms: int = 0
    last_funding_b_ms: int = 0

    def mtm_price_pnl(self, sa: SymbolState, sb: SymbolState) -> float:
        """Conservative MTM PnL using opposite BBO liquidation prices."""
        dir_a = self.direction
        dir_b = -self.direction
        mark_a = sa.best_bid if dir_a > 0 else sa.best_ask
        mark_b = sb.best_bid if dir_b > 0 else sb.best_ask
        if mark_a <= 0 or mark_b <= 0:
            return 0.0
        return dir_a * self.qty_a * (mark_a - self.entry_pa) + dir_b * self.qty_b * (mark_b - self.entry_pb)


def _opp_price(st: SymbolState, side: str) -> float:
    return st.best_ask if side == "BUY" else st.best_bid


def _top_maker_price(st: SymbolState, side: str) -> float:
    return st.best_bid if side == "BUY" else st.best_ask


def _leg_risk_bps(side: str, ref_px: float, exec_px: float) -> float:
    if ref_px <= 0 or exec_px <= 0:
        return 0.0
    if side == "BUY":
        return (ref_px - exec_px) / ref_px * 10_000.0
    return (exec_px - ref_px) / ref_px * 10_000.0


class _BasePairsLedger:
    NAME: str = "base"

    def __init__(self, cfg: PairsSimConfig | None = None) -> None:
        self.cfg = cfg or PairsSimConfig()
        self.cash: float = self.cfg.initial_capital
        self.peak_equity: float = self.cfg.initial_capital
        self.max_dd_pct: float = 0.0
        self.total_fees: float = 0.0
        self.total_funding: float = 0.0
        self.trades_count: int = 0
        self.wins_count: int = 0
        self.positions: dict[str, PairPosition] = {}
        self.cooldown_until_ms: dict[str, int] = {}
        self.maker_attempts_count: int = 0
        self.maker_fills_count: int = 0
        self._leg_risk_samples: list[float] = []

    def unrealized_pnl(self, tracker: MultiSymbolTracker) -> float:
        total = 0.0
        for pos in self.positions.values():
            sa = tracker.states.get(pos.sym_a)
            sb = tracker.states.get(pos.sym_b)
            if sa and sb:
                total += pos.mtm_price_pnl(sa, sb)
        return total

    def equity(self, tracker: MultiSymbolTracker) -> float:
        return self.cash + self.unrealized_pnl(tracker)

    def update_drawdown(self, tracker: MultiSymbolTracker) -> None:
        eq = self.equity(tracker)
        if eq > self.peak_equity:
            self.peak_equity = eq
        if self.peak_equity > 0:
            dd = (self.peak_equity - eq) / self.peak_equity * 100.0
            if dd > self.max_dd_pct:
                self.max_dd_pct = dd

    def _apply_funding_if_due(self, ts_ms: int, pos: PairPosition, tracker: MultiSymbolTracker) -> None:
        sa = tracker.states.get(pos.sym_a)
        sb = tracker.states.get(pos.sym_b)
        if sa and sa.next_funding_time_ms > 0:
            if pos.last_funding_a_ms == 0:
                pos.last_funding_a_ms = sa.next_funding_time_ms
            elif ts_ms >= pos.last_funding_a_ms and sa.mid > 0:
                cf = -pos.direction * pos.qty_a * sa.mid * sa.funding_rate
                self.cash += cf
                pos.funding_pnl += cf
                self.total_funding += cf
                pos.last_funding_a_ms = (
                    sa.next_funding_time_ms if sa.next_funding_time_ms > ts_ms else ts_ms + 8 * 3600_000
                )
        if sb and sb.next_funding_time_ms > 0:
            if pos.last_funding_b_ms == 0:
                pos.last_funding_b_ms = sb.next_funding_time_ms
            elif ts_ms >= pos.last_funding_b_ms and sb.mid > 0:
                cf = pos.direction * pos.qty_b * sb.mid * sb.funding_rate
                self.cash += cf
                pos.funding_pnl += cf
                self.total_funding += cf
                pos.last_funding_b_ms = (
                    sb.next_funding_time_ms if sb.next_funding_time_ms > ts_ms else ts_ms + 8 * 3600_000
                )

    def _finalize_close(
        self,
        *,
        ts_ms: int,
        pos: PairPosition,
        exit_pa: float,
        exit_pb: float,
        exit_fee_rate_a: float,
        exit_fee_rate_b: float,
        exit_z: float,
        exit_mode: str,
        reason: str,
        exit_leg_risk_bps: float = 0.0,
    ) -> dict[str, Any]:
        dir_a = pos.direction
        dir_b = -pos.direction
        price_pnl = dir_a * pos.qty_a * (exit_pa - pos.entry_pa) + dir_b * pos.qty_b * (exit_pb - pos.entry_pb)
        exit_fees = pos.qty_a * exit_pa * exit_fee_rate_a + pos.qty_b * exit_pb * exit_fee_rate_b
        self.cash += price_pnl - exit_fees
        self.total_fees += exit_fees
        total_trade_fees = pos.entry_fees + exit_fees
        net_pnl = price_pnl + pos.funding_pnl - total_trade_fees
        total_leg_risk = pos.entry_leg_risk_bps + exit_leg_risk_bps
        self.trades_count += 1
        if net_pnl > 0:
            self.wins_count += 1
        if reason in ("TP", "TP_TAKER_FALLBACK") and price_pnl < 0:
            reason = "TP_MEAN_DRIFT"
        if reason in ("PNL_STOP", "TIME_STOP", "TP_MEAN_DRIFT"):
            self.cooldown_until_ms[pos.pair_key] = ts_ms + int(self.cfg.cooldown_sec * 1000)

        self.positions.pop(pos.pair_key, None)
        return {
            "entry_ts_ms": pos.entry_ts_ms,
            "exit_ts_ms": ts_ms,
            "ledger": self.NAME,
            "pair": pos.pair_key,
            "sector": pos.sector,
            "direction": pos.direction,
            "beta": pos.beta,
            "entry_z": pos.entry_z,
            "exit_z": exit_z,
            "hold_sec": max(0.0, (ts_ms - pos.entry_ts_ms) / 1000.0),
            "notional_a": pos.notional_a,
            "notional_b": pos.notional_b,
            "entry_pa": pos.entry_pa,
            "entry_pb": pos.entry_pb,
            "exit_pa": exit_pa,
            "exit_pb": exit_pb,
            "price_pnl": price_pnl,
            "funding_pnl": pos.funding_pnl,
            "fees": total_trade_fees,
            "net_pnl": net_pnl,
            "leg_risk_bps": total_leg_risk,
            "entry_mode": pos.entry_mode,
            "exit_mode": exit_mode,
            "reason": reason,
        }

    def snapshot(self, ts_ms: int, tracker: MultiSymbolTracker, pending_makers: int = 0) -> dict[str, Any]:
        self.update_drawdown(tracker)
        avg_lr = (
            sum(self._leg_risk_samples) / len(self._leg_risk_samples)
            if self._leg_risk_samples
            else 0.0
        )
        return {
            "ts_ms": ts_ms,
            "ledger": self.NAME,
            "cash_balance": self.cash,
            "unrealized_pnl": self.unrealized_pnl(tracker),
            "equity": self.equity(tracker),
            "max_dd_pct": self.max_dd_pct,
            "open_pairs": len(self.positions),
            "pending_makers": pending_makers,
            "trades_count": self.trades_count,
            "wins_count": self.wins_count,
            "total_fees": self.total_fees,
            "total_funding": self.total_funding,
            "maker_fills": self.maker_fills_count,
            "maker_attempts": self.maker_attempts_count,
            "avg_leg_risk_bps": avg_lr,
        }


class MakerHedgeLedger(_BasePairsLedger):
    """Ledger A: Higher-vol leg Post-Only Maker + 400ms delayed opposite-leg Taker hedge."""

    NAME = "ledger_a_maker_hedge"

    def __init__(self, cfg: PairsSimConfig | None = None) -> None:
        super().__init__(cfg)
        self.pending_makers: dict[str, PendingMakerOrder] = {}
        self.pending_hedges: dict[str, PendingHedgeOrder] = {}

    def _active_slots(self) -> int:
        keys = set(self.positions.keys()) | set(self.pending_makers.keys()) | set(self.pending_hedges.keys())
        return len(keys)

    def on_tick(
        self,
        ts_ms: int,
        sig: PairSignal,
        tracker: MultiSymbolTracker,
        *,
        is_bar_close: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Process one tick/bar update for a pair. Returns (closed_trades, maker_attempt_events)."""
        trades: list[dict[str, Any]] = []
        attempts: list[dict[str, Any]] = []

        pk = sig.pair_key
        sa = tracker.states[sig.sym_a]
        sb = tracker.states[sig.sym_b]
        if sa.best_bid <= 0 or sa.best_ask <= 0 or sb.best_bid <= 0 or sb.best_ask <= 0:
            return trades, attempts

        # 1. Process pending hedge leg (waiting hedge_delay_ms after Maker leg filled)
        if pk in self.pending_hedges:
            ph = self.pending_hedges[pk]
            if ts_ms >= ph.hedge_due_ms:
                hedge_st = tracker.states[ph.hedge_symbol]
                hedge_exec_px = _opp_price(hedge_st, ph.hedge_side)
                if hedge_exec_px > 0:
                    lr_bps = _leg_risk_bps(ph.hedge_side, ph.hedge_ref_px, hedge_exec_px)
                    self._leg_risk_samples.append(lr_bps)
                    if ph.phase == "ENTRY":
                        if ph.maker_leg == "A":
                            entry_pa, entry_pb = ph.maker_fill_px, hedge_exec_px
                            fee_a = ph.notional_a * self.cfg.maker_fee
                            fee_b = ph.notional_b * self.cfg.taker_fee
                        else:
                            entry_pa, entry_pb = hedge_exec_px, ph.maker_fill_px
                            fee_a = ph.notional_a * self.cfg.taker_fee
                            fee_b = ph.notional_b * self.cfg.maker_fee
                        entry_fees = fee_a + fee_b
                        self.cash -= entry_fees
                        self.total_fees += entry_fees
                        self.positions[pk] = PairPosition(
                            pair_key=pk,
                            sym_a=ph.sym_a,
                            sym_b=ph.sym_b,
                            sector=ph.sector,
                            direction=ph.direction,
                            beta=ph.beta,
                            higher_vol_leg=ph.maker_leg,
                            entry_ts_ms=ts_ms,
                            entry_z=ph.z_at_trigger,
                            entry_pa=entry_pa,
                            entry_pb=entry_pb,
                            qty_a=ph.notional_a / entry_pa,
                            qty_b=ph.notional_b / entry_pb,
                            notional_a=ph.notional_a,
                            notional_b=ph.notional_b,
                            entry_fees=entry_fees,
                            entry_mode=f"MAKER_{ph.maker_leg}+TAKER",
                            entry_leg_risk_bps=lr_bps,
                            last_funding_a_ms=sa.next_funding_time_ms,
                            last_funding_b_ms=sb.next_funding_time_ms,
                        )
                    else:  # EXIT hedge completion
                        pos = self.positions.get(pk)
                        if pos is not None:
                            if ph.maker_leg == "A":
                                exit_pa, exit_pb = ph.maker_fill_px, hedge_exec_px
                                fra, frb = self.cfg.maker_fee, self.cfg.taker_fee
                            else:
                                exit_pa, exit_pb = hedge_exec_px, ph.maker_fill_px
                                fra, frb = self.cfg.taker_fee, self.cfg.maker_fee
                            trades.append(
                                self._finalize_close(
                                    ts_ms=ts_ms,
                                    pos=pos,
                                    exit_pa=exit_pa,
                                    exit_pb=exit_pb,
                                    exit_fee_rate_a=fra,
                                    exit_fee_rate_b=frb,
                                    exit_z=sig.z_live,
                                    exit_mode=f"MAKER_{ph.maker_leg}+TAKER",
                                    reason="TP",
                                    exit_leg_risk_bps=lr_bps,
                                )
                            )
                    self.pending_hedges.pop(pk, None)
            self.update_drawdown(tracker)
            return trades, attempts

        # 2. Process pending Post-Only Maker order (ENTRY or EXIT)
        if pk in self.pending_makers:
            pm = self.pending_makers[pk]
            maker_st = tracker.states[pm.maker_symbol]
            penetrated = (
                (pm.maker_side == "BUY" and maker_st.best_ask <= pm.quote_price)
                or (pm.maker_side == "SELL" and maker_st.best_bid >= pm.quote_price)
            )
            wait_sec = max(0.0, (ts_ms - pm.placed_ts_ms) / 1000.0)

            if penetrated:
                self.maker_fills_count += 1
                attempts.append(
                    {
                        "ts_ms": ts_ms,
                        "ledger": self.NAME,
                        "pair": pk,
                        "phase": pm.phase,
                        "maker_symbol": pm.maker_symbol,
                        "side": pm.maker_side,
                        "quote_price": pm.quote_price,
                        "outcome": "FILLED",
                        "wait_sec": wait_sec,
                        "z_at_place": pm.z_at_place,
                        "z_at_end": sig.z_live,
                    }
                )
                hedge_leg = "B" if pm.maker_leg == "A" else "A"
                hedge_sym = pm.sym_b if hedge_leg == "B" else pm.sym_a
                # Opposite direction leg side
                if pm.phase == "ENTRY":
                    hedge_dir = -pm.direction if hedge_leg == "B" else pm.direction
                else:
                    hedge_dir = pm.direction if hedge_leg == "B" else -pm.direction
                hedge_side = "BUY" if hedge_dir > 0 else "SELL"
                hedge_ref_px = _opp_price(tracker.states[hedge_sym], hedge_side)

                self.pending_hedges[pk] = PendingHedgeOrder(
                    pair_key=pk,
                    sym_a=pm.sym_a,
                    sym_b=pm.sym_b,
                    sector=pm.sector,
                    phase=pm.phase,
                    direction=pm.direction,
                    beta=pm.beta,
                    maker_leg=pm.maker_leg,
                    maker_fill_px=pm.quote_price,
                    maker_fill_ts_ms=ts_ms,
                    hedge_symbol=hedge_sym,
                    hedge_side=hedge_side,
                    hedge_ref_px=hedge_ref_px,
                    hedge_due_ms=ts_ms + self.cfg.hedge_delay_ms,
                    notional_a=pm.notional_a,
                    notional_b=pm.notional_b,
                    z_at_trigger=pm.z_at_place,
                )
                self.pending_makers.pop(pk, None)
                self.update_drawdown(tracker)
                return trades, attempts

            # Not penetrated yet -> check cancel / fallback conditions
            if pm.phase == "ENTRY":
                timed_out = wait_sec >= self.cfg.maker_timeout_sec
                z_decayed = (
                    (pm.direction == 1 and sig.z_live > -(self.cfg.entry_z - self.cfg.maker_cancel_z_drop))
                    or (pm.direction == -1 and sig.z_live < (self.cfg.entry_z - self.cfg.maker_cancel_z_drop))
                )
                if timed_out or z_decayed:
                    outcome = "CANCEL_TIMEOUT" if timed_out else "CANCEL_Z_DECAY"
                    attempts.append(
                        {
                            "ts_ms": ts_ms,
                            "ledger": self.NAME,
                            "pair": pk,
                            "phase": "ENTRY",
                            "maker_symbol": pm.maker_symbol,
                            "side": pm.maker_side,
                            "quote_price": pm.quote_price,
                            "outcome": outcome,
                            "wait_sec": wait_sec,
                            "z_at_place": pm.z_at_place,
                            "z_at_end": sig.z_live,
                        }
                    )
                    self.pending_makers.pop(pk, None)
            else:  # EXIT Maker waiting -> fallback to Taker on timeout or hard SL
                pos = self.positions.get(pk)
                if pos is not None:
                    self._apply_funding_if_due(ts_ms, pos, tracker)
                    mtm_pct = pos.mtm_price_pnl(sa, sb) / self.cfg.gross_notional
                    hit_sl = self.cfg.hard_stop_pct > 0 and mtm_pct <= -self.cfg.hard_stop_pct
                    timed_out = wait_sec >= self.cfg.maker_timeout_sec
                    if hit_sl or timed_out:
                        outcome = "FALLBACK_SL" if hit_sl else "FALLBACK_TAKER"
                        attempts.append(
                            {
                                "ts_ms": ts_ms,
                                "ledger": self.NAME,
                                "pair": pk,
                                "phase": "EXIT",
                                "maker_symbol": pm.maker_symbol,
                                "side": pm.maker_side,
                                "quote_price": pm.quote_price,
                                "outcome": outcome,
                                "wait_sec": wait_sec,
                                "z_at_place": pm.z_at_place,
                                "z_at_end": sig.z_live,
                            }
                        )
                        self.pending_makers.pop(pk, None)
                        trades.append(
                            self._dual_taker_close(
                                ts_ms, pos, sa, sb, sig.z_live,
                                reason="PNL_STOP" if hit_sl else "TP_TAKER_FALLBACK",
                                with_stop_slip=hit_sl,
                            )
                        )
            self.update_drawdown(tracker)
            return trades, attempts

        # 3. Manage open position (funding, Hard SL, TimeStop, TP -> Maker exit)
        if pk in self.positions:
            pos = self.positions[pk]
            self._apply_funding_if_due(ts_ms, pos, tracker)
            mtm_pct = pos.mtm_price_pnl(sa, sb) / self.cfg.gross_notional
            hold_sec = (ts_ms - pos.entry_ts_ms) / 1000.0

            if self.cfg.hard_stop_pct > 0 and mtm_pct <= -self.cfg.hard_stop_pct:
                trades.append(
                    self._dual_taker_close(ts_ms, pos, sa, sb, sig.z_live, reason="PNL_STOP", with_stop_slip=True)
                )
            elif hold_sec >= self.cfg.max_hold_sec:
                trades.append(
                    self._dual_taker_close(ts_ms, pos, sa, sb, sig.z_live, reason="TIME_STOP", with_stop_slip=True)
                )
            elif (pos.direction == 1 and sig.z_live >= -self.cfg.exit_z) or (
                pos.direction == -1 and sig.z_live <= self.cfg.exit_z
            ):
                # Start Maker-first TP exit on higher-vol leg
                m_leg = pos.higher_vol_leg
                m_sym = pos.sym_a if m_leg == "A" else pos.sym_b
                close_dir = -pos.direction if m_leg == "A" else pos.direction
                m_side = "BUY" if close_dir > 0 else "SELL"
                q_px = _top_maker_price(tracker.states[m_sym], m_side)
                if q_px > 0:
                    self.maker_attempts_count += 1
                    self.pending_makers[pk] = PendingMakerOrder(
                        pair_key=pk,
                        sym_a=pos.sym_a,
                        sym_b=pos.sym_b,
                        sector=pos.sector,
                        phase="EXIT",
                        direction=pos.direction,
                        beta=pos.beta,
                        maker_leg=m_leg,
                        maker_symbol=m_sym,
                        maker_side=m_side,
                        quote_price=q_px,
                        notional_a=pos.notional_a,
                        notional_b=pos.notional_b,
                        placed_ts_ms=ts_ms,
                        z_at_place=sig.z_live,
                    )
            self.update_drawdown(tracker)
            return trades, attempts

        # 4. Flat -> Check new entry signal (on 5m close OR live extreme crossing)
        if self._active_slots() >= self.cfg.max_concurrent_pairs:
            return trades, attempts
        if ts_ms < self.cooldown_until_ms.get(pk, 0):
            return trades, attempts

        # Use z_close on bar close, or z_live when intrabar dislocation already exceeds threshold
        z_eval = sig.z_close if is_bar_close else sig.z_live
        exp_eval = sig.expected_move_close if is_bar_close else sig.expected_move_live
        if exp_eval < self.cfg.min_expected_move:
            return trades, attempts

        direction = 0
        if z_eval >= self.cfg.entry_z:
            direction = -1  # SHORT spread: Short A, Long B
        elif z_eval <= -self.cfg.entry_z:
            direction = 1   # LONG spread: Long A, Short B

        if direction != 0:
            not_a = self.cfg.gross_notional / (1.0 + sig.beta)
            not_b = self.cfg.gross_notional - not_a
            m_leg = sig.higher_vol_leg
            m_sym = sig.sym_a if m_leg == "A" else sig.sym_b
            open_dir = direction if m_leg == "A" else -direction
            m_side = "BUY" if open_dir > 0 else "SELL"
            q_px = _top_maker_price(tracker.states[m_sym], m_side)
            if q_px > 0:
                self.maker_attempts_count += 1
                self.pending_makers[pk] = PendingMakerOrder(
                    pair_key=pk,
                    sym_a=sig.sym_a,
                    sym_b=sig.sym_b,
                    sector=sig.sector,
                    phase="ENTRY",
                    direction=direction,
                    beta=sig.beta,
                    maker_leg=m_leg,
                    maker_symbol=m_sym,
                    maker_side=m_side,
                    quote_price=q_px,
                    notional_a=not_a,
                    notional_b=not_b,
                    placed_ts_ms=ts_ms,
                    z_at_place=z_eval,
                )

        self.update_drawdown(tracker)
        return trades, attempts

    def _dual_taker_close(
        self,
        ts_ms: int,
        pos: PairPosition,
        sa: SymbolState,
        sb: SymbolState,
        exit_z: float,
        *,
        reason: str,
        with_stop_slip: bool,
    ) -> dict[str, Any]:
        slip = self.cfg.stop_slippage if with_stop_slip else 0.0
        exit_pa = sa.best_bid * (1.0 - slip) if pos.direction > 0 else sa.best_ask * (1.0 + slip)
        exit_pb = sb.best_ask * (1.0 + slip) if pos.direction > 0 else sb.best_bid * (1.0 - slip)
        return self._finalize_close(
            ts_ms=ts_ms,
            pos=pos,
            exit_pa=exit_pa,
            exit_pb=exit_pb,
            exit_fee_rate_a=self.cfg.taker_fee,
            exit_fee_rate_b=self.cfg.taker_fee,
            exit_z=exit_z,
            exit_mode="DUAL_TAKER",
            reason=reason,
        )

    def status_dict(self, ts_ms: int, tracker: MultiSymbolTracker) -> dict[str, Any]:
        return self.snapshot(ts_ms, tracker, pending_makers=len(self.pending_makers) + len(self.pending_hedges))


class KlineTakerLedger(_BasePairsLedger):
    """Ledger B: Apples-to-apples 5m-close Dual-Taker benchmark on the exact same 12 pairs."""

    NAME = "ledger_b_kline_taker"

    def on_tick(
        self,
        ts_ms: int,
        sig: PairSignal,
        tracker: MultiSymbolTracker,
        *,
        is_bar_close: bool = False,
    ) -> list[dict[str, Any]]:
        trades: list[dict[str, Any]] = []
        pk = sig.pair_key
        sa = tracker.states[sig.sym_a]
        sb = tracker.states[sig.sym_b]
        if sa.best_bid <= 0 or sa.best_ask <= 0 or sb.best_bid <= 0 or sb.best_ask <= 0:
            return trades

        # 1. Manage open position (intrabar Hard SL & TimeStop, 5m-close TP)
        if pk in self.positions:
            pos = self.positions[pk]
            self._apply_funding_if_due(ts_ms, pos, tracker)
            mtm_pct = pos.mtm_price_pnl(sa, sb) / self.cfg.gross_notional
            hold_sec = (ts_ms - pos.entry_ts_ms) / 1000.0

            reason = ""
            slip = 0.0
            if self.cfg.hard_stop_pct > 0 and mtm_pct <= -self.cfg.hard_stop_pct:
                reason = "PNL_STOP"
                slip = self.cfg.stop_slippage
            elif hold_sec >= self.cfg.max_hold_sec:
                reason = "TIME_STOP"
                slip = self.cfg.stop_slippage
            elif is_bar_close and (
                (pos.direction == 1 and sig.z_close >= -self.cfg.exit_z)
                or (pos.direction == -1 and sig.z_close <= self.cfg.exit_z)
            ):
                reason = "TP"

            if reason:
                exit_pa = sa.best_bid * (1.0 - slip) if pos.direction > 0 else sa.best_ask * (1.0 + slip)
                exit_pb = sb.best_ask * (1.0 + slip) if pos.direction > 0 else sb.best_bid * (1.0 - slip)
                trades.append(
                    self._finalize_close(
                        ts_ms=ts_ms,
                        pos=pos,
                        exit_pa=exit_pa,
                        exit_pb=exit_pb,
                        exit_fee_rate_a=self.cfg.taker_fee,
                        exit_fee_rate_b=self.cfg.taker_fee,
                        exit_z=sig.z_close if is_bar_close else sig.z_live,
                        exit_mode="DUAL_TAKER",
                        reason=reason,
                    )
                )
            self.update_drawdown(tracker)
            return trades

        # 2. Entry strictly on 5m bar close
        if not is_bar_close:
            return trades
        if len(self.positions) >= self.cfg.max_concurrent_pairs:
            return trades
        if ts_ms < self.cooldown_until_ms.get(pk, 0):
            return trades
        if sig.expected_move_close < self.cfg.min_expected_move:
            return trades

        direction = 0
        if sig.z_close >= self.cfg.entry_z:
            direction = -1
        elif sig.z_close <= -self.cfg.entry_z:
            direction = 1

        if direction != 0:
            not_a = self.cfg.gross_notional / (1.0 + sig.beta)
            not_b = self.cfg.gross_notional - not_a
            entry_pa = sa.best_ask if direction > 0 else sa.best_bid
            entry_pb = sb.best_bid if direction > 0 else sb.best_ask
            if entry_pa > 0 and entry_pb > 0:
                entry_fees = (not_a + not_b) * self.cfg.taker_fee
                self.cash -= entry_fees
                self.total_fees += entry_fees
                self.positions[pk] = PairPosition(
                    pair_key=pk,
                    sym_a=sig.sym_a,
                    sym_b=sig.sym_b,
                    sector=sig.sector,
                    direction=direction,
                    beta=sig.beta,
                    higher_vol_leg=sig.higher_vol_leg,
                    entry_ts_ms=ts_ms,
                    entry_z=sig.z_close,
                    entry_pa=entry_pa,
                    entry_pb=entry_pb,
                    qty_a=not_a / entry_pa,
                    qty_b=not_b / entry_pb,
                    notional_a=not_a,
                    notional_b=not_b,
                    entry_fees=entry_fees,
                    entry_mode="DUAL_TAKER",
                    last_funding_a_ms=sa.next_funding_time_ms,
                    last_funding_b_ms=sb.next_funding_time_ms,
                )

        self.update_drawdown(tracker)
        return trades

    def status_dict(self, ts_ms: int, tracker: MultiSymbolTracker) -> dict[str, Any]:
        return self.snapshot(ts_ms, tracker, pending_makers=0)
