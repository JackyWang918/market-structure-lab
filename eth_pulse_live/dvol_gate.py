"""波动率排雷门控（DVOL 双排雷 + 纯本地 RV7 降级兜底）。

核心规则（两年全周期 5x3 参数高原验证）：
  - 主规则（Deribit ETH DVOL）：允许开仓当且仅当
      1) DVOL < 60d P75（避开恐慌高波区）
      2) DVOL >= RV7（避开暴动后 IV 倒挂余震期）
  - 降级兜底（Deribit API 临时不可达时自动切换，零单点故障）：
      纯本地 1h K 线计算 RV7 < 60d P70
  - 仅拦截新开仓与反手开仓，绝不影响已有持仓的正常出场或 -3% 盘中硬止损。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
import math
import time
import urllib.request

from zec_replay.data import Candle

from .config import (
    DVOL_LOOKBACK_DAYS,
    DVOL_MAX_PCT,
    DVOL_MIN_SPREAD_RV7,
    REQUEST_TIMEOUT,
    RV7_FALLBACK_MAX_PCT,
    SYMBOL,
)
from .exchange import fetch_closed_1h_candles

LOGGER = logging.getLogger(__name__)

DERIBIT_DVOL_URL = "https://www.deribit.com/api/v2/public/get_volatility_index_data"
HOURS_PER_DAY = 24
RV7_HOURS = 168  # 7 days
ANN_FACTOR = math.sqrt(8760.0) * 100.0


@dataclass(frozen=True)
class VolatilityGateSnapshot:
    enabled: bool
    allow_entry: bool
    source: str  # "deribit_dvol" | "local_rv7_fallback" | "disabled" | "bypass_error"
    dvol: float | None
    dvol_pct_60d: float | None
    rv7: float | None
    rv7_pct_60d: float | None
    reason: str

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "allow_entry": self.allow_entry,
            "source": self.source,
            "dvol": round(self.dvol, 2) if self.dvol is not None else None,
            "dvol_pct_60d": round(self.dvol_pct_60d, 4) if self.dvol_pct_60d is not None else None,
            "rv7": round(self.rv7, 2) if self.rv7 is not None else None,
            "rv7_pct_60d": round(self.rv7_pct_60d, 4) if self.rv7_pct_60d is not None else None,
            "reason": self.reason,
        }


def compute_rv7_from_closes(closes: list[float]) -> float | None:
    """使用最近 169 根收盘价（168 个小时对数收益率）计算年化 RV7（百分比口径，如 62.5）。"""
    if len(closes) < RV7_HOURS + 1:
        return None
    window = closes[-(RV7_HOURS + 1) :]
    log_rets: list[float] = []
    for a, b in zip(window, window[1:]):
        if a <= 0 or b <= 0:
            return None
        log_rets.append(math.log(b / a))
    m = len(log_rets)
    if m < 2:
        return None
    mean_r = sum(log_rets) / m
    var = sum((r - mean_r) ** 2 for r in log_rets) / (m - 1)
    return math.sqrt(max(0.0, var)) * ANN_FACTOR


def compute_rv7_60d_percentile(closes: list[float], lookback_days: int = DVOL_LOOKBACK_DAYS) -> tuple[float | None, float | None]:
    """计算当前 RV7 及其在过去 lookback_days 天内的分位（每 6 小时采样一次，与回测一致）。"""
    need = lookback_days * HOURS_PER_DAY + RV7_HOURS + 1
    if len(closes) < need:
        return compute_rv7_from_closes(closes), None

    n = len(closes)
    # Prefix sums of hourly log returns and squares for O(1) rolling RV7
    ps1 = [0.0] * n
    ps2 = [0.0] * n
    for i in range(1, n):
        a, b = closes[i - 1], closes[i]
        lr = math.log(b / a) if (a > 0 and b > 0) else 0.0
        ps1[i] = ps1[i - 1] + lr
        ps2[i] = ps2[i - 1] + lr * lr

    def _rv7_at(idx: int) -> float:
        s1 = ps1[idx] - ps1[idx - RV7_HOURS]
        s2 = ps2[idx] - ps2[idx - RV7_HOURS]
        var = max(0.0, (s2 - (s1 * s1) / RV7_HOURS) / (RV7_HOURS - 1))
        return math.sqrt(var) * ANN_FACTOR

    cur_idx = n - 1
    cur_rv7 = _rv7_at(cur_idx)
    start_idx = cur_idx - lookback_days * HOURS_PER_DAY
    samples = [_rv7_at(j) for j in range(start_idx, cur_idx + 1, 6)]
    if samples[-1] != cur_rv7:
        samples.append(cur_rv7)
    pct = sum(1 for x in samples if x <= cur_rv7) / len(samples)
    return cur_rv7, pct


def fetch_deribit_dvol_history(
    cutoff_utc: datetime,
    *,
    currency: str = "ETH",
    lookback_days: int = DVOL_LOOKBACK_DAYS,
    proxy: str = "",
    timeout: int = REQUEST_TIMEOUT,
) -> list[tuple[int, float]]:
    """拉取截至 cutoff_utc 过去 lookback_days 天的 1h DVOL 收盘序列 [(ts_ms, close), ...]。"""
    end_ms = int(cutoff_utc.astimezone(UTC).timestamp() * 1000)
    start_ms = end_ms - lookback_days * HOURS_PER_DAY * 3_600_000
    chunk_ms = 900 * 3_600_000  # Deribit 每次最多返回 1000 条，按 900 小时分页

    if proxy:
        p = proxy if "://" in proxy else f"http://{proxy}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": p, "https": p}))
    else:
        opener = urllib.request.build_opener()

    by_ts: dict[int, float] = {}
    cur_end = end_ms
    while cur_end > start_ms:
        cur_start = max(start_ms, cur_end - chunk_ms)
        url = (
            f"{DERIBIT_DVOL_URL}?currency={currency}"
            f"&start_timestamp={cur_start}&end_timestamp={cur_end}&resolution=3600"
        )
        payload = None
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "market-structure-lab/1.0"})
                with opener.open(req, timeout=timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                time.sleep(0.5 + attempt * 0.5)
        if payload is None:
            raise RuntimeError(f"Deribit DVOL 请求失败: {last_err}")

        data = payload.get("result", {}).get("data", [])
        if not data:
            cur_end = cur_start
            continue
        for item in data:
            ts_ms = int(item[0])
            if start_ms <= ts_ms <= end_ms:
                by_ts[ts_ms] = float(item[4])  # close
        cur_end = cur_start

    return sorted(by_ts.items())


def evaluate_dvol_gate(
    dvol_history: list[tuple[int, float]],
    rv7: float | None,
    *,
    max_pct: float = DVOL_MAX_PCT,
    min_spread_rv7: float = DVOL_MIN_SPREAD_RV7,
) -> VolatilityGateSnapshot:
    """根据已拉取的 DVOL 60d 序列与本地 RV7 计算双排雷门控结论。"""
    if len(dvol_history) < 120 or rv7 is None:
        raise ValueError(f"DVOL 样本不足（{len(dvol_history)} 条）或 RV7 缺失。")

    cur_dvol = dvol_history[-1][1]
    vals = [v for _, v in dvol_history]
    # 每 6 小时采样一次（与回测一致），并确保包含最新点
    sampled = vals[::6]
    if sampled[-1] != cur_dvol:
        sampled.append(cur_dvol)
    dvol_pct = sum(1 for x in sampled if x <= cur_dvol) / len(sampled)
    spread = cur_dvol - rv7

    high_vol = dvol_pct >= max_pct
    inverted = spread < min_spread_rv7
    allow = (not high_vol) and (not inverted)

    if allow:
        reason = (
            f"波动率排雷通过：DVOL {cur_dvol:.1f} (60d P{dvol_pct * 100:.0f} < P{max_pct * 100:.0f}) "
            f"且 DVOL-RV7={spread:+.1f} ≥ {min_spread_rv7:+.1f}"
        )
    else:
        reasons = []
        if high_vol:
            reasons.append(f"DVOL {cur_dvol:.1f} 处于高波区 (60d P{dvol_pct * 100:.0f} ≥ P{max_pct * 100:.0f})")
        if inverted:
            reasons.append(f"IV倒挂 (DVOL {cur_dvol:.1f} < RV7 {rv7:.1f}, 差值 {spread:+.1f})")
        reason = "波动率排雷拦截：" + " 且 ".join(reasons)

    return VolatilityGateSnapshot(
        enabled=True,
        allow_entry=allow,
        source="deribit_dvol",
        dvol=cur_dvol,
        dvol_pct_60d=dvol_pct,
        rv7=rv7,
        rv7_pct_60d=None,
        reason=reason,
    )


def evaluate_rv7_fallback_gate(
    closes_1h: list[float],
    *,
    lookback_days: int = DVOL_LOOKBACK_DAYS,
    max_pct: float = RV7_FALLBACK_MAX_PCT,
) -> VolatilityGateSnapshot:
    """Deribit 不可达时的纯本地降级兜底：RV7 < 60d P70。"""
    rv7, rv7_pct = compute_rv7_60d_percentile(closes_1h, lookback_days=lookback_days)
    if rv7 is None or rv7_pct is None:
        return VolatilityGateSnapshot(
            enabled=True,
            allow_entry=True,
            source="bypass_error",
            dvol=None,
            dvol_pct_60d=None,
            rv7=rv7,
            rv7_pct_60d=rv7_pct,
            reason="本地 RV7 60d 数据不足，跳过排雷放行",
        )
    allow = rv7_pct < max_pct
    if allow:
        reason = f"[本地RV7降级] 排雷通过：RV7 {rv7:.1f} (60d P{rv7_pct * 100:.0f} < P{max_pct * 100:.0f})"
    else:
        reason = f"[本地RV7降级] 排雷拦截：RV7 {rv7:.1f} 处于高波区 (60d P{rv7_pct * 100:.0f} ≥ P{max_pct * 100:.0f})"
    return VolatilityGateSnapshot(
        enabled=True,
        allow_entry=allow,
        source="local_rv7_fallback",
        dvol=None,
        dvol_pct_60d=None,
        rv7=rv7,
        rv7_pct_60d=rv7_pct,
        reason=reason,
    )


def collect_volatility_gate(
    cutoff_utc: datetime,
    candles_1h: tuple[Candle, ...],
    *,
    enabled: bool = True,
    currency: str = "ETH",
    symbol: str = SYMBOL,
    proxy: str = "",
) -> VolatilityGateSnapshot:
    """整点采集波动率门控快照：优先 Deribit DVOL 双排雷，失败自动降级纯本地 RV7 < 60d P70。"""
    if not enabled:
        return VolatilityGateSnapshot(
            enabled=False,
            allow_entry=True,
            source="disabled",
            dvol=None,
            dvol_pct_60d=None,
            rv7=None,
            rv7_pct_60d=None,
            reason="波动率排雷已关闭",
        )

    closes = [float(c.close) for c in candles_1h]
    rv7 = compute_rv7_from_closes(closes)
    try:
        dvol_hist = fetch_deribit_dvol_history(
            cutoff_utc,
            currency=currency,
            lookback_days=DVOL_LOOKBACK_DAYS,
            proxy=proxy,
        )
        return evaluate_dvol_gate(dvol_hist, rv7)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Deribit DVOL 获取失败，自动降级为纯本地 RV7<60d P70 排雷: %s", exc)
        try:
            need_bars = DVOL_LOOKBACK_DAYS * HOURS_PER_DAY + RV7_HOURS + 24
            if len(closes) < need_bars:
                long_candles = fetch_closed_1h_candles(cutoff_utc, bars=need_bars, symbol=symbol)
                closes = [float(c.close) for c in long_candles]
            return evaluate_rv7_fallback_gate(closes)
        except Exception as fb_exc:  # noqa: BLE001
            LOGGER.warning("本地 RV7 60d 降级拉取亦失败，放行不阻塞主线: %s", fb_exc)
            return VolatilityGateSnapshot(
                enabled=True,
                allow_entry=True,
                source="bypass_error",
                dvol=None,
                dvol_pct_60d=None,
                rv7=rv7,
                rv7_pct_60d=None,
                reason=f"波动率排雷数据异常（已放行）：{fb_exc}",
            )
