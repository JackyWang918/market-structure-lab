"""Binance USDⓈ-M 公开行情与候选池扫描模块（DRY_RUN 无需 API Key）。"""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import hmac
from time import sleep
from urllib.parse import urlencode

import requests

from .config import BINANCE_URL, REQUEST_TIMEOUT, RuntimeConfig
from .strategy import CoinCandidate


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


def fetch_premium_index_map(session: requests.Session | None = None) -> dict[str, tuple[float, float]]:
    """单次请求获取全市场永续合约 (mark_price, last_funding_rate)。"""
    sess = session or requests.Session()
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


def fetch_max_leverage_map(api_key: str, api_secret: str) -> dict[str, int]:
    """只读查询币安 /fapi/v1/leverageBracket，获取全市场各币种第一档最高允许杠杆。

    若未配置 API Key 或接口异常，静默返回空字典（回退使用目标杠杆）。
    """
    if not (api_key and api_secret):
        return {}
    try:
        ts_ms = int(datetime.now(UTC).timestamp() * 1000)
        query = urlencode({"timestamp": ts_ms, "recvWindow": 10000})
        sig = hmac.new(api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
        resp = requests.get(
            f"{BINANCE_URL}/fapi/v1/leverageBracket?{query}&signature={sig}",
            headers={"X-MBX-APIKEY": api_key},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        out: dict[str, int] = {}
        for item in data:
            sym = str(item.get("symbol", ""))
            brackets = item.get("brackets") or []
            if sym and brackets:
                max_lev = int(brackets[0].get("initialLeverage", 0))
                if max_lev >= 1:
                    out[sym] = max_lev
        return out
    except Exception:
        return {}


def resolve_effective_leverage(target_leverage: int, max_leverage_map: dict[str, int], symbol: str) -> int:
    """按平台单币杠杆上限向下钳位：实际杠杆 = min(目标杠杆, 平台该币最高杠杆)。"""
    target = max(1, int(target_leverage))
    sym_max = max_leverage_map.get(symbol)
    if sym_max is None or sym_max < 1:
        return target
    return max(1, min(target, int(sym_max)))


def _select_pool_candidates(
    raw_stats: list[tuple[str, float, float, float, float]],
    *,
    rank_min: int,
    rank_max: int,
    pool_exit_rank_min: int,
    pool_exit_rank_max: int,
    active_symbols: set[str] | None = None,
) -> list[CoinCandidate]:
    """按 30d 成交额排序，选取入池区间 [rank_min, rank_max] 及已持仓出池缓冲带内的标的。"""
    held = active_symbols or set()
    ordered = sorted(raw_stats, key=lambda x: x[1], reverse=True)
    selected: list[CoinCandidate] = []
    for rank_1, (sym, v30, mom, mp, fr) in enumerate(ordered, start=1):
        in_entry = rank_min <= rank_1 <= rank_max
        in_hold_buf = (sym in held) and (pool_exit_rank_min <= rank_1 <= pool_exit_rank_max)
        if in_entry or in_hold_buf:
            selected.append(
                CoinCandidate(
                    symbol=sym,
                    vol_rank=rank_1,
                    vol_30d_usd=v30,
                    mom_14d=mom,
                    mark_price=mp,
                    last_funding_rate=fr,
                    in_entry_pool=in_entry,
                )
            )
    return selected


def fetch_ranked_candidates(
    cfg: RuntimeConfig,
    active_symbols: set[str] | None = None,
) -> list[CoinCandidate]:
    """扫描币安永续合约：计算 30d 成交额排名，截取 Rank [rank_min, rank_max] 并附带已持仓出池缓冲与 14d 涨幅。"""
    session = requests.Session()
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    min_onboard_ms = now_ms - cfg.min_listing_days * 86_400_000
    excl = set(cfg.exclude_symbols)
    held = active_symbols or set()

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
    vol24 = []
    for t in tickers:
        sym = str(t.get("symbol", ""))
        if sym in eligible:
            try:
                vol24.append((sym, float(t.get("quoteVolume", 0.0))))
            except (TypeError, ValueError):
                pass
    vol24.sort(key=lambda x: x[1], reverse=True)

    # 放宽 24h 成交额预筛（默认 Top 150），并强制包含当前已持仓的合格标的，避免老热点短时缩量引发 30d 排名漂移
    prefilter_n = max(cfg.prefilter_top_n, cfg.rank_max + 50)
    pre_syms = [s for s, _ in vol24[:prefilter_n]]
    pre_set = set(pre_syms)
    for sym in sorted(held):
        if sym in eligible and sym not in pre_set:
            pre_syms.append(sym)
            pre_set.add(sym)

    prem_map = fetch_premium_index_map(session)

    raw_stats: list[tuple[str, float, float, float, float]] = []
    # (sym, vol_30d, mom_14d, mark_price, last_fr)
    for sym in pre_syms:
        if sym not in prem_map:
            continue
        mp, fr = prem_map[sym]
        try:
            klines = _get_json(
                session,
                "/fapi/v1/klines",
                {"symbol": sym, "interval": "1d", "limit": 31},
            )
            sleep(0.08)
        except Exception:
            continue
        # 剔除最后一根未收盘日线，使用已收盘日线计算 30d 成交额；14d 动量用当前 mark_price / 14天前收盘价
        if len(klines) < cfg.lookback_days + 2:
            continue
        closed = klines[:-1]
        vol_30d = sum(float(k[7]) for k in closed[-30:])
        ref_close = float(closed[-cfg.lookback_days][4])
        if ref_close <= 0:
            continue
        mom_14d = mp / ref_close - 1.0
        raw_stats.append((sym, vol_30d, mom_14d, mp, fr))

    return _select_pool_candidates(
        raw_stats,
        rank_min=cfg.rank_min,
        rank_max=cfg.rank_max,
        pool_exit_rank_min=cfg.pool_exit_rank_min,
        pool_exit_rank_max=cfg.pool_exit_rank_max,
        active_symbols=held,
    )
