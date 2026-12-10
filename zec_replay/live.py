import hmac
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dotenv import dotenv_values

from .config import BAR_DURATION, BINANCE_URL, CHART_BARS, PROJECT_DIR, REQUEST_TIMEOUT, SYMBOL
from .data import DataError, EPOCH, MILLISECOND, _download_range, normalize, request_json
from .deepseek import (
    CANDLE_FIELDS, DeepSeekConfig, DeepSeekError, local_ranges, market_payload, parse_reference,
    read_config, request_completion,
)
from .evidence import check_reference_range

LIVE_LEDGER = PROJECT_DIR / "data" / "live_monitor.sqlite3"
CLOSE_DELAY = timedelta(seconds=15)
POSITION_MARGIN_TYPE = "ISOLATED"
POSITION_LEVERAGE = 10
POSITION_QUANTITY = Decimal("0.1")
OPEN_LONG, OPEN_SHORT, CLOSE = "开多", "开空", "全平"
FLAT_ACTIONS = ("空仓观望", OPEN_LONG, OPEN_SHORT, "证据不足")
HOLDING_ACTIONS = ("继续观察", CLOSE, "证据不足")
OPENING_DIRECTIONS = {OPEN_LONG: "LONG", OPEN_SHORT: "SHORT"}
UNRESOLVED_ORDER_STATUSES = {"SUBMITTING", "UNKNOWN", "NEW", "PARTIALLY_FILLED"}
LIVE_PROMPT = """你在分析币安 USDⓈ-M 的 ETHUSDT 实盘。当前持仓由真实快照给出，分析动作可能立即执行。
以已收盘小时 K 线为依据，优先核对最近的摆动高低点、区间边界、有效突破或失守、回踩和收盘失效条件。
成交量可用来评估价格动作的参与度。行情收盘与持仓快照是两个不同时间点，标记价仅提供快照背景。
空仓时，用 FLAT 作为 side。收盘形成清晰的方向性结构才选开多或开空。单纯盘中越界、区间内反弹或证据矛盾时，空仓观望。
有仓时，逐方向评估对应真实持仓。只有当前收盘已经破坏原方向结构，才选全平，退出该方向全部实际持仓。不得加仓、减仓或反手。
市场依据必须已经发生。仅设想下一根收盘可能触及的条件时，当前动作选择观察。condition 用于记录后续什么条件会改变判断，不能代替本轮动作的证据。
价格证据须引用输入中的小时 K 线，使用北京时间和实际开、高、低、收字段。
输出 JSON 对象，positions 是数组，每个持仓方向恰有一条，空仓时恰有一条 FLAT。每项包含 side、action（可选动作之一）、
reason（一到两句，解释结构和仓位的关系）、condition（一句话，给出收盘确认或失效的条件）、
reference（形如 {"time":"YYYY-MM-DD HH:MM","field":"高"} 的对象）。只有证据不足时，reference 可以为 null。"""


class LiveError(RuntimeError):
    pass


class ExchangeError(LiveError):
    def __init__(self, message: str, http_status: int, code: int | None) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code


@dataclass(frozen=True)
class BinanceCredentials:
    key: str = field(repr=False)
    secret: str = field(repr=False)


def read_credentials(path: Path = PROJECT_DIR / ".env") -> BinanceCredentials:
    values = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
    return BinanceCredentials(*(
        os.getenv(name, "").strip() or (values.get(name) or "").strip()
        for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET")
    ))


def signed_request(
    credentials: BinanceCredentials, path: str, server_ms: int, *, method: str = "GET", **params: str,
) -> dict | list:
    if not credentials.key or not credentials.secret:
        raise LiveError("请在本地 .env 填写 BINANCE_API_KEY 和 BINANCE_API_SECRET。")
    query = urlencode({**params, "timestamp": server_ms, "recvWindow": 5000})
    signature = hmac.digest(credentials.secret.encode(), query.encode(), "sha256").hex()
    payload = f"{query}&signature={signature}"
    url = f"{BINANCE_URL}{path}"
    if method == "POST":
        request = Request(url, data=payload.encode(), method=method)
    else:
        request = Request(f"{url}?{payload}", method=method)
    request.add_unredirected_header("X-MBX-APIKEY", credentials.key)
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            rows = json.load(response)
    except HTTPError as exc:
        with exc:
            try:
                code = json.load(exc).get("code")
            except (OSError, ValueError, AttributeError):
                code = None
        code = code if type(code) is int else None
        detail = f"HTTP {exc.code} / 币安 {code}" if code is not None else f"HTTP {exc.code}"
        hint = {
            -1021: "，请求时间超出有效窗口", -1022: "，请核对 HMAC Secret",
            -2014: "，API Key 格式无效", -2015: "，请核对 Key、合约读取权限及 IP 白名单",
        }.get(code, "")
        operation = "委托" if method == "POST" else "账户查询"
        raise ExchangeError(f"币安{operation}失败（{detail}）{hint}。", exc.code, code) from None
    except (OSError, ValueError):
        raise LiveError("币安签名请求连接失败或返回无效响应。") from None
    return rows


