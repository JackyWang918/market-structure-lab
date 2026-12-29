"""Binance USDⓈ-M 公开行情、候选池扫描与 LIVE 实盘下单客户端。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import hashlib
import hmac
import time
from time import sleep
from urllib.parse import urlencode

import requests

from .config import BINANCE_URL, REQUEST_TIMEOUT, RuntimeConfig
from .strategy import CoinCandidate


def _make_session(proxy: str = "") -> requests.Session:
    sess = requests.Session()
    if proxy:
        sess.proxies.update({"http": proxy, "https": proxy})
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


# =============================================================================
# LIVE 实盘交易客户端（Binance USDⓈ-M Futures，支持单向/双向持仓与 Algo 条件止损）
# =============================================================================


class ExchangeApiError(RuntimeError):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SymbolFilter:
    step_size: Decimal
    tick_size: Decimal
    min_notional: float
    min_qty: Decimal


def _fmt_decimal(d: Decimal) -> str:
    s = f"{d.normalize():f}"
    return s if "." not in s else s.rstrip("0").rstrip(".")


def round_qty_down(qty: float, step_size: Decimal) -> Decimal:
    if qty <= 0 or step_size <= 0:
        return Decimal("0")
    return (Decimal(str(qty)) / step_size).to_integral_value(rounding=ROUND_DOWN) * step_size


def round_price_tick(price: float, tick_size: Decimal) -> Decimal:
    if price <= 0 or tick_size <= 0:
        return Decimal("0")
    return (Decimal(str(price)) / tick_size).to_integral_value(rounding=ROUND_HALF_UP) * tick_size


def _parse_api_code(raw: object) -> int | None:
    if raw is None:
        return None
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None


class CsMomFuturesClient:
    """币安 USDⓈ-M 永续实盘下单客户端（仅 LIVE 模式使用，支持双向 LONG/SHORT 与主账户防撞）。"""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        *,
        base_url: str = BINANCE_URL,
        proxy: str = "",
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.session = _make_session(proxy)
        if api_key:
            self.session.headers.update({"X-MBX-APIKEY": api_key})
        self._hedge_mode: bool | None = None
        self._filters_cache: dict[str, SymbolFilter] = {}
        self._max_lev_cache: dict[str, int] = {}

    def _public_get(self, path: str, **params: str | int):
        url = f"{self.base_url}{path}"
        for attempt in range(3):
            try:
                resp = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT)
                data = resp.json()
                if resp.status_code >= 400:
                    raise ExchangeApiError(
                        f"GET {path} 失败: {data}",
                        code=_parse_api_code(data.get("code")) if isinstance(data, dict) else resp.status_code,
                    )
                return data
            except requests.RequestException as exc:
                if attempt == 2:
                    raise ExchangeApiError(f"GET {path} 网络异常: {exc}") from exc
                sleep(1.5 * (attempt + 1))
        raise ExchangeApiError(f"GET {path} 未知异常")

    def _signed(self, path: str, method: str = "GET", **params: str | int):
        if not self.api_key or not self.api_secret:
            raise ExchangeApiError("未配置 CS_MOM/BINANCE API KEY / SECRET")
        method_upper = method.upper()
        attempts = 3 if method_upper == "GET" else 1
        last_exc: Exception | None = None

        for attempt in range(attempts):
            payload = {k: str(v) for k, v in params.items() if v is not None}
            payload["timestamp"] = str(int(time.time() * 1000))
            payload["recvWindow"] = "5000"
            qs = urlencode(payload)
            sig = hmac.new(self.api_secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256).hexdigest()
            url = f"{self.base_url}{path}?{qs}&signature={sig}"
            try:
                resp = self.session.request(method_upper, url, timeout=REQUEST_TIMEOUT)
                if resp.status_code >= 500 and method_upper == "GET" and attempt < attempts - 1:
                    sleep(1.0 * (attempt + 1))
                    continue
                data = resp.json()
            except (requests.RequestException, ValueError) as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    sleep(1.0 * (attempt + 1))
                    continue
                raise ExchangeApiError(f"{method_upper} {path} 网络异常: {exc}") from exc
            code = _parse_api_code(data.get("code")) if isinstance(data, dict) else None
            if resp.status_code >= 400 or (code is not None and code < 0):
                raise ExchangeApiError(
                    f"{method_upper} {path} 错误({code or resp.status_code}): {data}",
                    code=code if code is not None else resp.status_code,
                )
            return data
        raise ExchangeApiError(f"{method_upper} {path} 网络异常: {last_exc}")

    def get_symbol_filter(self, symbol: str) -> SymbolFilter:
        if symbol in self._filters_cache:
            return self._filters_cache[symbol]
        info = self._public_get("/fapi/v1/exchangeInfo")
        for item in info.get("symbols", []):
            sym = item.get("symbol")
            step = Decimal("0.001")
            tick = Decimal("0.01")
            min_qty = Decimal("0")
            min_notional = 5.0
            for f in item.get("filters", []):
                ft = f.get("filterType")
                if ft == "LOT_SIZE":
                    step = Decimal(f["stepSize"])
                    min_qty = Decimal(f.get("minQty", "0"))
                elif ft == "PRICE_FILTER":
                    tick = Decimal(f["tickSize"])
                elif ft == "MIN_NOTIONAL":
                    min_notional = float(f["notional"])
            self._filters_cache[sym] = SymbolFilter(
                step_size=step,
                tick_size=tick,
                min_notional=min_notional,
                min_qty=min_qty,
            )
        if symbol not in self._filters_cache:
            raise ExchangeApiError(f"exchangeInfo 未找到合约 {symbol}")
        return self._filters_cache[symbol]

    def get_max_leverage(self, symbol: str, default_max: int = 10) -> int:
        if not self._max_lev_cache:
            try:
                rows = self._signed("/fapi/v1/leverageBracket")
                if isinstance(rows, list):
                    for item in rows:
                        sym = str(item.get("symbol", ""))
                        brackets = item.get("brackets") or []
                        if sym and brackets:
                            self._max_lev_cache[sym] = int(brackets[0].get("initialLeverage", default_max))
            except ExchangeApiError:
                return default_max
        return self._max_lev_cache.get(symbol, default_max)

    def read_hedge_mode(self) -> bool:
        if self._hedge_mode is None:
            res = self._signed("/fapi/v1/positionSide/dual")
            self._hedge_mode = bool(res.get("dualSidePosition", False))
        return self._hedge_mode

    def get_account_summary(self) -> dict[str, float]:
        """读取账户 USDT 钱包余额、可用余额与总权益。"""
        acc = self._signed("/fapi/v2/account")
        return {
            "wallet_balance": float(acc.get("totalWalletBalance", 0.0)),
            "available_balance": float(acc.get("availableBalance", 0.0)),
            "margin_balance": float(acc.get("totalMarginBalance", 0.0)),
            "unrealized_pnl": float(acc.get("totalUnrealizedProfit", 0.0)),
        }

    def get_all_positions(self) -> dict[tuple[str, str], dict]:
        """单次请求获取账户所有非零持仓，键为 (symbol, 'LONG'|'SHORT')。"""
        rows = self._signed("/fapi/v2/positionRisk")
        out: dict[tuple[str, str], dict] = {}
        for r in rows:
            amt = Decimal(str(r.get("positionAmt", "0")))
            if amt == 0:
                continue
            sym = str(r.get("symbol", ""))
            side = "LONG" if amt > 0 else "SHORT"
            out[(sym, side)] = {
                "symbol": sym,
                "side": side,
                "qty": abs(amt),
                "entry_price": float(r.get("entryPrice", 0.0)),
                "mark_price": float(r.get("markPrice", 0.0)),
                "unrealized_pnl": float(r.get("unRealizedProfit", 0.0)),
            }
        return out

    def has_any_position(self, symbol: str, positions_cache: dict[tuple[str, str], dict] | None = None) -> bool:
        """检查主账户该币种是否已有任意方向持仓（用于防与 H3b / funding-snipe 等策略撞仓）。"""
        pos_map = positions_cache if positions_cache is not None else self.get_all_positions()
        return any(sym == symbol for (sym, _) in pos_map)

    def ensure_symbol_settings(self, symbol: str, margin_type: str, target_leverage: int) -> int:
        """设置全仓/逐仓模式并按平台最大杠杆向下钳位设置杠杆，返回实际生效杠杆。"""
        try:
            self._signed("/fapi/v1/marginType", method="POST", symbol=symbol, marginType=margin_type)
        except ExchangeApiError as exc:
            # -4046: No need to change margin type; -4048/-4067: 已有仓位或挂单时无法切换
            if exc.code not in (-4046, -4048, -4067):
                raise
        max_lev = self.get_max_leverage(symbol, default_max=target_leverage)
        eff_lev = max(1, min(target_leverage, max_lev))
        self._signed("/fapi/v1/leverage", method="POST", symbol=symbol, leverage=str(eff_lev))
        return eff_lev

    def _resolve_fill_avg_price(self, symbol: str, resp: dict) -> float:
        avg_px = float(resp.get("avgPrice") or 0.0)
        if avg_px > 0:
            return avg_px
        oid = resp.get("orderId")
        if oid:
            try:
                od = self._signed("/fapi/v1/order", symbol=symbol, orderId=str(oid))
                avg_px = float(od.get("avgPrice") or 0.0)
                if avg_px > 0:
                    return avg_px
            except ExchangeApiError:
                pass
        tick = self._public_get("/fapi/v1/ticker/price", symbol=symbol)
        return float(tick["price"])

    def place_market_open(
        self,
        *,
        symbol: str,
        side: str,               # "LONG" | "SHORT"
        quantity: Decimal,
        client_order_id: str,
    ) -> dict:
        """市价开仓（LONG -> BUY, SHORT -> SELL）。"""
        hedge = self.read_hedge_mode()
        order_side = "BUY" if side == "LONG" else "SELL"
        params = {
            "symbol": symbol,
            "side": order_side,
            "type": "MARKET",
            "quantity": _fmt_decimal(quantity),
            "positionSide": side if hedge else "BOTH",
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        resp = self._signed("/fapi/v1/order", method="POST", **params)
        avg_px = self._resolve_fill_avg_price(symbol, resp)
        return {
            "order_id": str(resp.get("orderId")),
            "avg_price": avg_px,
            "executed_qty": Decimal(str(resp.get("executedQty") or quantity)),
        }

    def place_market_close(
        self,
        *,
        symbol: str,
        side: str,               # "LONG" | "SHORT"（待平持仓方向）
        quantity: Decimal,
        client_order_id: str,
    ) -> dict:
        """市价平仓（平 LONG -> SELL, 平 SHORT -> BUY）。"""
        hedge = self.read_hedge_mode()
        order_side = "SELL" if side == "LONG" else "BUY"
        params = {
            "symbol": symbol,
            "side": order_side,
            "type": "MARKET",
            "quantity": _fmt_decimal(quantity),
            "positionSide": side if hedge else "BOTH",
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        if not hedge:
            params["reduceOnly"] = "true"
        resp = self._signed("/fapi/v1/order", method="POST", **params)
        avg_px = self._resolve_fill_avg_price(symbol, resp)
        return {
            "order_id": str(resp.get("orderId")),
            "avg_price": avg_px,
            "executed_qty": Decimal(str(resp.get("executedQty") or quantity)),
        }

    def place_sl_stop_market(
        self,
        *,
        symbol: str,
        side: str,               # "LONG" | "SHORT"（被保护的持仓方向）
        quantity: Decimal,
        stop_price: float,
        client_order_id: str,
    ) -> dict:
        """通过币安条件单 Algo Order API 挂 MARK_PRICE 单腿硬止损单。"""
        filt = self.get_symbol_filter(symbol)
        px_dec = round_price_tick(stop_price, filt.tick_size)
        hedge = self.read_hedge_mode()
        close_side = "SELL" if side == "LONG" else "BUY"
        params = {
            "symbol": symbol,
            "side": close_side,
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "triggerPrice": _fmt_decimal(px_dec),
            "quantity": _fmt_decimal(quantity),
            "positionSide": side if hedge else "BOTH",
            "workingType": "MARK_PRICE",
            "priceProtect": "TRUE",
            "clientAlgoId": client_order_id,
        }
        if not hedge:
            params["reduceOnly"] = "true"
        resp = self._signed("/fapi/v1/algoOrder", method="POST", **params)
        return {"order_id": str(resp.get("algoId")), "stop_price": float(px_dec)}

    def cancel_algo_order(self, order_id: str | None) -> bool:
        if not order_id:
            return False
        try:
            self._signed("/fapi/v1/algoOrder", method="DELETE", algoId=str(order_id))
            return True
        except ExchangeApiError as exc:
            if exc.code in (-2011, -2013, -4003):
                return False
            raise

    def fetch_recent_close_price(self, symbol: str, pos_side: str, start_time_ms: int) -> float | None:
        """查询某仓位开仓后最近的平仓成交均价（用于交易所端止损成交后精确记账）。"""
        close_order_side = "SELL" if pos_side == "LONG" else "BUY"
        try:
            trades = self._signed(
                "/fapi/v1/userTrades",
                symbol=symbol,
                startTime=str(start_time_ms),
                limit="30",
            )
        except ExchangeApiError:
            return None
        if not isinstance(trades, list):
            return None
        matched = [t for t in trades if str(t.get("side", "")).upper() == close_order_side]
        if not matched:
            return None
        tot_qty = sum(float(t.get("qty", 0.0)) for t in matched)
        if tot_qty <= 0:
            return None
        tot_quote = sum(float(t.get("price", 0.0)) * float(t.get("qty", 0.0)) for t in matched)
        return tot_quote / tot_qty
