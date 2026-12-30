"""超轻量微观结构追踪器（仅依赖 bookTicker + kline_1m，O(1) 增量维护，无 aggTrade 洪流）。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Iterable


@dataclass
class _ClosedBar:
    open_time_ms: int
    open: float
    high: float
    low: float
    close: float
    tr_pct: float
    quote_vol: float
    taker_buy_quote: float


class LightweightKlineTracker:
    """兼容 CvdMakerSim 的 O(1) 轻量追踪器。

    - 盘口价：由 @bookTicker 实时更新
    - 60s CVD 净流入比：直接使用 @kline_1m 内置的 quote_vol(q) 与 taker_buy_quote(Q)，
      当当前分钟刚开始（成交额过小）时平滑混合上一根已闭合 1m K 线，避免分钟切换瞬间的噪声抖动。
    - 60m ATR 与 60m 累计涨跌幅：O(1) 滑动窗口增量维护。
    """

    def __init__(self, symbol: str, bar_history: int = 60) -> None:
        self.symbol = symbol.upper()
        self.bar_history = bar_history

        self.best_bid: float = 0.0
        self.best_ask: float = 0.0
        self.last_price: float = 0.0
        self.last_book_ts_ms: int = 0
        self.last_kline_ts_ms: int = 0

        self._bars: deque[_ClosedBar] = deque(maxlen=bar_history)
        self._tr_sum: float = 0.0
        self._prev_close: float | None = None

        # 当前未闭合 1m K 线实时状态
        self._cur_open_ms: int = 0
        self._cur_open: float = 0.0
        self._cur_high: float = 0.0
        self._cur_low: float = 0.0
        self._cur_close: float = 0.0
        self._cur_qv: float = 0.0
        self._cur_tbq: float = 0.0

    @property
    def mid(self) -> float:
        if self.best_bid > 0 and self.best_ask > 0:
            return 0.5 * (self.best_bid + self.best_ask)
        return self.last_price

    @property
    def closed_bars_count(self) -> int:
        return len(self._bars)

    def _append_closed_bar(
        self,
        open_time_ms: int,
        o: float,
        h: float,
        l: float,
        c: float,
        qv: float,
        tbq: float,
    ) -> None:
        if o <= 0:
            return
        if self._bars and self._bars[-1].open_time_ms == open_time_ms:
            return
        if self._prev_close is None:
            tr = (h - l) / o
        else:
            tr = max(h - l, abs(h - self._prev_close), abs(l - self._prev_close)) / o
        self._prev_close = c
        if len(self._bars) == self.bar_history:
            self._tr_sum -= self._bars[0].tr_pct
        self._bars.append(
            _ClosedBar(
                open_time_ms=open_time_ms,
                open=o,
                high=h,
                low=l,
                close=c,
                tr_pct=tr,
                quote_vol=qv,
                taker_buy_quote=tbq,
            )
        )
        self._tr_sum += tr
        self.last_price = c

    def seed_from_rest_klines(self, klines: Iterable[list]) -> int:
        """启动时用最近 60 根 1m REST K 线预热 ATR 与趋势基线。"""
        count = 0
        for row in klines:
            self._append_closed_bar(
                open_time_ms=int(row[0]),
                o=float(row[1]),
                h=float(row[2]),
                l=float(row[3]),
                c=float(row[4]),
                qv=float(row[7]),
                tbq=float(row[10]),
            )
            count += 1
        return count

    def on_book_ticker(self, ts_ms: int, best_bid: float, best_ask: float) -> None:
        if best_bid > 0 and best_ask > 0:
            self.best_bid = best_bid
            self.best_ask = best_ask
            self.last_book_ts_ms = ts_ms
            if self.last_price <= 0:
                self.last_price = 0.5 * (best_bid + best_ask)

    def on_kline_1m(self, ts_ms: int, k: dict) -> bool:
        """处理 Binance @kline_1m 推送中的 k 字段；返回本条是否为刚闭合 K 线。"""
        open_ms = int(k["t"])
        o = float(k["o"])
        h = float(k["h"])
        l = float(k["l"])
        c = float(k["c"])
        qv = float(k["q"])
        tbq = float(k["Q"])
        is_closed = bool(k.get("x", False))

        self.last_kline_ts_ms = ts_ms
        if c > 0:
            self.last_price = c

        if is_closed:
            self._append_closed_bar(open_ms, o, h, l, c, qv, tbq)
            self._cur_open_ms = 0
            self._cur_qv = 0.0
            self._cur_tbq = 0.0
            return True

        self._cur_open_ms = open_ms
        self._cur_open = o
        self._cur_high = h
        self._cur_low = l
        self._cur_close = c
        self._cur_qv = qv
        self._cur_tbq = tbq
        return False

    def flow_ratio(self, window_sec: float = 60.0, now_ms: int | None = None) -> float:
        """近似 60s 主动买卖净流入比 [-1, +1]（按当前分钟已过秒数平滑加权上一根 1m K 线）。"""
        ref_ms = now_ms if now_ms is not None else max(self.last_book_ts_ms, self.last_kline_ts_ms)
        cur_q = self._cur_qv
        cur_tbq = self._cur_tbq

        if self._cur_open_ms > 0 and ref_ms >= self._cur_open_ms:
            elapsed_frac = min(1.0, max(0.0, (ref_ms - self._cur_open_ms) / 60_000.0))
        else:
            elapsed_frac = 0.0

        prev_weight = 1.0 - elapsed_frac
        prev_q = self._bars[-1].quote_vol * prev_weight if self._bars else 0.0
        prev_tbq = self._bars[-1].taker_buy_quote * prev_weight if self._bars else 0.0

        total_q = cur_q + prev_q
        if total_q <= 0:
            return 0.0
        buy_q = cur_tbq + prev_tbq
        ratio = (2.0 * buy_q - total_q) / total_q
        return max(-1.0, min(1.0, ratio))

    def atr_pct(self, window: int = 60) -> float:
        if not self._bars:
            if self._cur_open > 0:
                return (self._cur_high - self._cur_low) / self._cur_open
            return 0.0020
        if window >= len(self._bars):
            return self._tr_sum / len(self._bars)
        recent = list(self._bars)[-window:]
        return sum(b.tr_pct for b in recent) / len(recent)

    def window_return_pct(self, window: int = 60) -> float:
        if not self._bars:
            return 0.0
        if window >= len(self._bars):
            ref_open = self._bars[0].open
            ref_close = self._bars[-1].close
        else:
            recent = list(self._bars)[-window:]
            ref_open = recent[0].open
            ref_close = recent[-1].close
        if ref_open <= 0 or ref_close <= 0:
            return 0.0
        return (ref_close - ref_open) / ref_open