def signed_rows(credentials: BinanceCredentials, path: str, server_ms: int, **params: str) -> list[dict]:
    rows = signed_request(credentials, path, server_ms, **params)
    if not isinstance(rows, list):
        raise LiveError("币安账户返回的数据格式无效。")
    return rows


def read_balances(credentials: BinanceCredentials, server_ms: int) -> list[dict]:
    rows = signed_rows(credentials, "/fapi/v3/balance", server_ms)
    balances = []
    try:
        for row in rows:
            asset = row["asset"]
            wallet, available = Decimal(row["balance"]), Decimal(row["availableBalance"])
            if not wallet.is_finite() or not available.is_finite() or not isinstance(asset, str):
                raise ValueError
            if wallet or available or asset == "USDT":
                balances.append({"asset": asset, "wallet": str(wallet), "available": str(available)})
    except (InvalidOperation, KeyError, TypeError, ValueError):
        raise LiveError("币安合约余额返回的数据格式无效。") from None
    return balances


def read_positions(credentials: BinanceCredentials, server_ms: int) -> list[dict]:
    rows = signed_rows(credentials, "/fapi/v3/positionRisk", server_ms, symbol=SYMBOL)
    positions = []
    try:
        for row in rows:
            if row["symbol"] != SYMBOL:
                continue
            amount = Decimal(row["positionAmt"])
            if not amount.is_finite():
                raise ValueError
            if not amount:
                continue
            side = {"LONG": "LONG", "SHORT": "SHORT", "BOTH": "LONG" if amount > 0 else "SHORT"}[row["positionSide"]]
            position = {"symbol": SYMBOL, "side": side, "quantity": str(amount.copy_abs())}
            for field_name in ("entryPrice", "markPrice", "liquidationPrice", "unRealizedProfit"):
                value = Decimal(row[field_name])
                if not value.is_finite():
                    raise ValueError
                position[field_name] = str(value)
            positions.append(position)
    except (InvalidOperation, KeyError, TypeError, ValueError):
        raise LiveError("币安仓位返回的数据格式无效。") from None
    return positions


def read_symbol_configuration(credentials: BinanceCredentials, server_ms: int) -> dict:
    rows = signed_rows(credentials, "/fapi/v1/symbolConfig", server_ms, symbol=SYMBOL)
    try:
        row = next(row for row in rows if row["symbol"] == SYMBOL)
        margin_type, leverage = row["marginType"], row["leverage"]
        if margin_type not in ("ISOLATED", "CROSSED") or type(leverage) is not int or leverage < 1:
            raise ValueError
    except (StopIteration, KeyError, TypeError, ValueError):
        raise LiveError(f"币安未返回有效的 {SYMBOL} 保证金模式和杠杆。") from None
    return {"margin_type": margin_type, "leverage": leverage}


def position_policy_issues(configuration: dict | None, positions: list[dict]) -> list[str]:
    issues = []
    if configuration is not None:
        if configuration["margin_type"] != POSITION_MARGIN_TYPE:
            issues.append("当前保证金模式为全仓，策略要求逐仓")
        if configuration["leverage"] != POSITION_LEVERAGE:
            issues.append(f"当前杠杆为 {configuration['leverage']}×，策略要求 {POSITION_LEVERAGE}×")
    if len(positions) > 1:
        issues.append("当前持有多空两腿，策略要求同时最多一个方向")
    for position in positions:
        if Decimal(position["quantity"]) != POSITION_QUANTITY:
            label = "多" if position["side"] == "LONG" else "空"
            issues.append(f"当前{label}仓 {position['quantity']} ETH，策略要求 {POSITION_QUANTITY} ETH")
    return issues


