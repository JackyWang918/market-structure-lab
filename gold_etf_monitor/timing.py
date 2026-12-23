"""黄金 ETF 择时信号：MA60 季线趋势 + 隔夜美股 GVZ/RV7 双排雷三档动态仓位（0% / 50% / 100%）。

10 年（2017~2026）与近 3 年（2024~2026）零未来函数验证规则：
  - 0% 空仓：518880 实时价 <= MA60（趋势走弱，回避大级别回撤）
  - 100% 满仓：518880 实时价 > MA60 且 隔夜 GVZ < 60d P75 且 GVZ >= GLD RV7
  - 50% 半仓：518880 实时价 > MA60，但触发高波（GVZ >= 60d P75）或 IV 倒挂（GVZ < RV7）
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

import requests

from .analytics import build_effective_bars
from .market_data import DEFAULT_HEADERS, DailyBar, EtfQuote

LOGGER = logging.getLogger(__name__)

MA60_PERIOD = 60
GVZ_LOOKBACK_DAYS = 60
RV7_TRADING_DAYS = 7
GVZ_HIGH_VOL_PCT = 0.75
ANN_FACTOR = math.sqrt(252.0) * 100.0


@dataclass(frozen=True)
class GoldVolatilitySnapshot:
    status: str  # "ok" | "unavailable"
    as_of_date: str | None  # 隔夜美股收盘日期 YYYY-MM-DD（严格 < A 股交易日）
    gvz: float | None
    gvz_pct_60d: float | None  # 0.0 ~ 1.0
    rv7: float | None
    spread_gvz_rv7: float | None
    is_high_vol: bool | None
    is_iv_inverted: bool | None
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GoldTimingSignal:
    ma60: float | None
    bias_ma60_pct: float | None
    above_ma60: bool | None
    target_position_pct: int | None  # 0 / 50 / 100
    regime_label: str
    reason: str
    vol: GoldVolatilitySnapshot

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["vol"] = self.vol.to_dict()
        return data


def _fetch_yahoo_daily_closes(symbol: str, range_str: str = "6mo", timeout: int = 12) -> dict[str, float]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range={range_str}"
    resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    result = ((payload.get("chart") or {}).get("result") or [None])[0]
    if not result:
        raise ValueError(f"Yahoo Finance 返回为空: {symbol}")
    timestamps = result.get("timestamp") or []
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    out: dict[str, float] = {}
    for ts, close in zip(timestamps, closes):
        if close is None:
            continue
        val = float(close)
        if val <= 0:
            continue
        date_str = datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d")
        out[date_str] = val
    if not out:
        raise ValueError(f"Yahoo Finance 无有效收盘价: {symbol}")
    return out


def compute_overnight_volatility_snapshot(
    gld_closes: dict[str, float],
    gvz_closes: dict[str, float],
    as_of_trade_date: str,
    *,
    lookback_days: int = GVZ_LOOKBACK_DAYS,
    high_vol_pct: float = GVZ_HIGH_VOL_PCT,
) -> GoldVolatilitySnapshot:
    """使用严格早于 A 股交易日的美股收盘序列计算隔夜 GVZ 60d 分位与 GLD RV7。"""
    common_dates = sorted(
        d for d in (set(gld_closes.keys()) & set(gvz_closes.keys())) if d < as_of_trade_date
    )
    need_days = max(lookback_days + 1, RV7_TRADING_DAYS + 1)
    if len(common_dates) < need_days:
        return GoldVolatilitySnapshot(
            status="unavailable",
            as_of_date=common_dates[-1] if common_dates else None,
            gvz=None,
            gvz_pct_60d=None,
            rv7=None,
            spread_gvz_rv7=None,
            is_high_vol=None,
            is_iv_inverted=None,
            error=f"隔夜 GVZ/GLD 有效样本不足（{len(common_dates)}/{need_days} 天）",
        )

    latest_date = common_dates[-1]
    latest_gvz = gvz_closes[latest_date]
    gvz_window = [gvz_closes[d] for d in common_dates[-(lookback_days + 1) :]]
    gvz_pct = sum(1 for x in gvz_window if x <= latest_gvz) / len(gvz_window)

    gld_window = [gld_closes[d] for d in common_dates[-(RV7_TRADING_DAYS + 1) :]]
    log_rets = [math.log(b / a) for a, b in zip(gld_window, gld_window[1:])]
    mean_r = sum(log_rets) / len(log_rets)
    var = sum((r - mean_r) ** 2 for r in log_rets) / (len(log_rets) - 1)
    rv7 = math.sqrt(max(0.0, var)) * ANN_FACTOR

    spread = latest_gvz - rv7
    is_high_vol = gvz_pct >= high_vol_pct
    is_iv_inverted = latest_gvz < rv7

    return GoldVolatilitySnapshot(
        status="ok",
        as_of_date=latest_date,
        gvz=round(latest_gvz, 2),
        gvz_pct_60d=round(gvz_pct, 4),
        rv7=round(rv7, 2),
        spread_gvz_rv7=round(spread, 2),
        is_high_vol=is_high_vol,
        is_iv_inverted=is_iv_inverted,
        error="",
    )


def fetch_overnight_gold_volatility(
    as_of_trade_date: str,
    timeout: int = 12,
) -> GoldVolatilitySnapshot:
    """拉取隔夜美股 ^GVZ 与 GLD 日线并计算双排雷快照（失败时优雅降级，不阻断简报）。"""
    try:
        gld_closes = _fetch_yahoo_daily_closes("GLD", range_str="6mo", timeout=timeout)
        gvz_closes = _fetch_yahoo_daily_closes("%5EGVZ", range_str="6mo", timeout=timeout)
        return compute_overnight_volatility_snapshot(
            gld_closes=gld_closes,
            gvz_closes=gvz_closes,
            as_of_trade_date=as_of_trade_date,
        )
    except Exception as exc:
        LOGGER.warning("隔夜 GVZ/GLD 波动率拉取失败（不影响简报推送）: %s", exc)
        return GoldVolatilitySnapshot(
            status="unavailable",
            as_of_date=None,
            gvz=None,
            gvz_pct_60d=None,
            rv7=None,
            spread_gvz_rv7=None,
            is_high_vol=None,
            is_iv_inverted=None,
            error=str(exc),
        )


def evaluate_gold_timing(
    historical_bars: list[DailyBar],
    quote: EtfQuote,
    vol: GoldVolatilitySnapshot,
) -> GoldTimingSignal:
    """计算 MA60 + 隔夜 GVZ 双排雷三档动态目标仓位（0% / 50% / 100%）。"""
    effective = build_effective_bars(historical_bars, quote)
    if len(effective) < MA60_PERIOD:
        return GoldTimingSignal(
            ma60=None,
            bias_ma60_pct=None,
            above_ma60=None,
            target_position_pct=None,
            regime_label="数据不足（等待日K补齐）",
            reason=f"有效日K仅 {len(effective)} 根，需至少 {MA60_PERIOD} 根计算 MA60",
            vol=vol,
        )

    ma60_closes = [bar.close for bar in effective[-MA60_PERIOD:]]
    ma60 = round(sum(ma60_closes) / len(ma60_closes), 3)
    bias_ma60_pct = round((quote.price - ma60) / ma60 * 100.0, 2) if ma60 > 0 else 0.0
    above_ma60 = quote.price > ma60

    if not above_ma60:
        return GoldTimingSignal(
            ma60=ma60,
            bias_ma60_pct=bias_ma60_pct,
            above_ma60=False,
            target_position_pct=0,
            regime_label="空仓避险",
            reason=f"现价 {quote.price:.3f} ≤ MA60 {ma60:.3f}（{bias_ma60_pct:+.2f}%），季线走弱，空仓吃货基/逆回购",
            vol=vol,
        )

    if vol.status != "ok" or vol.gvz is None or vol.gvz_pct_60d is None or vol.rv7 is None:
        return GoldTimingSignal(
            ma60=ma60,
            bias_ma60_pct=bias_ma60_pct,
            above_ma60=True,
            target_position_pct=50,
            regime_label="趋势向上·波动率缺失降级半仓",
            reason=f"现价高于 MA60 {ma60:.3f}（{bias_ma60_pct:+.2f}%），但隔夜 GVZ 暂不可用，保守维持 50% 半仓",
            vol=vol,
        )

    alerts: list[str] = []
    if vol.is_high_vol:
        alerts.append(f"GVZ {vol.gvz:.2f} 处于高波区（60日 P{vol.gvz_pct_60d * 100:.0f} ≥ P75）")
    if vol.is_iv_inverted:
        alerts.append(f"IV 倒挂（GVZ {vol.gvz:.2f} < RV7 {vol.rv7:.2f}）")

    if alerts:
        return GoldTimingSignal(
            ma60=ma60,
            bias_ma60_pct=bias_ma60_pct,
            above_ma60=True,
            target_position_pct=50,
            regime_label="趋势延续·波动警戒半仓",
            reason=f"现价高于 MA60（{bias_ma60_pct:+.2f}%），但触发{'且'.join(alerts)}，减半防守",
            vol=vol,
        )

    return GoldTimingSignal(
        ma60=ma60,
        bias_ma60_pct=bias_ma60_pct,
        above_ma60=True,
        target_position_pct=100,
        regime_label="趋势主升·满仓",
        reason=(
            f"现价高于 MA60（{bias_ma60_pct:+.2f}%），且隔夜 GVZ {vol.gvz:.2f}"
            f"（P{vol.gvz_pct_60d * 100:.0f} < P75）≥ RV7 {vol.rv7:.2f}，双排雷通过"
        ),
        vol=vol,
    )
