"""Binance 永续合约公开行情与实时盘口读取（纯只读，无需 API Key）。"""

from __future__ import annotations

from dataclasses import dataclass
from time import sleep
import requests

from .config import FAPI_BASE


class MarketApiError(RuntimeError):
    """公开行情接口访问异常。"""


@dataclass(frozen=True)
class PremiumTicker:
    symbol: str
    mark_price: float
    index_price: float
    funding_rate: float
    next_funding_time_ms: int
    event_time_ms: int

    @property
    def basis_pct(self) -> float:
        if self.index_price <= 0:
            return 0.0
        return (self.mark_price - self.index_price) / self.index_price


@dataclass(frozen=True)
class BookTop:
    symbol: str
    bid_price: float
    bid_qty: float
    ask_price: float
    ask_qty: float

    @property
    def mid_price(self) -> float:
        return (self.bid_price + self.ask_price) / 2.0

    @property
    def spread_pct(self) -> float:
        if self.bid_price <= 0:
            return 0.0
        return (self.ask_price - self.bid_price) / self.bid_price


class BinancePublicClient:
    def __init__(self, timeout: tuple[float, float] = (4.0, 6.0), retries: int = 3) -> None:
        self._timeout = timeout
        self._retries = retries
        self._session = self._new_session()

    @staticmethod
    def _new_session() -> requests.Session:
        sess = requests.Session()
        # 避免跨空闲周期复用被本地代理/远端静默关闭的半开 TLS 连接
        sess.headers.update({"Connection": "close"})
        return sess

    def _get(self, path: str, params: dict | None = None, *, retries: int | None = None):
        url = f"{FAPI_BASE}{path}"
        attempts = retries if retries is not None else self._retries
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                resp = self._session.get(url, params=params, timeout=self._timeout)
                resp.raise_for_status()
                return resp.json()
            except requests.RequestException as exc:
                last_exc = exc
                try:
                    self._session.close()
                except Exception:
                    pass
                self._session = self._new_session()
                if attempt + 1 < attempts:
                    sleep(0.4 * (attempt + 1))
        raise MarketApiError(f"GET {path} 失败: {last_exc}") from last_exc

    def fetch_all_premium_index(self) -> list[PremiumTicker]:
        """单次请求获取全市场 500+ USDT 永续合约的实时预测资金费率与倒计时。"""
        data = self._get("/fapi/v1/premiumIndex")
        out: list[PremiumTicker] = []
        for item in data:
            sym = item.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            try:
                out.append(
                    PremiumTicker(
                        symbol=sym,
                        mark_price=float(item["markPrice"]),
                        index_price=float(item["indexPrice"]),
                        funding_rate=float(item["lastFundingRate"]),
                        next_funding_time_ms=int(item["nextFundingTime"]),
                        event_time_ms=int(item["time"]),
                    )
                )
            except (KeyError, ValueError, TypeError):
                continue
        return out

    def fetch_all_book_tickers(self) -> dict[str, BookTop]:
        """单次请求获取全市场永续买一/卖一盘口（用于计算真实滑点与模拟成交价）。"""
        data = self._get("/fapi/v1/ticker/bookTicker")
        out: dict[str, BookTop] = {}
        for item in data:
            sym = item.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            try:
                out[sym] = BookTop(
                    symbol=sym,
                    bid_price=float(item["bidPrice"]),
                    bid_qty=float(item["bidQty"]),
                    ask_price=float(item["askPrice"]),
                    ask_qty=float(item["askQty"]),
                )
            except (KeyError, ValueError, TypeError):
                continue
        return out

    def fetch_book_ticker(self, symbol: str) -> BookTop:
        item = self._get("/fapi/v1/ticker/bookTicker", {"symbol": symbol})
        return BookTop(
            symbol=symbol,
            bid_price=float(item["bidPrice"]),
            bid_qty=float(item["bidQty"]),
            ask_price=float(item["askPrice"]),
            ask_qty=float(item["askQty"]),
        )

    def fetch_vol_30m_usdt(self, symbol: str) -> float:
        """获取最近 30 根 1m K 线成交额（USDT），快速失败避免阻塞主心跳。"""
        data = self._get("/fapi/v1/klines", {"symbol": symbol, "interval": "1m", "limit": 30}, retries=2)
        return sum(float(k[7]) for k in data)

    def fetch_settled_funding_rate(self, symbol: str, settlement_time_ms: int) -> float | None:
        """查询刚结算的精确资金费率（允许 ±60s 毫秒漂移）。"""
        data = self._get(
            "/fapi/v1/fundingRate",
            {
                "symbol": symbol,
                "startTime": settlement_time_ms - 60_000,
                "endTime": settlement_time_ms + 60_000,
                "limit": 5,
            },
        )
        if not data:
            return None
        return float(data[-1]["fundingRate"])
