"""Real-time multi-symbol bookTicker, 5m kline ring buffer, funding state, and vol_parity pair signal."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Any

import numpy as np

from .config import PAIRS, SYMBOLS


@dataclass
class SymbolState:
    symbol: str
    best_bid: float = 0.0
    best_ask: float = 0.0
    last_book_ts_ms: int = 0
    funding_rate: float = 0.0
    next_funding_time_ms: int = 0
    # Ordered closed 5m bars: (open_time_ms, close_price)
    bars: deque[tuple[int, float]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.bars is None:
            self.bars = deque(maxlen=220)

    @property
    def mid(self) -> float:
        if self.best_bid > 0 and self.best_ask > 0:
            return 0.5 * (self.best_bid + self.best_ask)
        return 0.0


@dataclass(frozen=True)
class PairSignal:
    pair_key: str
    sym_a: str
    sym_b: str
    sector: str
    ts_ms: int
    beta: float
    vol_a: float
    vol_b: float
    spread_std: float
    z_close: float
    z_live: float
    expected_move_close: float
    expected_move_live: float
    higher_vol_leg: str  # "A" or "B"
    common_bars: int


class MultiSymbolTracker:
    """Maintains live BBO, closed 5m klines, and funding rates for all 19 symbols."""

    def __init__(
        self,
        symbols: tuple[str, ...] = SYMBOLS,
        pairs: tuple[tuple[str, str, str], ...] = PAIRS,
    ) -> None:
        self.symbols = symbols
        self.pairs = pairs
        self.states: dict[str, SymbolState] = {s: SymbolState(symbol=s) for s in symbols}
        self._bar_index: dict[str, dict[int, float]] = {s: {} for s in symbols}
        # Map each symbol -> list of pairs containing it
        self.symbol_to_pairs: dict[str, list[tuple[str, str, str]]] = {s: [] for s in symbols}
        for a, b, sec in pairs:
            self.symbol_to_pairs.setdefault(a, []).append((a, b, sec))
            self.symbol_to_pairs.setdefault(b, []).append((a, b, sec))
        self._latest_signals: dict[str, PairSignal] = {}
        # Cache of 5m-bar rolling window stats per (sym_a, sym_b, window_bars, beta_min, beta_max)
        # Invalidated only when either leg receives a new closed 5m bar.
        self._bar_version: dict[str, int] = {s: 0 for s in symbols}
        self._window_cache: dict[tuple[str, str, int, float, float], tuple[int, int, tuple[float, ...]]] = {}

    def on_book_ticker(self, symbol: str, ts_ms: int, bid: float, ask: float) -> None:
        st = self.states.get(symbol)
        if st is None or bid <= 0 or ask <= 0:
            return
        st.best_bid = bid
        st.best_ask = ask
        st.last_book_ts_ms = ts_ms

    def on_closed_5m_bar(self, symbol: str, open_time_ms: int, close_px: float) -> None:
        st = self.states.get(symbol)
        if st is None or close_px <= 0:
            return
        self._bar_version[symbol] = self._bar_version.get(symbol, 0) + 1
        idx = self._bar_index[symbol]
        if open_time_ms in idx:
            idx[open_time_ms] = close_px
            # Rebuild deque in sorted order
            st.bars = deque(sorted(idx.items())[-220:], maxlen=220)
            self._bar_index[symbol] = dict(st.bars)
            return
        if st.bars and open_time_ms < st.bars[-1][0]:
            idx[open_time_ms] = close_px
            st.bars = deque(sorted(idx.items())[-220:], maxlen=220)
            self._bar_index[symbol] = dict(st.bars)
            return
        st.bars.append((open_time_ms, close_px))
        idx[open_time_ms] = close_px
        if len(idx) > 220:
            self._bar_index[symbol] = dict(st.bars)

    def seed_from_rest_klines(self, symbol: str, klines: list[list[Any]]) -> int:
        count = 0
        for row in klines:
            open_ms = int(row[0])
            close_px = float(row[4])
            if close_px > 0:
                self.on_closed_5m_bar(symbol, open_ms, close_px)
                count += 1
        return count

    def update_funding(self, symbol: str, funding_rate: float, next_funding_time_ms: int) -> None:
        st = self.states.get(symbol)
        if st is None:
            return
        st.funding_rate = funding_rate
        st.next_funding_time_ms = next_funding_time_ms

    def ready_symbols_count(self, window_bars: int) -> int:
        return sum(1 for st in self.states.values() if len(st.bars) >= window_bars and st.mid > 0)

    def compute_pair_signal(
        self,
        sym_a: str,
        sym_b: str,
        sector: str,
        ts_ms: int,
        *,
        window_bars: int = 144,
        beta_min: float = 0.3,
        beta_max: float = 3.0,
    ) -> PairSignal | None:
        """Compute zero-lookahead 12h vol_parity beta, spread_std, z_close, and z_live."""
        sa = self.states.get(sym_a)
        sb = self.states.get(sym_b)
        if sa is None or sb is None or sa.mid <= 0 or sb.mid <= 0:
            return None

        cache_key = (sym_a, sym_b, window_bars, beta_min, beta_max)
        va_ver = self._bar_version.get(sym_a, 0)
        vb_ver = self._bar_version.get(sym_b, 0)
        cached = self._window_cache.get(cache_key)

        if cached is not None and cached[0] == va_ver and cached[1] == vb_ver:
            mean_la, mean_lb, beta, vol_a, vol_b, spread_std, z_close, common_n = cached[2]
        else:
            map_a = self._bar_index[sym_a]
            map_b = self._bar_index[sym_b]
            common_ts = sorted(map_a.keys() & map_b.keys())
            if len(common_ts) < window_bars:
                return None

            win_ts = common_ts[-window_bars:]
            ca = np.array([map_a[t] for t in win_ts], dtype=np.float64)
            cb = np.array([map_b[t] for t in win_ts], dtype=np.float64)
            la = np.log(ca)
            lb = np.log(cb)

            ra = np.diff(la)
            rb = np.diff(lb)
            vol_a = float(np.std(ra, ddof=1)) if len(ra) > 1 else 0.0
            vol_b = float(np.std(rb, ddof=1)) if len(rb) > 1 else 0.0
            if vol_a <= 1e-12 or vol_b <= 1e-12:
                return None

            beta = max(beta_min, min(beta_max, vol_a / vol_b))
            mean_la = float(la.mean())
            mean_lb = float(lb.mean())
            spread = (la - mean_la) - beta * (lb - mean_lb)
            spread_std = float(np.std(spread, ddof=1))
            if not math.isfinite(spread_std) or spread_std <= 1e-9:
                return None

            z_close = float(spread[-1] / spread_std)
            common_n = float(len(win_ts))
            self._window_cache[cache_key] = (
                va_ver,
                vb_ver,
                (mean_la, mean_lb, beta, vol_a, vol_b, spread_std, z_close, common_n),
            )

        live_spread = (math.log(sa.mid) - mean_la) - beta * (math.log(sb.mid) - mean_lb)
        z_live = float(live_spread / spread_std)

        exp_close = abs(z_close) * spread_std / (1.0 + beta)
        exp_live = abs(z_live) * spread_std / (1.0 + beta)
        higher_vol_leg = "A" if vol_a >= vol_b else "B"

        pair_key = f"{sym_a}/{sym_b}"
        sig = PairSignal(
            pair_key=pair_key,
            sym_a=sym_a,
            sym_b=sym_b,
            sector=sector,
            ts_ms=ts_ms,
            beta=beta,
            vol_a=vol_a,
            vol_b=vol_b,
            spread_std=spread_std,
            z_close=z_close,
            z_live=z_live,
            expected_move_close=exp_close,
            expected_move_live=exp_live,
            higher_vol_leg=higher_vol_leg,
            common_bars=int(common_n),
        )
        self._latest_signals[pair_key] = sig
        return sig

    def latest_signals(self) -> dict[str, PairSignal]:
        return dict(self._latest_signals)
