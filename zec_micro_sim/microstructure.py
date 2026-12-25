"""实时盘口与订单流微观结构追踪器（纯内存滑动窗口）。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Iterable


@dataclass
class MinuteBar:
    minute_id: int
    open: float
    high: float
    low: float
    close: float
    quote_vol: float
    taker_buy_quote: float

    @property
    def range_pct(self) -> float:
        return (self.high - self.low) / self.open if self.open > 0 else 0.0

    @property
    def return_pct(self) -> float:
        return (self.close - self.open) / self.open if self.open > 0 else 0.0


class MicrostructureTracker:
    """维护买一/卖一、逐笔主动买卖流（CVD）与 1m 滚动 ATR/成交额基线。"""

    def __init__(self, max_trade_window_sec: float = 120.0, bar_history: int = 60) -> None:
        self.max_trade_window_ms = int(max_trade_window_sec * 1000)
        self.bar_history = bar_history

        self.best_bid: float = 0.0
        self.best_ask: float = 0.0
        self.last_price: float = 0.0
        self.last_book_ts_ms: int = 0
        self.last_trade_ts_ms: int = 0

        # deque of (ts_ms, quote_vol, is_taker_buy)
        self._trades: deque[tuple[int, float, bool]] = deque()
        self._closed_bars: deque[MinuteBar] = deque(maxlen=bar_history)
        self._cur_bar: MinuteBar | None = None

    @property
    def mid(self) -> float:
        if self.best_bid > 0 and self.best_ask > 0:
            return 0.5 * (self.best_bid + self.best_ask)
        return self.last_price

    @property
    def spread_pct(self) -> float:
        if self.best_bid > 0 and self.best_ask > 0:
            return (self.best_ask - self.best_bid) / self.mid
        return 0.0

    @property
    def current_bar(self) -> MinuteBar | None:
        return self._cur_bar

    @property
    def closed_bars_count(self) -> int:
        return len(self._closed_bars)

    def seed_from_rest_klines(self, klines: Iterable[list]) -> int:
        """启动时用最近 60 根 1m K 线预热 ATR 与 30m 成交额基线。"""
        count = 0
        for row in klines:
            open_time_ms = int(row[0])
            o = float(row[1])
            h = float(row[2])
            l = float(row[3])
            c = float(row[4])
            qv = float(row[7])        # quote asset volume
            tb_q = float(row[10])     # taker buy quote asset volume
            bar = MinuteBar(
                minute_id=open_time_ms // 60000,
                open=o,
                high=h,
                low=l,
                close=c,
                quote_vol=qv,
                taker_buy_quote=tb_q,
            )
            self._closed_bars.append(bar)
            self.last_price = c
            count += 1
        return count

    def on_book_ticker(self, ts_ms: int, best_bid: float, best_ask: float) -> None:
        if best_bid > 0 and best_ask > 0:
            self.best_bid = best_bid
            self.best_ask = best_ask
            self.last_book_ts_ms = ts_ms
            if self.last_price <= 0:
                self.last_price = 0.5 * (best_bid + best_ask)

    def on_agg_trade(self, ts_ms: int, price: float, qty: float, is_buyer_maker: bool) -> MinuteBar | None:
        """处理一笔 aggTrade；若跨分钟则返回刚闭合的上一根 1m K 线。"""
        quote_vol = price * qty
        # Binance aggTrade: m=True means buyer is maker => aggressor is SELLER (taker sell)
        is_taker_buy = not is_buyer_maker
        self.last_price = price
        self.last_trade_ts_ms = ts_ms

        self._trades.append((ts_ms, quote_vol, is_taker_buy))
        cutoff = ts_ms - self.max_trade_window_ms
        while self._trades and self._trades[0][0] < cutoff:
            self._trades.popleft()

        minute_id = ts_ms // 60000
        closed_bar: MinuteBar | None = None
        if self._cur_bar is None:
            self._cur_bar = MinuteBar(
                minute_id=minute_id,
                open=price,
                high=price,
                low=price,
                close=price,
                quote_vol=quote_vol,
                taker_buy_quote=quote_vol if is_taker_buy else 0.0,
            )
        elif minute_id > self._cur_bar.minute_id:
            closed_bar = self._cur_bar
            self._closed_bars.append(closed_bar)
            self._cur_bar = MinuteBar(
                minute_id=minute_id,
                open=price,
                high=price,
                low=price,
                close=price,
                quote_vol=quote_vol,
                taker_buy_quote=quote_vol if is_taker_buy else 0.0,
            )
        else:
            b = self._cur_bar
            if price > b.high:
                b.high = price
            if price < b.low:
                b.low = price
            b.close = price
            b.quote_vol += quote_vol
            if is_taker_buy:
                b.taker_buy_quote += quote_vol

        return closed_bar

    def flow_stats(self, window_sec: float, now_ms: int | None = None) -> tuple[float, float, float]:
        """返回 (flow_ratio, buy_quote_vol, sell_quote_vol)。"""
        if not self._trades:
            return 0.0, 0.0, 0.0
        ref_ms = now_ms if now_ms is not None else self._trades[-1][0]
        cutoff = ref_ms - int(window_sec * 1000)
        buy_q = 0.0
        sell_q = 0.0
        for ts_ms, qv, is_buy in reversed(self._trades):
            if ts_ms < cutoff:
                break
            if is_buy:
                buy_q += qv
            else:
                sell_q += qv
        total = buy_q + sell_q
        ratio = (buy_q - sell_q) / total if total > 0 else 0.0
        return ratio, buy_q, sell_q

    def flow_ratio(self, window_sec: float = 60.0, now_ms: int | None = None) -> float:
        return self.flow_stats(window_sec, now_ms)[0]

    def atr_pct(self, window: int = 60) -> float:
        """最近 window 根闭合 1m K 线的平均振幅（含跳空 TR）。"""
        bars = list(self._closed_bars)[-window:]
        if not bars:
            if self._cur_bar and self._cur_bar.open > 0:
                return self._cur_bar.range_pct
            return 0.0020  # 默认 ZEC 经验值 0.20%
        trs = []
        for idx, b in enumerate(bars):
            if idx == 0:
                tr = b.high - b.low
            else:
                prev_c = bars[idx - 1].close
                tr = max(b.high - b.low, abs(b.high - prev_c), abs(b.low - prev_c))
            if b.open > 0:
                trs.append(tr / b.open)
        return sum(trs) / len(trs) if trs else 0.0020

    def baseline_minute_volume(self, lookback: int = 30) -> float:
        bars = list(self._closed_bars)[-lookback:]
        if not bars:
            return 0.0
        return sum(b.quote_vol for b in bars) / len(bars)

    def current_volume_ratio(self, lookback: int = 30) -> float:
        base = self.baseline_minute_volume(lookback)
        if base <= 0 or self._cur_bar is None:
            return 0.0
        return self._cur_bar.quote_vol / base

    def window_return_pct(self, window: int = 60) -> float:
        """最近 window 根已闭合 1m K 线的累计涨跌幅（不含当前插针柱本身，用于背景趋势过滤）。"""
        bars = list(self._closed_bars)[-window:]
        if not bars:
            return 0.0
        ref_open = bars[0].open
        ref_close = bars[-1].close
        if ref_open <= 0 or ref_close <= 0:
            return 0.0
        return (ref_close - ref_open) / ref_open