def analyze_symbol(
    config: DeepSeekConfig, symbol: str, positions: list[dict], cutoff: datetime, checked: datetime,
) -> list[dict]:
    start = cutoff - CHART_BARS * BAR_DURATION
    candles = normalize(_download_range(start, cutoff, symbol=symbol), cutoff)
    if candles[-1].close_time != cutoff:
        raise LiveError(f"{symbol} 最新一小时 K 线尚不可用。")
    market = json.loads(market_payload(candles, check_reference_range(candles)))
    actions = HOLDING_ACTIONS if positions else FLAT_ACTIONS
    market.update({
        "标的": symbol, "局部区间候选": local_ranges(candles), "仓位快照时间": checked.isoformat(),
        "可选动作": actions, "持仓状态": "持仓" if positions else "空仓",
        "仓位规则": {"保证金模式": "逐仓", "杠杆": POSITION_LEVERAGE, "固定开仓数量ETH": str(POSITION_QUANTITY),
                     "同时持仓方向数上限": 1, "退出方式": "全平实际持仓"},
        "当前持仓": [{k: v for k, v in position.items() if k != "unRealizedProfit"} for position in positions],
    })
    result = request_completion(config, json.dumps(market, ensure_ascii=False), LIVE_PROMPT, 1400)
    prices = {row[0]: dict(zip(CANDLE_FIELDS, row[1:5])) for row in market["K线"]}
    try:
        sides = sorted(position["side"] for position in positions) or ["FLAT"]
        items = result["positions"]
        if not isinstance(items, list) or sorted(item["side"] for item in items) != sides:
            raise ValueError
        assessments = []
        for item in items:
            action = item["action"]
            reason, condition = item["reason"].strip(), item["condition"].strip()
            if action not in actions or not reason or not condition:
                raise ValueError
            reference = item["reference"]
            if reference is None and action != "证据不足":
                raise ValueError
            assessments.append({
                "side": item["side"], "action": action, "reason": reason, "condition": condition,
                "reference": asdict(parse_reference(reference, prices)) if reference is not None else None,
            })
        return assessments
    except (AttributeError, KeyError, TypeError, ValueError):
        raise LiveError(f"{symbol} 的 AI 分析未通过仓位或 K 线引用核对。") from None


def hour_open(now: datetime) -> datetime:
    return now - (now - EPOCH) % BAR_DURATION


def read_server_time() -> tuple[int, datetime]:
    server = request_json("/fapi/v1/time")
    try:
        server_ms = int(server["serverTime"])
        return server_ms, EPOCH + server_ms * MILLISECOND
    except (KeyError, TypeError, ValueError, OverflowError):
        raise LiveError("币安服务器时间响应无效。") from None


def check_account(credentials: BinanceCredentials, config: DeepSeekConfig, cutoff: datetime) -> dict:
    server_ms, stamp = read_server_time()
    if hour_open(stamp) != cutoff:
        raise LiveError("本机和币安的小时边界不一致，请检查本机时钟。")
    positions = read_positions(credentials, server_ms)
    checked = datetime.now(UTC)
    results = {}
    account = {"checked": checked.isoformat(), "positions": positions, "results": results}
    try:
        config_ms, _ = read_server_time()
        account["configuration"] = read_symbol_configuration(credentials, config_ms)
    except (DataError, LiveError) as exc:
        account["configuration_error"] = str(exc)
    try:
        results[SYMBOL] = {"assessments": analyze_symbol(config, SYMBOL, positions, cutoff, checked)}
    except (DataError, DeepSeekError, LiveError) as exc:
        results[SYMBOL] = {"error": str(exc)}
    return account


def read_hedge_mode(credentials: BinanceCredentials, server_ms: int) -> bool:
    result = signed_request(credentials, "/fapi/v1/positionSide/dual", server_ms)
    if not isinstance(result, dict) or type(result.get("dualSidePosition")) is not bool:
        raise LiveError("币安未返回有效的持仓模式。")
    return result["dualSidePosition"]


def order_parameters(action: str, positions: list[dict], hedge: bool, cutoff: datetime) -> dict:
    closing_position = action == CLOSE
    if closing_position and len(positions) != 1 or not closing_position and positions:
        raise LiveError("本次动作与实际持仓不符。")
    position = positions[0] if closing_position else None
    direction = position["side"] if position else OPENING_DIRECTIONS[action]
    buy = (direction == "LONG") != closing_position
    params = {
        "symbol": SYMBOL, "type": "MARKET", "side": "BUY" if buy else "SELL",
        "quantity": position["quantity"] if position else str(POSITION_QUANTITY),
        "positionSide": direction if hedge else "BOTH", "newOrderRespType": "RESULT",
        "newClientOrderId": f"lab-eth-hour-{cutoff:%Y%m%d%H}",
    }
    if closing_position and not hedge:
        params["reduceOnly"] = "true"
    return params


