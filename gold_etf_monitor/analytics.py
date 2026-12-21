"""价格位置分析：20日区间分位、距高点回撤、MA5/MA20 均线乖离与客观位置标签。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from .market_data import DailyBar, EtfQuote


@dataclass(frozen=True)
class PricePositionAnalysis:
    lookback_days: int
    window_start_date: str
    window_end_date: str
    high_20d: float
    low_20d: float
    range_pos_pct: float  # 0 ~ 100
    drawdown_from_high_pct: float  # <= 0, e.g. -4.25
    ma5: float
    ma20: float
    bias_ma20_pct: float
    change_3d_pct: float | None
    change_5d_pct: float | None
    change_10d_pct: float | None
    streak_days: int  # >0 连涨天数, <0 连跌天数, 0 持平
    recent_5d: list[dict[str, Any]]
    zone_label: str
    zone_hint: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_effective_bars(
    historical_bars: list[DailyBar],
    quote: EtfQuote,
) -> list[DailyBar]:
    """
    合并历史已完成日 K 与当日 3 位小数实时报价，避免腾讯日 K 当日 2 位小数截断误差。
    """
    completed = [bar for bar in historical_bars if bar.date < quote.trade_date]
    completed.sort(key=lambda b: b.date)
    today_bar = DailyBar(
        date=quote.trade_date,
        open=quote.open or quote.price,
        high=max(quote.high, quote.price),
        low=min(quote.low, quote.price) if quote.low > 0 else quote.price,
        close=quote.price,
        volume=quote.volume,
        source=f"realtime:{quote.source}",
    )
    completed.append(today_bar)
    return completed


def analyze_price_position(
    historical_bars: list[DailyBar],
    quote: EtfQuote,
    lookback_days: int = 20,
) -> PricePositionAnalysis:
    effective = build_effective_bars(historical_bars, quote)
    window = effective[-lookback_days:]
    if not window:
        raise ValueError("无可用 K 线数据")

    high_20d = max(b.high for b in window)
    low_20d = min(b.low for b in window)
    span = high_20d - low_20d
    if span > 0:
        raw_pos = (quote.price - low_20d) / span * 100.0
        range_pos_pct = round(max(0.0, min(100.0, raw_pos)), 1)
    else:
        range_pos_pct = 50.0

    drawdown_pct = (
        round((quote.price - high_20d) / high_20d * 100.0, 2) if high_20d > 0 else 0.0
    )

    closes = [b.close for b in window]
    ma20 = round(sum(closes) / len(closes), 3)
    ma5_slice = closes[-5:]
    ma5 = round(sum(ma5_slice) / len(ma5_slice), 3)
    bias_ma20_pct = round((quote.price - ma20) / ma20 * 100.0, 2) if ma20 > 0 else 0.0

    def _period_change(days: int) -> float | None:
        if len(effective) <= days:
            return None
        base = effective[-1 - days].close
        if base <= 0:
            return None
        return round((quote.price - base) / base * 100.0, 2)

    change_3d_pct = _period_change(3)
    change_5d_pct = _period_change(5)
    change_10d_pct = _period_change(10)

    # 连续涨跌天数（以收盘价/最新价较前一日变化计算）
    streak_days = 0
    if len(effective) >= 2:
        last_diff = effective[-1].close - effective[-2].close
        if last_diff > 0:
            direction = 1
        elif last_diff < 0:
            direction = -1
        else:
            direction = 0
        if direction != 0:
            for idx in range(len(effective) - 1, 0, -1):
                diff = effective[idx].close - effective[idx - 1].close
                if (direction > 0 and diff > 0) or (direction < 0 and diff < 0):
                    streak_days += direction
                else:
                    break

    recent_slice = effective[-5:]
    recent_5d: list[dict[str, Any]] = []
    start_idx = len(effective) - len(recent_slice)
    for offset, bar in enumerate(recent_slice):
        global_idx = start_idx + offset
        prev_c = effective[global_idx - 1].close if global_idx > 0 else bar.open
        pct = round((bar.close - prev_c) / prev_c * 100.0, 2) if prev_c > 0 else 0.0
        recent_5d.append(
            {
                "date": bar.date,
                "close": round(bar.close, 3),
                "change_pct": pct,
            }
        )

    if range_pos_pct <= 20.0 or drawdown_pct <= -4.0:
        zone_label = "偏低位（关注低吸/分批建仓区）"
        zone_hint = "接近近20日低点或回撤较深，可结合消息面考虑分批布局"
    elif range_pos_pct >= 85.0:
        zone_label = "偏高位（注意追高风险/止盈区）"
        zone_hint = "处于近20日区间顶部附近，空仓不建议追高，持仓可留意机动仓止盈"
    elif range_pos_pct <= 40.0:
        zone_label = "中低位（温和观察区）"
        zone_hint = "位于区间下半部，尚未进入极端低位，可耐心观察或小步试探"
    elif range_pos_pct >= 65.0:
        zone_label = "中高位（偏强震荡区）"
        zone_hint = "位于区间上半部，趋势偏强但性价比一般"
    else:
        zone_label = "中位震荡区"
        zone_hint = "处于近20日区间中枢附近，多看少动"

    return PricePositionAnalysis(
        lookback_days=len(window),
        window_start_date=window[0].date,
        window_end_date=window[-1].date,
        high_20d=round(high_20d, 3),
        low_20d=round(low_20d, 3),
        range_pos_pct=range_pos_pct,
        drawdown_from_high_pct=drawdown_pct,
        ma5=ma5,
        ma20=ma20,
        bias_ma20_pct=bias_ma20_pct,
        change_3d_pct=change_3d_pct,
        change_5d_pct=change_5d_pct,
        change_10d_pct=change_10d_pct,
        streak_days=streak_days,
        recent_5d=recent_5d,
        zone_label=zone_label,
        zone_hint=zone_hint,
    )
