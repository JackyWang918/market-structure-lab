"""币安 USDⓈ-M 多币种实盘执行客户端（逐仓 5x + 全市场精度自适应 + 服务端 Algo 止损单）。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import hashlib
import hmac
import time
from urllib.parse import urlencode

import requests

from .config import FAPI_BASE


class LiveExchangeError(RuntimeError):
    def __init__(self, message: str, http_status: int | None = None, code: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code


@dataclass(frozen=True)
class SymbolFilter:
    symbol: str
    step_size: Decimal
    tick_size: Decimal
    min_qty: Decimal
    min_notional: Decimal


def _quantize_floor(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    return (value // step) * step


def _quantize_nearest(value: Decimal, tick: Decimal) -> Decimal:
    if tick <= 0:
        return value
    return (value / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick


def _fmt_dec(val: Decimal) -> str:
    s = f"{val.normalize():f}"
    return s if s != "-0" else "0"


class FundingLiveExchange:
    """支持全市场任意 USDT 永续合约的小额实盘执行器。"""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        *,
        leverage: int = 5,
        margin_type: str = "ISOLATED",
        timeout: tuple[float, float] = (4.0, 8.0),
    ) -> None:
        if not api_key or not api_secret:
            raise LiveExchangeError("LIVE 模式缺少 BINANCE_API_KEY 或 BINANCE_API_SECRET。")
        self._api_key = api_key
        self._api_secret = api_secret.encode()
        self._leverage = leverage
        self._margin_type = margin_type
        self._timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "funding-snipe-live/1.0"})
        self._time_offset_ms = 0
        self._filters: dict[str, SymbolFilter] = {}
        self._filters_loaded_at = 0.0
        self._hedge_mode: bool | None = None

    def _sync_time(self) -> None:
        resp = self._session.get(f"{FAPI_BASE}/fapi/v1/time", timeout=self._timeout)
        resp.raise_for_status()
        server_ms = int(resp.json()["serverTime"])
        self._time_offset_ms = server_ms - int(time.time() * 1000)

    def _signed(self, path: str, *, method: str = "GET", **params):
        for attempt in range(2):
            ts = int(time.time() * 1000) + self._time_offset_ms
            clean = {k: v for k, v in params.items() if v is not None}
            clean["timestamp"] = str(ts)
            clean["recvWindow"] = "10000"
            query = urlencode(clean)
            sig = hmac.new(self._api_secret, query.encode(), hashlib.sha256).hexdigest()
            payload = f"{query}&signature={sig}"
            url = f"{FAPI_BASE}{path}"
            headers = {"X-MBX-APIKEY": self._api_key}
            try:
                if method == "POST":
                    resp = self._session.post(
                        url,
                        data=payload.encode(),
                        headers={**headers, "Content-Type": "application/x-www-form-urlencoded"},
                        timeout=self._timeout,
                    )
                elif method == "DELETE":
                    resp = self._session.delete(f"{url}?{payload}", headers=headers, timeout=self._timeout)
                else:
                    resp = self._session.get(f"{url}?{payload}", headers=headers, timeout=self._timeout)

                if resp.status_code >= 400:
                    code = None
                    msg = resp.text[:200]
                    try:
                        err = resp.json()
                        code = err.get("code")
                        msg = str(err.get("msg", msg))
                    except ValueError:
                        pass
                    if code == -1021 and attempt == 0:
                        self._sync_time()
                        continue
                    raise LiveExchangeError(
                        f"币安签名接口失败 HTTP {resp.status_code} (code={code}): {msg}",
                        http_status=resp.status_code,
                        code=code if isinstance(code, int) else None,
                    )
                return resp.json()
            except LiveExchangeError:
                raise
            except (requests.RequestException, ValueError) as exc:
                if attempt == 0:
                    time.sleep(0.4)
                    continue
                raise LiveExchangeError(f"币安签名请求连接失败: {exc}") from None
        raise LiveExchangeError("币安签名请求重试失败")

    def _ensure_filters(self, force: bool = False) -> None:
        if not force and self._filters and (time.time() - self._filters_loaded_at) < 3600:
            return
        resp = self._session.get(f"{FAPI_BASE}/fapi/v1/exchangeInfo", timeout=self._timeout)
        resp.raise_for_status()
        parsed: dict[str, SymbolFilter] = {}
        for s in resp.json().get("symbols", []):
            sym = s.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            step = Decimal("0.001")
            tick = Decimal("0.0001")
            min_qty = Decimal("0")
            min_notional = Decimal("5")
            for f in s.get("filters", []):
                ft = f.get("filterType")
                if ft == "LOT_SIZE":
                    step = Decimal(str(f["stepSize"]))
                    min_qty = Decimal(str(f["minQty"]))
                elif ft == "PRICE_FILTER":
                    tick = Decimal(str(f["tickSize"]))
                elif ft == "MIN_NOTIONAL":
                    min_notional = Decimal(str(f.get("notional", "5")))
            parsed[sym] = SymbolFilter(sym, step, tick, min_qty, min_notional)
        self._filters = parsed
        self._filters_loaded_at = time.time()

    def get_symbol_filter(self, symbol: str) -> SymbolFilter:
        self._ensure_filters()
        sf = self._filters.get(symbol)
        if sf is None:
            self._ensure_filters(force=True)
            sf = self._filters.get(symbol)
        if sf is None:
            raise LiveExchangeError(f"exchangeInfo 未找到交易对 {symbol}")
        return sf

    def read_hedge_mode(self) -> bool:
        if self._hedge_mode is None:
            res = self._signed("/fapi/v1/positionSide/dual")
            self._hedge_mode = bool(res["dualSidePosition"])
        return self._hedge_mode

    def read_usdt_balance(self) -> dict[str, float]:
        rows = self._signed("/fapi/v3/balance")
        for r in rows:
            if r.get("asset") == "USDT":
                return {
                    "wallet": float(r["balance"]),
                    "available": float(r["availableBalance"]),
                }
        return {"wallet": 0.0, "available": 0.0}

    def read_short_position(self, symbol: str) -> dict | None:
        rows = self._signed("/fapi/v3/positionRisk", symbol=symbol)
        for r in rows:
            if r.get("symbol") != symbol:
                continue
            amt = Decimal(str(r["positionAmt"]))
            if amt >= 0:
                continue
            return {
                "symbol": symbol,
                "qty": abs(amt),
                "entry_price": float(r["entryPrice"]),
                "mark_price": float(r["markPrice"]),
                "unrealized_pnl": float(r["unRealizedProfit"]),
            }
        return None

    def has_any_position(self, symbol: str) -> bool:
        """检查主账户该币种是否已有任意方向（多/空/单向）非零持仓，用于防与其他实盘策略撞仓。"""
        rows = self._signed("/fapi/v3/positionRisk", symbol=symbol)
        for r in rows:
            if r.get("symbol") != symbol:
                continue
            if abs(Decimal(str(r.get("positionAmt") or "0"))) > 0:
                return True
        return False

    def prepare_symbol(self, symbol: str) -> None:
        """确保该币种为逐仓（ISOLATED）+ 指定杠杆（默认 5x）。"""
        try:
            self._signed("/fapi/v1/marginType", method="POST", symbol=symbol, marginType=self._margin_type)
        except LiveExchangeError as exc:
            # -4046: No need to change margin type
            if exc.code != -4046:
                raise
        self._signed("/fapi/v1/leverage", method="POST", symbol=symbol, leverage=str(self._leverage))

    def _query_order_fill(self, symbol: str, order_id: int | None, client_order_id: str) -> tuple[float, float]:
        for i in range(4):
            if i > 0:
                time.sleep(0.25)
            try:
                params = {"symbol": symbol}
                if order_id is not None:
                    params["orderId"] = str(order_id)
                else:
                    params["origClientOrderId"] = client_order_id
                q = self._signed("/fapi/v1/order", **params)
                eq = float(q.get("executedQty") or 0)
                ap = float(q.get("avgPrice") or 0)
                if eq > 0 and ap > 0:
                    return eq, ap
            except LiveExchangeError:
                break
        return 0.0, 0.0

    def open_short_with_stop(
        self,
        *,
        symbol: str,
        notional_usdt: float,
        ref_price: float,
        stop_loss_pct: float,
        client_tag: str,
    ) -> dict:
        """逐仓 5x 市价开空，并立刻挂币安服务端 STOP_MARKET（MARK_PRICE）硬止损单。"""
        sf = self.get_symbol_filter(symbol)
        self.prepare_symbol(symbol)
        hedge = self.read_hedge_mode()

        raw_qty = Decimal(str(notional_usdt)) / Decimal(str(ref_price))
        qty = _quantize_floor(raw_qty, sf.step_size)
        if qty < sf.min_qty or (qty * Decimal(str(ref_price))) < sf.min_notional:
            raise LiveExchangeError(f"{symbol} 计算数量 {qty} 低于交易所最小下单门槛")

        open_cid = f"fs_o_{client_tag}"[:36]
        params = {
            "symbol": symbol,
            "side": "SELL",
            "type": "MARKET",
            "quantity": _fmt_dec(qty),
            "positionSide": "SHORT" if hedge else "BOTH",
            "newOrderRespType": "RESULT",
            "newClientOrderId": open_cid,
        }
        resp = self._signed("/fapi/v1/order", method="POST", **params)
        order_id = resp.get("orderId")
        fill_qty = float(resp.get("executedQty") or 0)
        fill_px = float(resp.get("avgPrice") or 0)
        if fill_qty <= 0 or fill_px <= 0:
            q_qty, q_px = self._query_order_fill(symbol, order_id, open_cid)
            fill_qty = q_qty or float(qty)
            fill_px = q_px or ref_price

        # 立刻挂交易所服务端 +5% 硬止损（Algo Order API: STOP_MARKET / MARK_PRICE）
        raw_sl = Decimal(str(fill_px)) * (Decimal("1") + Decimal(str(stop_loss_pct)))
        sl_dec = _quantize_nearest(raw_sl, sf.tick_size)
        sl_cid = f"fs_sl_{client_tag}"[:36]
        sl_params = {
            "symbol": symbol,
            "side": "BUY",
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "triggerPrice": _fmt_dec(sl_dec),
            "quantity": _fmt_dec(_quantize_floor(Decimal(str(fill_qty)), sf.step_size)),
            "positionSide": "SHORT" if hedge else "BOTH",
            "workingType": "MARK_PRICE",
            "priceProtect": "TRUE",
            "clientAlgoId": sl_cid,
        }
        if not hedge:
            sl_params["reduceOnly"] = "true"

        sl_algo_id: str | None = None
        sl_error: str = ""
        try:
            sl_resp = self._signed("/fapi/v1/algoOrder", method="POST", **sl_params)
            if sl_resp.get("algoId") is not None:
                sl_algo_id = str(sl_resp["algoId"])
        except LiveExchangeError as exc:
            sl_error = str(exc)

        return {
            "order_id": str(order_id) if order_id is not None else "",
            "fill_price": fill_px,
            "fill_qty": fill_qty,
            "notional_usdt": fill_px * fill_qty,
            "sl_price": float(sl_dec),
            "sl_algo_id": sl_algo_id,
            "sl_error": sl_error,
        }

    def cancel_algo_order(self, algo_id: str | None) -> bool:
        if not algo_id:
            return False
        try:
            self._signed("/fapi/v1/algoOrder", method="DELETE", algoId=str(algo_id))
            return True
        except LiveExchangeError as exc:
            if exc.code in (-2011, -2013):
                return False
            raise

    def close_short_market(
        self,
        *,
        symbol: str,
        qty: float,
        sl_algo_id: str | None,
        client_tag: str,
        fallback_price: float,
    ) -> dict:
        """先撤止损单，再核对持仓并市价平空；若已被服务端止损平掉则自动识别。"""
        try:
            self.cancel_algo_order(sl_algo_id)
        except LiveExchangeError:
            pass

        pos = self.read_short_position(symbol)
        if pos is None:
            return {
                "already_closed_by_sl": True,
                "fill_price": fallback_price,
                "fill_qty": qty,
                "order_id": "",
            }

        sf = self.get_symbol_filter(symbol)
        hedge = self.read_hedge_mode()
        close_qty = _quantize_floor(pos["qty"], sf.step_size)
        if close_qty <= 0:
            return {
                "already_closed_by_sl": True,
                "fill_price": fallback_price,
                "fill_qty": qty,
                "order_id": "",
            }

        close_cid = f"fs_c_{client_tag}"[:36]
        params = {
            "symbol": symbol,
            "side": "BUY",
            "type": "MARKET",
            "quantity": _fmt_dec(close_qty),
            "positionSide": "SHORT" if hedge else "BOTH",
            "newOrderRespType": "RESULT",
            "newClientOrderId": close_cid,
        }
        if not hedge:
            params["reduceOnly"] = "true"

        resp = self._signed("/fapi/v1/order", method="POST", **params)
        order_id = resp.get("orderId")
        fill_qty = float(resp.get("executedQty") or 0)
        fill_px = float(resp.get("avgPrice") or 0)
        if fill_qty <= 0 or fill_px <= 0:
            q_qty, q_px = self._query_order_fill(symbol, order_id, close_cid)
            fill_qty = q_qty or float(close_qty)
            fill_px = q_px or fallback_price

        return {
            "already_closed_by_sl": False,
            "fill_price": fill_px,
            "fill_qty": fill_qty,
            "order_id": str(order_id) if order_id is not None else "",
        }
