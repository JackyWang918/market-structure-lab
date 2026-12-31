"""Binance USDⓈ-M 公开行情抓取、ETH 宏观 DVOL 双排雷门控与 LIVE 实盘下单客户端。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import hashlib
import hmac
import json
import time
from time import sleep
from urllib.parse import urlencode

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


class DonchianFuturesClient:
    """币安 USDⓈ-M 永续实盘下单客户端（仅 LIVE 模式使用）。"""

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
                    code = _parse_api_code(data.get("code")) if isinstance(data, dict) else resp.status_code
                    raise ExchangeApiError(
                        f"GET {path} 失败: {data}",
                        code=code if code is not None else resp.status_code,
                    )
                return data
            except requests.RequestException as exc:
                if attempt == 2:
                    raise ExchangeApiError(f"GET {path} 网络异常: {exc}") from exc
                sleep(1.5 * (attempt + 1))
        raise ExchangeApiError(f"GET {path} 未知异常")

    def _signed(self, path: str, method: str = "GET", **params: str | int):
        if not self.api_key or not self.api_secret:
            raise ExchangeApiError("未配置 DONCHIAN/HONEY BINANCE API KEY / SECRET")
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
                    f"{method_upper} {path} 错误({code if code is not None else resp.status_code}): {data}",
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

    def get_max_leverage(self, symbol: str, default_max: int = 20) -> int:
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
        """读取账户 USDT 钱包余额、可用余额与总权益（totalMarginBalance）。"""
        acc = self._signed("/fapi/v2/account")
        return {
            "wallet_balance": float(acc.get("totalWalletBalance", 0.0)),
            "available_balance": float(acc.get("availableBalance", 0.0)),
            "margin_balance": float(acc.get("totalMarginBalance", 0.0)),
            "unrealized_pnl": float(acc.get("totalUnrealizedProfit", 0.0)),
        }

    def ensure_symbol_settings(self, symbol: str, margin_type: str, target_leverage: int) -> int:
        """设置全仓/逐仓模式并按平台最大杠杆钳位设置杠杆，返回实际生效杠杆。"""
        try:
            self._signed("/fapi/v1/marginType", method="POST", symbol=symbol, marginType=margin_type)
        except ExchangeApiError as exc:
            if exc.code != -4046:  # No need to change margin type
                raise
        max_lev = self.get_max_leverage(symbol, default_max=target_leverage)
        eff_lev = max(1, min(target_leverage, max_lev))
        self._signed("/fapi/v1/leverage", method="POST", symbol=symbol, leverage=str(eff_lev))
        return eff_lev

    def get_all_short_positions(self) -> dict[str, dict]:
        """单次请求获取账户所有非零持仓，返回 {symbol: {side, qty, entry_price, mark_price, unrealized_pnl}}。"""
        rows = self._signed("/fapi/v2/positionRisk")
        out: dict[str, dict] = {}
        for r in rows:
            amt = Decimal(str(r.get("positionAmt", "0")))
            if amt == 0:
                continue
            sym = str(r.get("symbol", ""))
            out[sym] = {
                "side": "LONG" if amt > 0 else "SHORT",
                "qty": abs(amt),
                "entry_price": float(r.get("entryPrice", 0.0)),
                "mark_price": float(r.get("markPrice", 0.0)),
                "unrealized_pnl": float(r.get("unRealizedProfit", 0.0)),
            }
        return out

    def place_market_short(self, *, symbol: str, quantity: Decimal, client_order_id: str) -> dict:
        hedge = self.read_hedge_mode()
        params = {
            "symbol": symbol,
            "side": "SELL",
            "type": "MARKET",
            "quantity": _fmt_decimal(quantity),
            "positionSide": "SHORT" if hedge else "BOTH",
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        resp = self._signed("/fapi/v1/order", method="POST", **params)
        avg_px = float(resp.get("avgPrice") or 0.0)
        if avg_px <= 0:
            tick = self._public_get("/fapi/v1/ticker/price", symbol=symbol)
            avg_px = float(tick["price"])
        return {
            "order_id": str(resp.get("orderId")),
            "avg_price": avg_px,
            "executed_qty": Decimal(str(resp.get("executedQty") or quantity)),
        }

    def close_market_short(self, *, symbol: str, quantity: Decimal, client_order_id: str) -> dict:
        hedge = self.read_hedge_mode()
        params = {
            "symbol": symbol,
            "side": "BUY",
            "type": "MARKET",
            "quantity": _fmt_decimal(quantity),
            "positionSide": "SHORT" if hedge else "BOTH",
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        if not hedge:
            params["reduceOnly"] = "true"
        resp = self._signed("/fapi/v1/order", method="POST", **params)
        avg_px = float(resp.get("avgPrice") or 0.0)
        if avg_px <= 0:
            tick = self._public_get("/fapi/v1/ticker/price", symbol=symbol)
            avg_px = float(tick["price"])
        return {
            "order_id": str(resp.get("orderId")),
            "avg_price": avg_px,
            "executed_qty": Decimal(str(resp.get("executedQty") or quantity)),
        }

    def place_short_sl_stop_market(
        self,
        *,
        symbol: str,
        quantity: Decimal,
        stop_price: float,
        client_order_id: str,
    ) -> dict:
        """通过币安条件单 Algo Order API 挂空头 MARK_PRICE 硬止损/移动止损单。"""
        filt = self.get_symbol_filter(symbol)
        px_dec = round_price_tick(stop_price, filt.tick_size)
        hedge = self.read_hedge_mode()
        params = {
            "symbol": symbol,
            "side": "BUY",
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "triggerPrice": _fmt_decimal(px_dec),
            "quantity": _fmt_decimal(quantity),
            "positionSide": "SHORT" if hedge else "BOTH",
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

    def fetch_recent_buy_close_price(self, symbol: str, start_time_ms: int) -> float | None:
        """查询某空单开仓后最近的买入平仓成交均价（用于服务端止损成交后精确记账）。"""
        try:
            trades = self._signed(
                "/fapi/v1/userTrades",
                symbol=symbol,
                startTime=str(start_time_ms),
                limit="20",
            )
        except ExchangeApiError:
            return None
        if not isinstance(trades, list):
            return None
        buy_trades = [t for t in trades if str(t.get("side", "")).upper() == "BUY"]
        if not buy_trades:
            return None
        tot_qty = sum(float(t.get("qty", 0.0)) for t in buy_trades)
        if tot_qty <= 0:
            return None
        tot_quote = sum(float(t.get("price", 0.0)) * float(t.get("qty", 0.0)) for t in buy_trades)
        return tot_quote / tot_qty

    def fetch_funding_fee_sum(
        self,
        symbol: str,
        start_time_ms: int,
        end_time_ms: int | None = None,
    ) -> float | None:
        """从币安 /fapi/v1/income 汇总指定时间窗内该币种的真实资金费率流水（负数=支出，正数=收入）。"""
        cursor = int(start_time_ms)
        total = 0.0
        for _ in range(10):
            params: dict[str, str | int] = {
                "symbol": symbol,
                "incomeType": "FUNDING_FEE",
                "startTime": str(cursor),
                "limit": "1000",
            }
            if end_time_ms is not None:
                params["endTime"] = str(int(end_time_ms))
            try:
                rows = self._signed("/fapi/v1/income", **params)
            except ExchangeApiError:
                return None
            if not isinstance(rows, list) or not rows:
                break
            max_ts = cursor
            for r in rows:
                try:
                    total += float(r.get("income", 0.0))
                    ts = int(r.get("time", 0))
                    if ts > max_ts:
                        max_ts = ts
                except (TypeError, ValueError):
                    continue
            if len(rows) < 1000 or max_ts <= cursor:
                break
            cursor = max_ts + 1
            if end_time_ms is not None and cursor > end_time_ms:
                break
        return total
