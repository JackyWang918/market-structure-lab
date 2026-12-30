"""币安现货 REST 客户端（含行情、余额、资金账户划转与幂等市价单）。"""

from __future__ import annotations

from decimal import Decimal
import hashlib
import hmac
import logging
from typing import Any
from urllib.parse import urlencode

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import BINANCE_SPOT_URL, REQUEST_TIMEOUT, RuntimeConfig

LOGGER = logging.getLogger(__name__)


def format_decimal_param(value: Any) -> str:
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    text = format(d.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


class BinanceSpotClient:
    """轻量币安现货 REST 客户端：GET 自动重试，下单与划转 POST 严禁重试。"""

    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        *,
        base_url: str = BINANCE_SPOT_URL,
        proxy: str = "",
        timeout: int = REQUEST_TIMEOUT,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.timeout = (min(15, timeout), max(timeout, 30))
        self.proxies = {"http": proxy, "https": proxy} if proxy else None

        self._get_session = requests.Session()
        retries = Retry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=1.0,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retries)
        self._get_session.mount("http://", adapter)
        self._get_session.mount("https://", adapter)

        self._post_session = requests.Session()
        no_retry = HTTPAdapter(max_retries=0)
        self._post_session.mount("http://", no_retry)
        self._post_session.mount("https://", no_retry)

    @classmethod
    def from_config(cls, cfg: RuntimeConfig) -> "BinanceSpotClient":
        return cls(
            api_key=cfg.binance_api_key,
            api_secret=cfg.binance_api_secret,
            base_url=cfg.base_url,
            proxy=cfg.proxy,
            timeout=cfg.request_timeout,
        )

    def _sign(self, params: dict[str, Any]) -> str:
        query_string = urlencode(params)
        return hmac.new(
            self.api_secret.encode("utf-8"),
            query_string.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _request_get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        url = self.base_url + path
        try:
            resp = self._get_session.get(
                url,
                params=params,
                headers=headers,
                proxies=self.proxies,
                timeout=self.timeout,
            )
            if resp.status_code != 200 or not resp.text:
                return None
            return resp.json()
        except Exception as exc:
            LOGGER.warning("GET %s 失败 (%s)", path, type(exc).__name__)
            return None

    def _request_post(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        return_error: bool = False,
    ) -> Any:
        url = self.base_url + path
        try:
            resp = self._post_session.post(
                url,
                params=params,
                headers=headers,
                proxies=self.proxies,
                timeout=self.timeout,
            )
            if resp.status_code != 200 or not resp.text:
                if return_error and resp.text:
                    try:
                        return resp.json()
                    except ValueError:
                        return None
                return None
            return resp.json()
        except Exception as exc:
            LOGGER.warning("POST %s 失败 (%s)", path, type(exc).__name__)
            return None

    def get_server_time(self) -> int:
        res = self._request_get("/api/v3/time")
        if not isinstance(res, dict) or "serverTime" not in res:
            raise RuntimeError("无法获取币安服务器时间")
        return int(res["serverTime"])

    def _send_signed_request(
        self,
        http_method: str,
        url_path: str,
        payload: dict[str, Any] | None = None,
        *,
        return_error: bool = False,
    ) -> Any:
        if not self.api_key or not self.api_secret:
            raise RuntimeError("缺少 SPOT_VHB 币安 API Key / Secret")
        params = dict(payload or {})
        params["timestamp"] = self.get_server_time()
        params["recvWindow"] = 60000
        params["signature"] = self._sign(params)
        headers = {"X-MBX-APIKEY": self.api_key}
        if http_method == "GET":
            return self._request_get(url_path, params=params, headers=headers)
        if http_method == "POST":
            return self._request_post(
                url_path,
                params=params,
                headers=headers,
                return_error=return_error,
            )
        raise ValueError(f"Unsupported HTTP method: {http_method}")

    def get_klines(
        self,
        symbol: str,
        *,
        interval: str = "1d",
        limit: int = 367,
        start_time: int | None = None,
    ) -> list[list[Any]] | None:
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "interval": interval,
            "limit": limit,
        }
        if start_time is not None:
            params["startTime"] = start_time
        data = self._request_get("/api/v3/klines", params=params)
        if not isinstance(data, list):
            return None
        return data

    def get_account_info(self) -> list[dict[str, Any]] | None:
        response = self._send_signed_request("GET", "/api/v3/account")
        if not isinstance(response, dict) or "balances" not in response:
            return None
        return [
            asset
            for asset in response["balances"]
            if Decimal(str(asset.get("free", "0"))) > 0 or Decimal(str(asset.get("locked", "0"))) > 0
        ]

    def get_asset_balance(self, asset: str) -> dict[str, Any] | None:
        response = self._send_signed_request("GET", "/api/v3/account")
        if not isinstance(response, dict) or "balances" not in response:
            return None
        target = asset.upper()
        for bal in response["balances"]:
            if bal.get("asset") == target:
                free_s = str(bal.get("free", "0"))
                locked_s = str(bal.get("locked", "0"))
                return {
                    "asset": target,
                    "free": free_s,
                    "locked": locked_s,
                    "total": str(Decimal(free_s) + Decimal(locked_s)),
                }
        return {"asset": target, "free": "0", "locked": "0", "total": "0"}

    def get_funding_asset_balance(self, asset: str) -> dict[str, Any] | None:
        target = asset.upper()
        response = self._send_signed_request(
            "POST",
            "/sapi/v1/asset/get-funding-asset",
            payload={"asset": target, "needBtcValuation": "false"},
        )
        if not isinstance(response, list):
            return None
        for item in response:
            if item.get("asset") == target:
                free_s = str(item.get("free", "0"))
                locked_s = str(item.get("locked", "0"))
                freeze_s = str(item.get("freeze", "0"))
                withdrawing_s = str(item.get("withdrawing", "0"))
                return {
                    "asset": target,
                    "free": free_s,
                    "locked": locked_s,
                    "freeze": freeze_s,
                    "withdrawing": withdrawing_s,
                    "total": str(
                        Decimal(free_s) + Decimal(locked_s) + Decimal(freeze_s) + Decimal(withdrawing_s)
                    ),
                }
        return {
            "asset": target,
            "free": "0",
            "locked": "0",
            "freeze": "0",
            "withdrawing": "0",
            "total": "0",
        }

    def user_universal_transfer(
        self,
        asset: str,
        amount: Any,
        transfer_type: str = "FUNDING_MAIN",
    ) -> dict[str, Any] | None:
        return self._send_signed_request(
            "POST",
            "/sapi/v1/asset/transfer",
            payload={
                "type": transfer_type,
                "asset": asset.upper(),
                "amount": format_decimal_param(amount),
            },
            return_error=True,
        )

    def get_lot_size_rules(self, symbol: str) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
        response = self._request_get("/api/v3/exchangeInfo", params={"symbol": symbol.upper()})
        if not isinstance(response, dict) or "symbols" not in response:
            return None, None, None
        target = symbol.upper()
        for sym_info in response["symbols"]:
            if sym_info.get("symbol") == target:
                for filt in sym_info.get("filters", []):
                    if filt.get("filterType") == "LOT_SIZE":
                        return (
                            Decimal(str(filt["minQty"])),
                            Decimal(str(filt["maxQty"])),
                            Decimal(str(filt["stepSize"])),
                        )
        return None, None, None

    def create_market_order(
        self,
        side: str,
        *,
        symbol: str,
        quantity: Any = None,
        quote_order_qty: Any = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any] | None:
        if side not in ("BUY", "SELL"):
            raise ValueError("side 必须为 'BUY' 或 'SELL'")
        if (quantity is None) == (quote_order_qty is None):
            raise ValueError("quantity 和 quote_order_qty 必须且只能提供一个")

        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": side,
            "type": "MARKET",
        }
        if client_order_id is not None:
            params["newClientOrderId"] = client_order_id
            params["newOrderRespType"] = "FULL"
        if quantity is not None:
            params["quantity"] = format_decimal_param(quantity)
        else:
            params["quoteOrderQty"] = format_decimal_param(quote_order_qty)

        return self._send_signed_request(
            "POST",
            "/api/v3/order",
            payload=params,
            return_error=True,
        )

    def market_buy(
        self,
        *,
        quote_order_qty: Any,
        symbol: str,
        client_order_id: str | None = None,
    ) -> dict[str, Any] | None:
        return self.create_market_order(
            "BUY",
            symbol=symbol,
            quote_order_qty=quote_order_qty,
            client_order_id=client_order_id,
        )

    def market_sell(
        self,
        *,
        quantity: Any,
        symbol: str,
        client_order_id: str | None = None,
    ) -> dict[str, Any] | None:
        return self.create_market_order(
            "SELL",
            symbol=symbol,
            quantity=quantity,
            client_order_id=client_order_id,
        )

    def get_order(
        self,
        symbol: str,
        *,
        order_id: int | str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any] | None:
        payload: dict[str, Any] = {"symbol": symbol.upper()}
        if order_id is not None:
            payload["orderId"] = order_id
        elif client_order_id is not None:
            payload["origClientOrderId"] = client_order_id
        else:
            raise ValueError("order_id or client_order_id is required")
        return self._send_signed_request("GET", "/api/v3/order", payload=payload)

    def get_order_trades(self, symbol: str, order_id: int | str) -> list[dict[str, Any]] | None:
        res = self._send_signed_request(
            "GET",
            "/api/v3/myTrades",
            payload={"symbol": symbol.upper(), "orderId": order_id, "limit": 1000},
        )
        return res if isinstance(res, list) else None
