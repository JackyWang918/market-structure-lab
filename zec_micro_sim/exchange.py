"""币安 USDⓈ-M 永续合约实盘客户端（适配 play1_cvd_mm：GTX Post-Only、Algo 硬止损、User Data Stream）。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP
import hashlib
import hmac
import time
from typing import Any
from urllib.parse import urlencode

import requests

from .config import FAPI_BASE

REQUEST_TIMEOUT = 12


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


def fmt_decimal(d: Decimal) -> str:
    s = f"{d.normalize():f}"
    return s if "." not in s else s.rstrip("0").rstrip(".")


def round_price_down(price: float, tick_size: Decimal) -> Decimal:
    """买单价格向下取整到 tick_size，避免抬价跨盘口。"""
    p = Decimal(str(price))
    return (p / tick_size).to_integral_value(rounding=ROUND_DOWN) * tick_size


def round_price_up(price: float, tick_size: Decimal) -> Decimal:
    """卖单价格向上取整到 tick_size，避免压价跨盘口。"""
    p = Decimal(str(price))
    return (p / tick_size).to_integral_value(rounding=ROUND_UP) * tick_size


def round_qty_down(qty: float, step_size: Decimal) -> Decimal:
    q = Decimal(str(qty))
    return (q / step_size).to_integral_value(rounding=ROUND_DOWN) * step_size


class BinanceFuturesLiveClient:
    """轻量币安期货实盘客户端（仅用于 play1_cvd_mm 实盘执行）。"""

    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        base_url: str = FAPI_BASE,
        proxy: str = "",
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        if api_key:
            self.session.headers.update({"X-MBX-APIKEY": api_key})
        if proxy:
            self.session.proxies = {"http": proxy, "https": proxy}
        self._hedge_mode: bool | None = None
        self._filters_cache: dict[str, SymbolFilter] = {}

    def _public_get(self, path: str, **params: Any) -> Any:
        url = f"{self.base_url}{path}"
        for attempt in range(3):
            try:
                resp = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT)
                data = resp.json()
                if resp.status_code >= 400:
                    code = data.get("code") if isinstance(data, dict) else resp.status_code
                    raise ExchangeApiError(f"GET {path} 失败({code}): {data}", code=code)
                return data
            except requests.RequestException as exc:
                if attempt == 2:
                    raise ExchangeApiError(f"GET {path} 网络异常: {exc}") from exc
                time.sleep(1.0 * (attempt + 1))
        raise ExchangeApiError(f"GET {path} 未知异常")

    def _signed(self, path: str, method: str = "GET", **params: Any) -> Any:
        if not self.api_key or not self.api_secret:
            raise ExchangeApiError("未配置 BINANCE_API_KEY / BINANCE_API_SECRET")
        method_upper = method.upper()
        attempts = 3 if method_upper == "GET" else 1
        last_exc: Exception | None = None

        for attempt in range(attempts):
            payload = {k: str(v) for k, v in params.items() if v is not None}
            payload["timestamp"] = str(int(time.time() * 1000))
            payload["recvWindow"] = "5000"
            qs = urlencode(payload)
            sig = hmac.new(
                self.api_secret.encode("utf-8"),
                qs.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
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
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise ExchangeApiError(f"{method_upper} {path} 网络异常: {exc}") from exc
            code_raw = data.get("code", 0) if isinstance(data, dict) else 0
            try:
                code_int = int(code_raw)
            except (TypeError, ValueError):
                code_int = 0
            if resp.status_code >= 400 or code_int < 0:
                code = code_int if code_int != 0 else resp.status_code
                raise ExchangeApiError(f"{method_upper} {path} 错误({code}): {data}", code=code)
            return data
        raise ExchangeApiError(f"{method_upper} {path} 网络异常: {last_exc}")

    # --- 合约规格与账户配置 ---

    def get_symbol_filter(self, symbol: str) -> SymbolFilter:
        if symbol in self._filters_cache:
            return self._filters_cache[symbol]
        info = self._public_get("/fapi/v1/exchangeInfo")
        for item in info.get("symbols", []):
            sym = item.get("symbol", "")
            step = Decimal("0.001")
            tick = Decimal("0.01")
            min_qty = Decimal("0.001")
            min_notional = 5.0
            for f in item.get("filters", []):
                ft = f.get("filterType")
                if ft == "LOT_SIZE":
                    step = Decimal(f["stepSize"])
                    min_qty = Decimal(f.get("minQty", "0.001"))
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

    def read_hedge_mode(self) -> bool:
        if self._hedge_mode is None:
            res = self._signed("/fapi/v1/positionSide/dual")
            self._hedge_mode = bool(res.get("dualSidePosition", False))
        return self._hedge_mode

    def ensure_symbol_settings(self, symbol: str, margin_type: str, leverage: int) -> None:
        try:
            self._signed("/fapi/v1/marginType", method="POST", symbol=symbol, marginType=margin_type)
        except ExchangeApiError as exc:
            # -4046: 已是目标模式; -4048/-4067: 有持仓或条件单时币安拒绝调用 marginType 接口
            if exc.code == -4046:
                pass
            elif exc.code in (-4048, -4067):
                rows = self._signed("/fapi/v2/positionRisk", symbol=symbol)
                target_norm = margin_type.lower()
                current_types = {str(r.get("marginType", "")).lower() for r in rows}
                if target_norm not in current_types:
                    raise
            else:
                raise
        self._signed("/fapi/v1/leverage", method="POST", symbol=symbol, leverage=str(leverage))

    def get_available_balance(self, asset: str = "USDT") -> float:
        rows = self._signed("/fapi/v2/balance")
        for r in rows:
            if r.get("asset") == asset:
                return float(r.get("availableBalance", 0.0))
        return 0.0

    def get_position(self, symbol: str) -> dict[str, Any]:
        """读取合约净持仓（兼容单向与双向模式，并分别返回 long_qty/short_qty 供防对锁检测）。"""
        rows = self._signed("/fapi/v2/positionRisk", symbol=symbol)
        net_qty = 0.0
        long_qty = 0.0
        short_qty = 0.0
        long_entry = 0.0
        short_entry = 0.0
        upnl = 0.0
        iso_margin = 0.0
        liq_price = 0.0
        active_sides = 0
        for r in rows:
            amt = float(r.get("positionAmt", 0.0))
            if abs(amt) > 1e-12:
                active_sides += 1
                net_qty += amt
                if amt > 0:
                    long_qty += amt
                    long_entry = float(r.get("entryPrice", 0.0))
                else:
                    short_qty += abs(amt)
                    short_entry = float(r.get("entryPrice", 0.0))
                upnl += float(r.get("unRealizedProfit", 0.0))
                iso_margin += float(r.get("isolatedWallet", 0.0))
                liq_price = float(r.get("liquidationPrice", 0.0))
        if net_qty > 1e-12:
            avg_entry = long_entry
        elif net_qty < -1e-12:
            avg_entry = short_entry
        else:
            avg_entry = 0.0
        return {
            "qty": net_qty,
            "long_qty": long_qty,
            "short_qty": short_qty,
            "avg_entry": avg_entry,
            "unrealized_pnl": upnl,
            "isolated_margin": iso_margin,
            "liq_price": liq_price,
            "active_sides": active_sides,
        }

    def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        return list(self._signed("/fapi/v1/openOrders", symbol=symbol))

    def get_open_algo_orders(self, symbol: str) -> list[dict[str, Any]]:
        data = self._signed("/fapi/v1/openAlgoOrders", symbol=symbol)
        if isinstance(data, dict):
            return list(data.get("orders", []))
        return list(data)

    def get_user_trades(
        self,
        symbol: str,
        *,
        start_time_ms: int | None = None,
        from_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """拉取合约历史真实成交明细（用于对账兜底，确保永不漏记成交）。"""
        params: dict[str, Any] = {"symbol": symbol, "limit": limit}
        if from_id is not None:
            params["fromId"] = from_id
        elif start_time_ms is not None:
            params["startTime"] = start_time_ms
        return list(self._signed("/fapi/v1/userTrades", **params))

    # --- 下单与撤单 ---

    def place_post_only_limit(
        self,
        *,
        symbol: str,
        side: str,               # "BUY" | "SELL"
        price: Decimal,
        quantity: Decimal,
        reduce_only: bool,
        position_side: str,      # "LONG" | "SHORT" (ignored in one-way)
        client_order_id: str,
    ) -> dict[str, Any]:
        """挂 GTX (Post-Only) 限价单；若触发 -5022 立即吃单拒单，返回 rejected_post_only=True。"""
        hedge = self.read_hedge_mode()
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": "LIMIT",
            "timeInForce": "GTX",
            "price": fmt_decimal(price),
            "quantity": fmt_decimal(quantity),
            "positionSide": position_side if hedge else "BOTH",
            "newClientOrderId": client_order_id,
        }
        if not hedge and reduce_only:
            params["reduceOnly"] = "true"
        try:
            resp = self._signed("/fapi/v1/order", method="POST", **params)
            return {
                "rejected_post_only": False,
                "order_id": str(resp.get("orderId")),
                "client_order_id": str(resp.get("clientOrderId", client_order_id)),
                "price": float(resp.get("price") or price),
                "orig_qty": float(resp.get("origQty") or quantity),
                "status": str(resp.get("status", "NEW")),
            }
        except ExchangeApiError as exc:
            if exc.code == -5022:
                return {
                    "rejected_post_only": True,
                    "order_id": "",
                    "client_order_id": client_order_id,
                    "price": float(price),
                    "orig_qty": float(quantity),
                    "status": "REJECTED_GTX",
                }
            raise

    def cancel_order(self, *, symbol: str, order_id: str) -> bool:
        if not order_id:
            return False
        try:
            self._signed("/fapi/v1/order", method="DELETE", symbol=symbol, orderId=str(order_id))
            return True
        except ExchangeApiError as exc:
            if exc.code in (-2011, -2013):  # Unknown order / already filled or canceled
                return False
            raise

    def place_stop_market_algo(
        self,
        *,
        symbol: str,
        close_side: str,         # "SELL" (close long) | "BUY" (close short)
        position_side: str,      # "LONG" | "SHORT"
        quantity: Decimal,
        trigger_price: Decimal,
        client_algo_id: str,
    ) -> dict[str, Any]:
        """挂交易所端 MARK_PRICE 条件硬止损单（Algo Order API）。"""
        hedge = self.read_hedge_mode()
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": close_side,
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "triggerPrice": fmt_decimal(trigger_price),
            "quantity": fmt_decimal(quantity),
            "positionSide": position_side if hedge else "BOTH",
            "workingType": "MARK_PRICE",
            "priceProtect": "TRUE",
            "clientAlgoId": client_algo_id,
        }
        if not hedge:
            params["reduceOnly"] = "true"
        resp = self._signed("/fapi/v1/algoOrder", method="POST", **params)
        return {
            "algo_id": str(resp.get("algoId")),
            "trigger_price": float(trigger_price),
            "quantity": float(quantity),
        }

    def cancel_algo_order(self, *, algo_id: str) -> bool:
        if not algo_id:
            return False
        try:
            self._signed("/fapi/v1/algoOrder", method="DELETE", algoId=str(algo_id))
            return True
        except ExchangeApiError as exc:
            if exc.code in (-2011, -2013, -4003):
                return False
            raise

    def place_market_close(
        self,
        *,
        symbol: str,
        side: str,               # "SELL" (close long) | "BUY" (close short)
        position_side: str,      # "LONG" | "SHORT"
        quantity: Decimal,
        client_order_id: str,
    ) -> dict[str, Any]:
        """紧急市价平仓兜底。"""
        hedge = self.read_hedge_mode()
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": "MARKET",
            "quantity": fmt_decimal(quantity),
            "positionSide": position_side if hedge else "BOTH",
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        if not hedge:
            params["reduceOnly"] = "true"
        resp = self._signed("/fapi/v1/order", method="POST", **params)
        return {
            "order_id": str(resp.get("orderId")),
            "avg_price": float(resp.get("avgPrice") or 0.0),
            "executed_qty": float(resp.get("executedQty") or quantity),
        }

    # --- User Data Stream ---

    def create_listen_key(self) -> str:
        url = f"{self.base_url}/fapi/v1/listenKey"
        resp = self.session.post(url, timeout=REQUEST_TIMEOUT)
        data = resp.json()
        if resp.status_code >= 400 or "listenKey" not in data:
            raise ExchangeApiError(f"POST /fapi/v1/listenKey 失败: {data}")
        return str(data["listenKey"])

    def keepalive_listen_key(self) -> None:
        url = f"{self.base_url}/fapi/v1/listenKey"
        resp = self.session.put(url, timeout=REQUEST_TIMEOUT)
        if resp.status_code >= 400:
            raise ExchangeApiError(f"PUT /fapi/v1/listenKey 失败: {resp.text}")

    def close_listen_key(self) -> None:
        url = f"{self.base_url}/fapi/v1/listenKey"
        try:
            self.session.delete(url, timeout=REQUEST_TIMEOUT)
        except requests.RequestException:
            pass