def prepare_order(credentials: BinanceCredentials, report: dict, action: str, cutoff: datetime) -> dict:
    expected = report["positions"]
    server_ms, stamp = read_server_time()
    if hour_open(stamp) != cutoff:
        raise LiveError("分析已跨小时，等待新的收盘判断。")
    hedge = read_hedge_mode(credentials, server_ms)
    if action in OPENING_DIRECTIONS:
        config = read_symbol_configuration(credentials, server_ms)
        if issues := position_policy_issues(config, []):
            raise LiveError("；".join(issues))
        for path in ("/fapi/v1/openOrders", "/fapi/v1/openAlgoOrders"):
            server_ms, _ = read_server_time()
            if signed_rows(credentials, path, server_ms, symbol=SYMBOL):
                raise LiveError(f"{SYMBOL} 有未完成委托，待委托结束后再开仓。")
    server_ms, _ = read_server_time()
    actual = read_positions(credentials, server_ms)
    identity_fields = ("side", "quantity", "entryPrice")
    if [[item[k] for k in identity_fields] for item in actual] != [[item[k] for k in identity_fields] for item in expected]:
        raise LiveError("AI 分析后仓位已变化，等待新的仓位分析。")
    return order_parameters(action, actual, hedge, cutoff)


def order_response(response: dict | list, client_id: str) -> dict:
    if not isinstance(response, dict) or response.get("clientOrderId") != client_id or response.get("symbol") != SYMBOL:
        raise LiveError("币安回执与本次委托不匹配。")
    status = response.get("status")
    if not isinstance(status, str) or status not in {
        "NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH",
    }:
        raise LiveError("币安订单状态未确认。")
    return {"status": status, "order_id": response.get("orderId"),
            "executed_quantity": response.get("executedQty"), "average_price": response.get("avgPrice")}


def query_order(credentials: BinanceCredentials, client_id: str) -> dict:
    server_ms, _ = read_server_time()
    response = signed_request(credentials, "/fapi/v1/order", server_ms, symbol=SYMBOL, origClientOrderId=client_id)
    return order_response(response, client_id)


def submit_order(credentials: BinanceCredentials, params: dict, cutoff: datetime, stop: Event) -> dict:
    client_id = params["newClientOrderId"]
    server_ms, stamp = read_server_time()
    if hour_open(stamp) != cutoff:
        return {"status": "SKIPPED", "message": "委托时已跨小时，等待新的收盘判断。"}
    if stop.is_set():
        return {"status": "SKIPPED", "message": "监控已暂停。"}
    try:
        response = signed_request(credentials, "/fapi/v1/order", server_ms, method="POST", **params)
        return order_response(response, client_id)
    except LiveError as exc:
        try:
            return query_order(credentials, client_id)
        except (DataError, LiveError):
            rejected = (isinstance(exc, ExchangeError) and 400 <= exc.http_status < 500
                        and exc.http_status != 408 and exc.code not in {-1006, -1007, -4116})
            return {"status": "REJECTED" if rejected else "UNKNOWN", "message": str(exc)}


