"""币安 USDⓈ-M 永续合约轻量客户端（支持公开行情、合约规格、市价开平、LIMIT 止盈单与 Algo STOP_MARKET 硬止损单）。"""

from __future__ import annotations

from decimal import Decimal
import hashlib
import hmac
import time
from urllib.parse import urlencode

import requests

from .config import BINANCE_URL, LOOKBACK_4H_BARS, REQUEST_TIMEOUT
from .strategy import Bar4h, SymbolFilter, round_price


class ExchangeApiError(RuntimeError):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


def _fmt_decimal(d: Decimal) -> str:
    s = f"{d.normalize():f}"
    return s if "." not in s else s.rstrip("0").rstrip(".")


def _parse_api_code(raw: object) -> int | None:
    if raw is None:
        return None
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None


class BinanceFuturesClient:
    def __init__(self, api_key: str = "", api_secret: str = "", base_url: str = BINANCE_URL) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        if api_key:
            self.session.headers.update({"X-MBX-APIKEY": api_key})
        self._hedge_mode: bool | None = None
        self._filters_cache: dict[str, SymbolFilter] = {}

    def _public_get(self, path: str, **params: str | int) -> dict | list:
        url = f"{self.base_url}{path}"
        for attempt in range(3):
            try:
                resp = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT)
                data = resp.json()
                if resp.status_code >= 400:
                    code = _parse_api_code(data.get("code")) if isinstance(data, dict) else resp.status_code
                    raise ExchangeApiError(f"GET {path} 失败: {data}", code=code)
                return data
            except requests.RequestException as exc:
                if attempt == 2:
                    raise ExchangeApiError(f"GET {path} 网络异常: {exc}") from exc
                time.sleep(1.5 * (attempt + 1))
        raise ExchangeApiError(f"GET {path} 未知异常")

    def _signed(self, path: str, method: str = "GET", **params: str | int) -> dict | list:
        if not self.api_key or not self.api_secret:
            raise ExchangeApiError("未配置 BINANCE_API_KEY / BINANCE_API_SECRET")
        method_upper = method.upper()
        # 仅对幂等只读 GET 请求启用超时/瞬时 5xx 重试；POST/DELETE 下单撤单不盲目重试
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
                    time.sleep(1.0 * (attempt + 1))
                    continue
                data = resp.json()
            except (requests.RequestException, ValueError) as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    self.session.close()
                    time.sleep(1.0 * (attempt + 1))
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

    # --- 公开行情 ---

    def fetch_closed_4h_bars(self, symbol: str, limit: int = LOOKBACK_4H_BARS) -> list[Bar4h]:
        """拉取已完成收盘的 4h K 线（自动剔除尚未收盘的最后一根）。"""
        raw = self._public_get("/fapi/v1/klines", symbol=symbol, interval="4h", limit=limit + 2)
        now_ms = int(time.time() * 1000)
        bars: list[Bar4h] = []
        for row in raw:
            close_ms = int(row[6])
            if close_ms >= now_ms:
                continue
            bars.append(
                Bar4h(
                    open_time_ms=int(row[0]),
                    close_time_ms=close_ms,
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=float(row[5]),
                )
            )
        return bars[-limit:]

    def fetch_latest_price(self, symbol: str) -> float:
        data = self._public_get("/fapi/v1/ticker/price", symbol=symbol)
        return float(data["price"])

    def fetch_dynamic_top_symbols(
        self,
        *,
        top_n: int,
        min_daily_vol_usd: float,
        min_listing_days: int,
        exclude_symbols: tuple[str, ...],
    ) -> list[tuple[str, float]]:
        """拉取滚动 30d 日均成交额 Top N 高流动性 USDT 永续合约，返回 [(symbol, avg_daily_vol_usd), ...]。"""
        now_ms = int(time.time() * 1000)
        min_onboard_ms = now_ms - min_listing_days * 86_400_000
        excl = set(exclude_symbols)

        info = self._public_get("/fapi/v1/exchangeInfo")
        eligible: set[str] = set()
        for item in info.get("symbols", []):
            sym = item.get("symbol", "")
            if (
                item.get("contractType") == "PERPETUAL"
                and item.get("quoteAsset") == "USDT"
                and item.get("status") == "TRADING"
                and sym.isascii()
                and sym not in excl
                and int(item.get("onboardDate", now_ms)) <= min_onboard_ms
            ):
                eligible.add(sym)

        tickers = self._public_get("/fapi/v1/ticker/24hr")
        vol24: list[tuple[str, float]] = []
        for t in tickers:
            sym = t.get("symbol", "")
            if sym in eligible:
                vol24.append((sym, float(t.get("quoteVolume", 0.0))))
        vol24.sort(key=lambda x: x[1], reverse=True)

        # 取 24h 成交额前 max(36, top_n * 3) 个候选，再按精确过去 30 天已收盘日线成交额均值排序
        candidates = [sym for sym, _ in vol24[: max(36, top_n * 3)]]
        scored: list[tuple[str, float]] = []
        for sym in candidates:
            try:
                raw = self._public_get("/fapi/v1/klines", symbol=sym, interval="1d", limit=31)
            except ExchangeApiError:
                continue
            closed = [row for row in raw if int(row[6]) < now_ms][-30:]
            if len(closed) < min(25, min_listing_days):
                continue
            avg_daily_qv = sum(float(row[7]) for row in closed) / len(closed)
            if avg_daily_qv >= min_daily_vol_usd:
                scored.append((sym, avg_daily_qv))

        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_n]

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

    # --- 账户与交易 ---

    def read_hedge_mode(self) -> bool:
        if self._hedge_mode is None:
            res = self._signed("/fapi/v1/positionSide/dual")
            self._hedge_mode = bool(res.get("dualSidePosition", False))
        return self._hedge_mode

    def ensure_symbol_settings(self, symbol: str, margin_type: str, leverage: int) -> None:
        try:
            self._signed("/fapi/v1/marginType", method="POST", symbol=symbol, marginType=margin_type)
        except ExchangeApiError as exc:
            # -4046: 已是目标模式; -4048/-4067: 存在持仓或挂单时无法切换
            if exc.code not in (-4046, -4048, -4067):
                raise
        self._signed("/fapi/v1/leverage", method="POST", symbol=symbol, leverage=str(leverage))

    def get_available_balance(self, asset: str = "USDT") -> float:
        """读取期货账户指定资产的可用余额（USDT）。"""
        rows = self._signed("/fapi/v2/balance")
        for r in rows:
            if r.get("asset") == asset:
                return float(r.get("availableBalance", 0.0))
        return 0.0

    def get_exchange_position(self, symbol: str) -> dict | None:
        """读取该币种当前非零持仓，返回 {'side': 'LONG'|'SHORT', 'qty': Decimal, 'entry_price': float} 或 None。"""
        rows = self._signed("/fapi/v2/positionRisk", symbol=symbol)
        for r in rows:
            amt = Decimal(str(r.get("positionAmt", "0")))
            if amt != 0:
                return {
                    "side": "LONG" if amt > 0 else "SHORT",
                    "qty": abs(amt),
                    "entry_price": float(r.get("entryPrice", 0.0)),
                    "unrealized_pnl": float(r.get("unRealizedProfit", 0.0)),
                }
        return None

    def place_market_order(
        self,
        *,
        symbol: str,
        side: str,               # "BUY" | "SELL"
        position_side: str,      # "LONG" | "SHORT"
        quantity: Decimal,
        reduce_only: bool,
        client_order_id: str,
    ) -> dict:
        hedge = self.read_hedge_mode()
        params = {
            "symbol": symbol,
            "side": side,
            "type": "MARKET",
            "quantity": _fmt_decimal(quantity),
            "positionSide": position_side if hedge else "BOTH",
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        if not hedge and reduce_only:
            params["reduceOnly"] = "true"
        resp = self._signed("/fapi/v1/order", method="POST", **params)
        avg_px = float(resp.get("avgPrice") or 0.0)
        if avg_px <= 0:
            avg_px = self.fetch_latest_price(symbol)
        return {
            "order_id": str(resp.get("orderId")),
            "avg_price": avg_px,
            "executed_qty": Decimal(str(resp.get("executedQty") or quantity)),
        }

    def place_tp_limit_order(
        self,
        *,
        symbol: str,
        position_side: str,
        quantity: Decimal,
        tp_price: float,
        client_order_id: str,
    ) -> dict:
        filt = self.get_symbol_filter(symbol)
        px_dec = round_price(tp_price, filt.tick_size)
        hedge = self.read_hedge_mode()
        close_side = "SELL" if position_side == "LONG" else "BUY"
        params = {
            "symbol": symbol,
            "side": close_side,
            "type": "LIMIT",
            "timeInForce": "GTC",
            "price": _fmt_decimal(px_dec),
            "quantity": _fmt_decimal(quantity),
            "positionSide": position_side if hedge else "BOTH",
            "newClientOrderId": client_order_id,
        }
        if not hedge:
            params["reduceOnly"] = "true"
        resp = self._signed("/fapi/v1/order", method="POST", **params)
        return {"order_id": str(resp.get("orderId")), "tp_price": float(px_dec)}

    def place_sl_stop_market(
        self,
        *,
        symbol: str,
        position_side: str,
        quantity: Decimal,
        stop_price: float,
        client_order_id: str,
    ) -> dict:
        """通过币安条件单 Algo Order API 挂 MARK_PRICE 硬止损单。"""
        filt = self.get_symbol_filter(symbol)
        px_dec = round_price(stop_price, filt.tick_size)
        hedge = self.read_hedge_mode()
        close_side = "SELL" if position_side == "LONG" else "BUY"
        params = {
            "symbol": symbol,
            "side": close_side,
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "triggerPrice": _fmt_decimal(px_dec),
            "quantity": _fmt_decimal(quantity),
            "positionSide": position_side if hedge else "BOTH",
            "workingType": "MARK_PRICE",
            "priceProtect": "TRUE",
            "clientAlgoId": client_order_id,
        }
        if not hedge:
            params["reduceOnly"] = "true"
        resp = self._signed("/fapi/v1/algoOrder", method="POST", **params)
        return {"order_id": str(resp.get("algoId")), "stop_price": float(px_dec)}

    def cancel_order(self, *, symbol: str, order_id: str | None, algo: bool = False) -> bool:
        if not order_id:
            return False
        try:
            if algo:
                self._signed("/fapi/v1/algoOrder", method="DELETE", algoId=str(order_id))
            else:
                self._signed("/fapi/v1/order", method="DELETE", symbol=symbol, orderId=str(order_id))
            return True
        except ExchangeApiError as exc:
            if exc.code in (-2011, -2013, -4003):
                return False
            raise
