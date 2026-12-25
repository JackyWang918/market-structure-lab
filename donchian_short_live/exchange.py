"""Binance USDⓈ-M 公开行情抓取与 ETH 宏观 DVOL 双排雷门控（零 API Key 需求）。"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from time import sleep

import requests

from eth_pulse_live.dvol_gate import (
    VolatilityGateSnapshot,
    compute_rv7_from_closes,
    evaluate_dvol_gate,
    evaluate_rv7_fallback_gate,
    fetch_deribit_dvol_history,
)

from .config import BINANCE_URL, REQUEST_TIMEOUT, RuntimeConfig
from .storage import get_state, set_state
from .strategy import Bar1h


def _make_session(proxy: str = "") -> requests.Session:
    sess = requests.Session()
    if proxy:
        p = proxy if "://" in proxy else f"http://{proxy}"
        sess.proxies.update({"http": p, "https": p})
    return sess


def _get_json(session: requests.Session, path: str, params: dict | None = None):
    url = f"{BINANCE_URL}{path}"
    for attempt in range(4):
        try:
            resp = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if resp.status_code in (429, 418):
                ra = resp.headers.get("Retry-After")
                wait_s = int(ra) + 2 if (ra and ra.isdigit()) else min(30, 5 * (attempt + 1))
                sleep(wait_s)
                continue
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException:
            if attempt == 3:
                raise
            sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Failed GET {url}")


def fetch_premium_index_map(proxy: str = "") -> dict[str, tuple[float, float]]:
    """单次请求获取全市场永续合约 (mark_price, last_funding_rate)。"""
    sess = _make_session(proxy)
    data = _get_json(sess, "/fapi/v1/premiumIndex")
    out: dict[str, tuple[float, float]] = {}
    for item in data:
        sym = str(item.get("symbol", ""))
        if not sym:
            continue
        try:
            mp = float(item.get("markPrice", 0.0))
            fr = float(item.get("lastFundingRate", 0.0))
            if mp > 0:
                out[sym] = (mp, fr)
        except (TypeError, ValueError):
            continue
    return out


def fetch_closed_1h_bars(
    session: requests.Session,
    symbol: str,
    *,
    limit: int = 80,
    now_ms: int | None = None,
) -> list[Bar1h]:
    """拉取已收盘 1h K 线（自动剔除最后一根未收盘 K 线）。"""
    ref_ms = now_ms if now_ms is not None else int(datetime.now(UTC).timestamp() * 1000)
    raw = _get_json(session, "/fapi/v1/klines", {"symbol": symbol, "interval": "1h", "limit": limit})
    bars: list[Bar1h] = []
    for k in raw:
        close_ms = int(k[6])
        if close_ms >= ref_ms:
            continue
        bars.append(
            Bar1h(
                open_time_ms=int(k[0]),
                close_time_ms=close_ms,
                open=float(k[1]),
                high=float(k[2]),
                low=float(k[3]),
                close=float(k[4]),
                quote_volume=float(k[7]),
                taker_buy_quote_volume=float(k[10]),
            )
        )
    return bars


def fetch_closed_4h_closes(
    session: requests.Session,
    symbol: str,
    *,
    limit: int = 120,
    now_ms: int | None = None,
) -> list[float]:
    """拉取已收盘 4h 收盘价序列（足够预热 EMA60，严格剔除未收盘 K 线）。"""
    ref_ms = now_ms if now_ms is not None else int(datetime.now(UTC).timestamp() * 1000)
    raw = _get_json(session, "/fapi/v1/klines", {"symbol": symbol, "interval": "4h", "limit": limit})
    closes: list[float] = []
    for k in raw:
        if int(k[6]) >= ref_ms:
            continue
        closes.append(float(k[4]))
    return closes


def fetch_eth_1h_closes_for_gate(
    session: requests.Session,
    *,
    need_hours: int = 1700,
    now_ms: int | None = None,
) -> list[float]:
    """分页拉取 ETHUSDT 已收盘 1h 收盘价，满足 60d RV7 分位兜底计算（约 1650~1700 根）。"""
    ref_ms = now_ms if now_ms is not None else int(datetime.now(UTC).timestamp() * 1000)
    by_ts: dict[int, float] = {}
    end_ms = ref_ms
    while len(by_ts) < need_hours:
        raw = _get_json(
            session,
            "/fapi/v1/klines",
            {"symbol": "ETHUSDT", "interval": "1h", "endTime": end_ms, "limit": 1000},
        )
        if not raw:
            break
        added = 0
        for k in raw:
            open_ms = int(k[0])
            close_ms = int(k[6])
            if close_ms >= ref_ms:
                continue
            if open_ms not in by_ts:
                by_ts[open_ms] = float(k[4])
                added += 1
        earliest = int(raw[0][0])
        if added == 0 or earliest >= end_ms:
            break
        end_ms = earliest - 1
        sleep(0.05)
    return [by_ts[t] for t in sorted(by_ts)][-need_hours:]


def evaluate_eth_macro_vol_gate(cfg: RuntimeConfig, now_utc: datetime) -> VolatilityGateSnapshot:
    """复用 eth_pulse_live 同源 ETH DVOL 双排雷门控（Deribit 异常时自动降级本地 ETH RV7 < 60d P70）。"""
    if not cfg.dvol_gate_enabled:
        return VolatilityGateSnapshot(
            enabled=False,
            allow_entry=True,
            source="disabled",
            dvol=None,
            dvol_pct_60d=None,
            rv7=None,
            rv7_pct_60d=None,
            reason="波动率门控已关闭",
        )

    session = _make_session(cfg.proxy)
    now_ms = int(now_utc.timestamp() * 1000)
    try:
        eth_closes = fetch_eth_1h_closes_for_gate(session, need_hours=cfg.dvol_lookback_days * 24 + 200, now_ms=now_ms)
    except Exception as exc:  # noqa: BLE001
        return VolatilityGateSnapshot(
            enabled=True,
            allow_entry=True,
            source="bypass_error",
            dvol=None,
            dvol_pct_60d=None,
            rv7=None,
            rv7_pct_60d=None,
            reason=f"拉取 ETH 1h 收盘失败，保守放行: {exc}",
        )

    rv7 = compute_rv7_from_closes(eth_closes)
    try:
        dvol_hist = fetch_deribit_dvol_history(
            now_utc,
            currency="ETH",
            lookback_days=cfg.dvol_lookback_days,
            proxy=cfg.proxy,
            timeout=REQUEST_TIMEOUT,
        )
        return evaluate_dvol_gate(
            dvol_hist,
            rv7,
            max_pct=cfg.dvol_max_pct,
            min_spread_rv7=cfg.dvol_min_spread_rv7,
        )
    except Exception:  # noqa: BLE001
        return evaluate_rv7_fallback_gate(
            eth_closes,
            lookback_days=cfg.dvol_lookback_days,
            max_pct=cfg.rv7_fallback_max_pct,
        )


def fetch_top_universe_symbols(cfg: RuntimeConfig, force_refresh: bool = False) -> list[tuple[str, int]]:
    """获取剔除主线 4 币后的滚动 30d 成交额 Top N 币池 [(symbol, rank_1based), ...]。

    带 SQLite 缓存（默认每 4 小时刷新一次），保证每小时整点扫描轻量高效。
    """
    now_utc = datetime.now(UTC)
    now_ts = int(now_utc.timestamp())
    if not force_refresh:
        cached_ts = int(get_state("pool_cache_ts", "0", path=cfg.db_path) or "0")
        cached_json = get_state("pool_cache_json", "", path=cfg.db_path)
        if cached_json and (now_ts - cached_ts) < cfg.pool_cache_hours * 3600:
            try:
                rows = json.loads(cached_json)
                if isinstance(rows, list) and rows:
                    return [(str(s), int(r)) for s, r in rows]
            except Exception:
                pass

    session = _make_session(cfg.proxy)
    now_ms = now_ts * 1000
    min_onboard_ms = now_ms - cfg.min_listing_days * 86_400_000
    excl = set(cfg.exclude_symbols)

    info = _get_json(session, "/fapi/v1/exchangeInfo")
    eligible: set[str] = set()
    for s in info.get("symbols", []):
        sym = str(s.get("symbol", ""))
        if (
            sym.isascii()
            and s.get("contractType") == "PERPETUAL"
            and s.get("quoteAsset") == "USDT"
            and s.get("status") == "TRADING"
            and sym not in excl
            and int(s.get("onboardDate", now_ms)) <= min_onboard_ms
        ):
            eligible.add(sym)

    tickers = _get_json(session, "/fapi/v1/ticker/24hr")
    vol24: list[tuple[str, float]] = []
    for t in tickers:
        sym = str(t.get("symbol", ""))
        if sym in eligible:
            try:
                vol24.append((sym, float(t.get("quoteVolume", 0.0))))
            except (TypeError, ValueError):
                pass
    vol24.sort(key=lambda x: x[1], reverse=True)
    pre_syms = [s for s, _ in vol24[: max(cfg.prefilter_top_n, cfg.top_n + 30)]]

    vol30_list: list[tuple[str, float]] = []
    for sym in pre_syms:
        try:
            klines = _get_json(session, "/fapi/v1/klines", {"symbol": sym, "interval": "1d", "limit": 31})
            sleep(0.05)
        except Exception:
            continue
        if len(klines) < 20:
            continue
        closed = klines[:-1]
        vol_30d = sum(float(k[7]) for k in closed[-30:])
        vol30_list.append((sym, vol_30d))

    vol30_list.sort(key=lambda x: x[1], reverse=True)
    result = [(sym, rank_1) for rank_1, (sym, _) in enumerate(vol30_list[: cfg.top_n], start=1)]
    if result:
        set_state("pool_cache_ts", str(now_ts), path=cfg.db_path)
        set_state("pool_cache_json", json.dumps(result), path=cfg.db_path)
    return result