class LiveMonitor:
    def __init__(self, ledger: Path) -> None:
        self.ledger = ledger
        self._stop = Event()
        self._lock = Lock()
        self._thread: Thread | None = None
        self._error: str | None = None
        self.execute_orders = False

    def status(self) -> tuple[bool, bool, str | None]:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            return running, running and self._stop.is_set(), self._error

    def start(self, *, execute_orders: bool | None = None) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if execute_orders is not None:
                self.execute_orders = execute_orders
            self._error = None
            self._stop.clear()
            self._thread = Thread(target=self._monitor, name="live-position-monitor", daemon=True)
            self._thread.start()

    def pause(self) -> None:
        self._stop.set()

    def _connect(self) -> sqlite3.Connection:
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.ledger, timeout=5)
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS checks (hour TEXT PRIMARY KEY, result TEXT)")
        return conn

    def recent(self, limit: int = 24) -> list[tuple[str, dict]]:
        if not self.ledger.is_file():
            return []
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT hour, result FROM checks ORDER BY hour DESC LIMIT ?", (limit,)).fetchall()
        return [(hour, json.loads(raw) if raw is not None else {"pending": True}) for hour, raw in rows]

    @staticmethod
    def _save(conn: sqlite3.Connection, slot: str, report: dict) -> None:
        with conn:
            conn.execute("UPDATE checks SET result = ? WHERE hour = ?", (json.dumps(report), slot))

    def _reconcile_orders(self, conn: sqlite3.Connection, credentials: BinanceCredentials) -> None:
        statuses = sorted(UNRESOLVED_ORDER_STATUSES)
        rows = conn.execute(
            """SELECT hour, result FROM checks WHERE json_extract(result, '$.order.status') IN (?, ?, ?, ?)""",
            statuses,
        ).fetchall()
        for slot, raw in rows:
            report = json.loads(raw)
            order = report["order"]
            try:
                order.update(query_order(credentials, order["client_id"]))
            except ExchangeError as exc:
                if exc.code != -2013 or order["status"] not in {"SUBMITTING", "UNKNOWN"}:
                    raise
                order.update(status="NOT_FOUND", message="此委托号未在币安查到，原小时不重发。")
            self._save(conn, slot, report)
            if order["status"] in UNRESOLVED_ORDER_STATUSES:
                raise LiveError("前一笔委托尚未完成，等待币安确认。")

    def _execute(
        self, conn: sqlite3.Connection, slot: str, report: dict, credentials: BinanceCredentials, cutoff: datetime,
    ) -> None:
        assessments = report["results"].get(SYMBOL, {}).get("assessments", ())
        decisions = [item["action"] for item in assessments if item["action"] in {OPEN_LONG, OPEN_SHORT, CLOSE}]
        if not decisions:
            return
        if len(assessments) != 1 or len(report["positions"]) > 1:
            report["order"] = {"status": "SKIPPED", "message": "同时存在多空两腿，超出本策略的单方向仓位范围。"}
            return
        action = decisions[0]
        try:
            self._reconcile_orders(conn, credentials)
            params = prepare_order(credentials, report, action, cutoff)
        except (DataError, LiveError) as exc:
            report["order"] = {"status": "SKIPPED", "message": str(exc)}
            return
        if self._stop.is_set():
            report["order"] = {"status": "SKIPPED", "message": "监控已暂停。"}
            return
        order = {"status": "SUBMITTING", "action": action, "client_id": params["newClientOrderId"],
                 "requested_quantity": params["quantity"]}
        report["order"] = order
        self._save(conn, slot, report)
        try:
            order.update(submit_order(credentials, params, cutoff, self._stop))
        except (DataError, LiveError) as exc:
            order.update(status="UNKNOWN", message=str(exc))

    def _tick(self, cutoff: datetime, credentials: BinanceCredentials, config: DeepSeekConfig) -> None:
        slot = cutoff.isoformat()
        with closing(self._connect()) as conn:
            with conn:
                claimed = conn.execute(
                    """INSERT INTO checks (hour) VALUES (?) ON CONFLICT(hour) DO UPDATE SET result = NULL
                       WHERE json_type(checks.result, '$.error') IS NOT NULL""", (slot,),
                ).rowcount
            if not claimed:
                return
            try:
                result = check_account(credentials, config, cutoff)
            except (DataError, DeepSeekError, LiveError) as exc:
                result = {"error": str(exc)}
            if self.execute_orders and "error" not in result:
                self._execute(conn, slot, result, credentials, cutoff)
            self._save(conn, slot, result)

    def _monitor(self) -> None:
        try:
            credentials, config = read_credentials(), read_config()
            if not credentials.key or not credentials.secret:
                raise LiveError("请在本地 .env 填写 BINANCE_API_KEY 和 BINANCE_API_SECRET。")
            if not config.api_key:
                raise LiveError("请在本地 .env 填写 DEEPSEEK_API_KEY。")
            while not self._stop.is_set():
                now = datetime.now(UTC)
                cutoff = hour_open(now)
                due = cutoff + CLOSE_DELAY
                if now >= due:
                    self._tick(cutoff, credentials, config)
                    due += BAR_DURATION
                self._stop.wait(max(0, (due - datetime.now(UTC)).total_seconds()))
        except (LiveError, OSError, sqlite3.Error) as exc:
            with self._lock:
                self._error = str(exc)


live_monitor = LiveMonitor(LIVE_LEDGER)
