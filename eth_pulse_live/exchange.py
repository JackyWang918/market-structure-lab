"""币安 USDⓈ-M 永续合约接口封装（单向持仓 + 全仓 10x + 1h/1m 行情拉取）。"""

from __future__ import annotations

import hmac
import time
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlencode

import requests

from zec_replay.data import Candle

from .config import BINANCE_URL, LEVERAGE, MARGIN_TYPE, REQUEST_TIMEOUT, SYMBOL

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "eth-pulse-live/1.0"})


class ExchangeApiError(RuntimeError):
    def __init__(self, message: str, http_status: int | None = None, code: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code


def _public_get(path: str, **params) -> dict | list:
    url = f"{BINANCE_URL}{path}"
    last_exc: Exception | None = None
    for _ in range(2):
        try:
            resp = _SESSION.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if resp.status_code >= 400:
                raise ExchangeApiError(
                    f"币安公开接口失败 HTTP {resp.status_code}: {resp.text[:200]}",
                    http_status=resp.status_code,
                )
            return resp.json()
        except ExchangeApiError:
            raise
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
    raise ExchangeApiError(f"币安公开接口连接失败: {last_exc}") from None


def read_server_time() -> tuple[int, datetime]:
    data = _public_get("/fapi/v1/time")
    if not isinstance(data, dict) or not isinstance(data.get("serverTime"), int):
        raise ExchangeApiError("币安服务器时间返回无效。")
    ms = int(data["serverTime"])
    return ms, datetime.fromtimestamp(ms / 1000, tz=UTC)


def fetch_klines(interval: str, start_ms: int, end_ms: int, symbol: str = SYMBOL) -> list[dict]:
    """按区间分页拉取币安永续 K 线（返回完整字典列表，只保留 open_time_ms < end_ms）。"""
    step_ms = {"1d": 86_400_000, "1h": 3_600_000, "1m": 60_000}[interval]
    rows: list[dict] = []
    cur = start_ms
    while cur < end_ms:
        batch = _public_get(
            "/fapi/v1/klines",
            symbol=symbol,
            interval=interval,
            startTime=cur,
            endTime=end_ms - 1,
            limit=1500,
        )
        if not isinstance(batch, list) or not batch:
            break
        for raw in batch:
            ot = int(raw[0])
            ct = int(raw[6])
            if ot < start_ms or ot >= end_ms:
                continue
            vol_eth = float(raw[5])
            vol_usdt = float(raw[7])
            buy_eth = float(raw[9])
            buy_usdt = float(raw[10])
            rows.append(
                {
                    "open_time_ms": ot,
                    "close_time_ms": ct,
                    "open": float(raw[1]),
                    "high": float(raw[2]),
                    "low": float(raw[3]),
                    "close": float(raw[4]),
                    "volume_eth": vol_eth,
                    "volume_usdt": vol_usdt,
                    "taker_buy_eth": buy_eth,
                    "taker_buy_usdt": buy_usdt,
                    "taker_sell_eth": max(0.0, vol_eth - buy_eth),
                    "taker_sell_usdt": max(0.0, vol_usdt - buy_usdt),
                }
            )
        next_cur = int(batch[-1][0]) + step_ms
        if next_cur <= cur:
            break
        cur = next_cur
    rows.sort(key=lambda r: r["open_time_ms"])
    return rows


def fetch_closed_1h_candles(cutoff_utc: datetime, bars: int = 600, symbol: str = SYMBOL) -> tuple[Candle, ...]:
    end_ms = int(cutoff_utc.astimezone(UTC).timestamp() * 1000)
    start_ms = end_ms - bars * 3_600_000
    rows = fetch_klines("1h", start_ms, end_ms, symbol=symbol)
    candles = tuple(
        Candle(
            open_time=datetime.fromtimestamp(r["open_time_ms"] / 1000, tz=UTC),
            close_time=datetime.fromtimestamp((r["close_time_ms"] + 1) / 1000, tz=UTC),
            open=r["open"],
            high=r["high"],
            low=r["low"],
            close=r["close"],
            volume=r["volume_eth"],
        )
        for r in rows
    )
    if not candles or candles[-1].close_time != cutoff_utc.astimezone(UTC):
        raise ExchangeApiError(f"最新 1h K 线尚未收盘至 {cutoff_utc.isoformat()}。")
    return candles


def fetch_hour_1m_candles(hour_start_utc: datetime, symbol: str = SYMBOL) -> list[dict]:
    start_ms = int(hour_start_utc.astimezone(UTC).timestamp() * 1000)
    end_ms = start_ms + 3_600_000
    return fetch_klines("1m", start_ms, end_ms, symbol=symbol)


class BinanceFuturesClient:
    """签名账户与下单客户端（仅在需要查真实账户或 LIVE 下单时调用）。"""

    def __init__(self, api_key: str, api_secret: str) -> None:
        self.api_key = api_key
        self.api_secret = api_secret

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def _signed(self, path: str, *, method: str = "GET", **params) -> dict | list:
        if not self.configured:
            raise ExchangeApiError("未配置 BINANCE_API_KEY / BINANCE_API_SECRET。")
        method_upper = method.upper()
        # 仅对幂等只读 GET 请求启用超时/瞬时 5xx 重试；POST/DELETE 下单撤单不盲目重试
        attempts = 3 if method_upper == "GET" else 1
        url = f"{BINANCE_URL}{path}"
        headers = {"X-MBX-APIKEY": self.api_key}
        last_exc: Exception | None = None

        for attempt in range(attempts):
            server_ms, _ = read_server_time()
            query = urlencode({**params, "timestamp": server_ms, "recvWindow": 5000})
            sig = hmac.digest(self.api_secret.encode(), query.encode(), "sha256").hex()
            payload = f"{query}&signature={sig}"
            try:
                if method_upper == "POST":
                    resp = _SESSION.post(
                        url,
                        data=payload.encode(),
                        headers={**headers, "Content-Type": "application/x-www-form-urlencoded"},
                        timeout=REQUEST_TIMEOUT,
                    )
                elif method_upper == "DELETE":
                    resp = _SESSION.delete(f"{url}?{payload}", headers=headers, timeout=REQUEST_TIMEOUT)
                else:
                    resp = _SESSION.get(f"{url}?{payload}", headers=headers, timeout=REQUEST_TIMEOUT)
                if resp.status_code >= 400:
                    code = None
                    msg = resp.text[:200]
                    try:
                        err = resp.json()
                        code = err.get("code")
                        msg = str(err.get("msg", msg))
                    except ValueError:
                        pass
                    if method_upper == "GET" and resp.status_code >= 500 and attempt < attempts - 1:
                        time.sleep(1.0 * (attempt + 1))
                        continue
                    raise ExchangeApiError(
                        f"币安签名接口失败 HTTP {resp.status_code} (code={code}): {msg}",
                        http_status=resp.status_code,
                        code=code if isinstance(code, int) else None,
                    )
                return resp.json()
            except ExchangeApiError:
                raise
            except (requests.RequestException, ValueError) as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    _SESSION.close()
                    time.sleep(1.0 * (attempt + 1))
                    continue
        raise ExchangeApiError(f"币安签名请求连接失败: {last_exc}") from None

    def read_usdt_balance(self) -> dict:
        rows = self._signed("/fapi/v3/balance")
        for r in rows:
            if r.get("asset") == "USDT":
                return {
                    "wallet": float(r["balance"]),
                    "available": float(r["availableBalance"]),
                }
        return {"wallet": 0.0, "available": 0.0}

    def read_positions(self, symbol: str = SYMBOL) -> list[dict]:
        rows = self._signed("/fapi/v3/positionRisk", symbol=symbol)
        out = []
        for r in rows:
            if r.get("symbol") != symbol:
                continue
            amt = Decimal(str(r["positionAmt"]))
            if amt == 0:
                continue
            ps = r.get("positionSide", "BOTH")
            side = "LONG" if (ps == "LONG" or (ps == "BOTH" and amt > 0)) else "SHORT"
            out.append(
                {
                    "symbol": symbol,
                    "side": side,
                    "quantity": str(abs(amt)),
                    "entry_price": float(r["entryPrice"]),
                    "mark_price": float(r["markPrice"]),
                    "liquidation_price": float(r["liquidationPrice"]),
                    "unrealized_pnl": float(r["unRealizedProfit"]),
                }
            )
        return out

    def read_hedge_mode(self) -> bool:
        res = self._signed("/fapi/v1/positionSide/dual")
        return bool(res["dualSidePosition"])

    def read_symbol_config(self, symbol: str = SYMBOL) -> dict:
        rows = self._signed("/fapi/v1/symbolConfig", symbol=symbol)
        row = next(r for r in rows if r.get("symbol") == symbol)
        return {"margin_type": row["marginType"], "leverage": int(row["leverage"])}

    def ensure_account_settings(self, symbol: str = SYMBOL) -> dict:
        """自动适配单向/双向持仓，并确保全仓 (CROSSED) + 10x 杠杆。"""
        hedge = self.read_hedge_mode()
        cfg = self.read_symbol_config(symbol)
        if cfg["margin_type"] != MARGIN_TYPE:
            try:
                self._signed("/fapi/v1/marginType", method="POST", symbol=symbol, marginType=MARGIN_TYPE)
            except ExchangeApiError as exc:
                # -4046: No need to change margin type
                if exc.code != -4046:
                    raise
        if cfg["leverage"] != LEVERAGE:
            self._signed("/fapi/v1/leverage", method="POST", symbol=symbol, leverage=str(LEVERAGE))
        updated = self.read_symbol_config(symbol)
        updated["hedge_mode"] = hedge
        return updated

    def place_market_order(
        self,
        *,
        side: str,               # "BUY" | "SELL"
        position_side: str,      # "LONG" | "SHORT"（双向持仓使用；单向持仓自动映射为 BOTH）
        quantity: Decimal,
        client_order_id: str,
        reduce_only: bool = False,
        symbol: str = SYMBOL,
    ) -> dict:
        hedge = self.read_hedge_mode()
        params = {
            "symbol": symbol,
            "side": side,
            "type": "MARKET",
            "quantity": f"{quantity.normalize():f}",
            "positionSide": position_side if hedge else "BOTH",
            "newOrderRespType": "RESULT",
            "newClientOrderId": client_order_id,
        }
        # 仅单向持仓允许传 reduceOnly；双向持仓靠 positionSide 区分开平仓
        if reduce_only and not hedge:
            params["reduceOnly"] = "true"
        try:
            resp = self._signed("/fapi/v1/order", method="POST", **params)
        except ExchangeApiError as post_exc:
            # 超时或未知错误时按幂等单号反查；反查不到时保留原始下单报错，避免被 -2013 掩盖
            try:
                resp = self._signed("/fapi/v1/order", symbol=symbol, origClientOrderId=client_order_id)
            except ExchangeApiError:
                raise post_exc from None

        def _extract_fill(payload: dict) -> tuple[float, float]:
            qty = float(payload.get("executedQty") or 0)
            px = float(payload.get("avgPrice") or 0)
            if px <= 0 and qty > 0:
                cum_quote = float(payload.get("cumQuote") or 0)
                if cum_quote > 0:
                    px = cum_quote / qty
            return qty, px

        exec_qty, avg_px = _extract_fill(resp)
        # 币安市价单 POST 即便传了 newOrderRespType=RESULT，撮合回报偶发仍返回 avgPrice=0；主动反查订单拿真实成交均价
        if avg_px <= 0 or exec_qty <= 0:
            order_id = resp.get("orderId")
            for attempt in range(3):
                if attempt > 0:
                    time.sleep(0.3)
                try:
                    queried = self.query_order(
                        order_id=order_id,
                        client_order_id=None if order_id is not None else client_order_id,
                        symbol=symbol,
                    )
                except ExchangeApiError:
                    break
                if queried:
                    resp = queried
                    exec_qty, avg_px = _extract_fill(resp)
                    if avg_px > 0 and exec_qty > 0:
                        break
        return {
            "order_id": resp.get("orderId"),
            "client_order_id": resp.get("clientOrderId"),
            "status": resp.get("status"),
            "executed_quantity": exec_qty,
            "average_price": avg_px,
        }

    def place_disaster_stop_order(
        self,
        *,
        position_side: str,      # "LONG" | "SHORT"
        quantity: Decimal,
        stop_price: float,
        client_order_id: str,
        symbol: str = SYMBOL,
    ) -> dict:
        """挂盘中灾难硬止损单（币安条件单 Algo Order API: STOP_MARKET，按标记价格 MARK_PRICE 触发）。"""
        hedge = self.read_hedge_mode()
        close_side = "SELL" if position_side == "LONG" else "BUY"
        params = {
            "symbol": symbol,
            "side": close_side,
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "triggerPrice": f"{stop_price:.2f}",
            "quantity": f"{quantity.normalize():f}",
            "positionSide": position_side if hedge else "BOTH",
            "workingType": "MARK_PRICE",
            "priceProtect": "TRUE",
            "clientAlgoId": client_order_id,
        }
        if not hedge:
            params["reduceOnly"] = "true"
        try:
            resp = self._signed("/fapi/v1/algoOrder", method="POST", **params)
        except ExchangeApiError as post_exc:
            try:
                resp = self._signed("/fapi/v1/algoOrder", method="GET", clientAlgoId=client_order_id)
            except ExchangeApiError:
                raise post_exc from None
        algo_id = resp.get("algoId")
        return {
            "order_id": str(algo_id) if algo_id is not None else None,
            "client_order_id": resp.get("clientAlgoId") or client_order_id,
            "status": resp.get("algoStatus") or resp.get("status"),
            "stop_price": float(resp.get("triggerPrice") or stop_price),
        }

    def place_partial_tp_limit_order(
        self,
        *,
        position_side: str,      # "LONG" | "SHORT"
        quantity: Decimal,
        tp_price: float,
        client_order_id: str,
        symbol: str = SYMBOL,
    ) -> dict:
        """挂分批限价止盈单（LIMIT GTC，单向持仓附带 reduceOnly=true）。"""
        hedge = self.read_hedge_mode()
        close_side = "SELL" if position_side == "LONG" else "BUY"
        params = {
            "symbol": symbol,
            "side": close_side,
            "type": "LIMIT",
            "timeInForce": "GTC",
            "price": f"{tp_price:.2f}",
            "quantity": f"{quantity.normalize():f}",
            "positionSide": position_side if hedge else "BOTH",
            "newClientOrderId": client_order_id,
        }
        if not hedge:
            params["reduceOnly"] = "true"
        try:
            resp = self._signed("/fapi/v1/order", method="POST", **params)
        except ExchangeApiError as post_exc:
            try:
                resp = self._signed("/fapi/v1/order", symbol=symbol, origClientOrderId=client_order_id)
            except ExchangeApiError:
                raise post_exc from None
        return {
            "order_id": str(resp.get("orderId")) if resp.get("orderId") is not None else None,
            "client_order_id": resp.get("clientOrderId"),
            "status": resp.get("status"),
            "tp_price": float(resp.get("price") or tp_price),
            "quantity": str(quantity.normalize()),
        }

    def cancel_order(
        self,
        *,
        order_id: str | int | None = None,
        client_order_id: str | None = None,
        symbol: str = SYMBOL,
        algo: bool = False,
    ) -> bool:
        """撤销挂单（支持普通委托与条件单 Algo Order）；若已成交或已撤销则静默返回 False。"""
        if algo:
            params: dict = {}
            if order_id is not None:
                params["algoId"] = str(order_id)
            elif client_order_id is not None:
                params["clientAlgoId"] = client_order_id
            else:
                return False
            try:
                self._signed("/fapi/v1/algoOrder", method="DELETE", **params)
                return True
            except ExchangeApiError as exc:
                if exc.code in (-2011, -2013):
                    return False
                raise

        params = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = str(order_id)
        elif client_order_id is not None:
            params["origClientOrderId"] = client_order_id
        else:
            return False
        try:
            self._signed("/fapi/v1/order", method="DELETE", **params)
            return True
        except ExchangeApiError as exc:
            if exc.code == -2011:
                return False
            raise

    def query_order(
        self,
        *,
        order_id: str | int | None = None,
        client_order_id: str | None = None,
        symbol: str = SYMBOL,
        algo: bool = False,
    ) -> dict | None:
        if algo:
            params: dict = {}
            if order_id is not None:
                params["algoId"] = str(order_id)
            elif client_order_id is not None:
                params["clientAlgoId"] = client_order_id
            else:
                return None
            try:
                resp = self._signed("/fapi/v1/algoOrder", method="GET", **params)
            except ExchangeApiError as exc:
                if exc.code == -2013:
                    return None
                raise
            if not isinstance(resp, dict):
                return None
            algo_status = str(resp.get("algoStatus") or "")
            is_filled = algo_status in ("TRIGGERED", "FINISHED")
            actual_px = resp.get("actualPrice")
            try:
                avg_px = float(actual_px) if actual_px and float(actual_px) > 0 else float(resp.get("triggerPrice") or 0)
            except (TypeError, ValueError):
                avg_px = 0.0
            return {
                **resp,
                "orderId": resp.get("actualOrderId") or resp.get("algoId"),
                "clientOrderId": resp.get("clientAlgoId"),
                "status": "FILLED" if is_filled else algo_status,
                "avgPrice": str(avg_px) if avg_px > 0 else "0",
                "executedQty": str(resp.get("quantity") or "0") if is_filled else "0",
            }

        params = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = str(order_id)
        elif client_order_id is not None:
            params["origClientOrderId"] = client_order_id
        else:
            return None
        try:
            resp = self._signed("/fapi/v1/order", method="GET", **params)
            return resp if isinstance(resp, dict) else None
        except ExchangeApiError as exc:
            if exc.code == -2013:
                return None
            raise
