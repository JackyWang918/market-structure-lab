import json
import os
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from dotenv import dotenv_values

from .config import BAR_DURATION, DISPLAY_ZONE, PROJECT_DIR, SYMBOL
from .data import EPOCH, MILLISECOND
from .live_structure import close_check_lines

WEBHOOK_ENV = "WECOM_WEBHOOK_URL"
QUIET_END_HOUR = 8
DELIVERY_POLL_SECONDS = 30
ORDER_BATCH_SIZE = 5
TERMINAL_FILLS = ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH")


class NotificationError(RuntimeError):
    pass


def read_webhook() -> str:
    values = dotenv_values(PROJECT_DIR / ".env", interpolate=False, encoding="utf-8-sig")
    return os.getenv(WEBHOOK_ENV, "").strip() or (values.get(WEBHOOK_ENV) or "").strip()


def validate_webhook(url: str) -> None:
    try:
        parsed = urlsplit(url)
        query = parse_qs(parsed.query, strict_parsing=True)
    except ValueError:
        raise NotificationError("企业微信机器人地址格式无效。") from None
    if (parsed.scheme != "https" or parsed.netloc != "qyapi.weixin.qq.com"
            or parsed.path != "/cgi-bin/webhook/send" or parsed.fragment
            or list(query) != ["key"] or len(query["key"]) != 1):
        raise NotificationError("请检查 .env 中的 WECOM_WEBHOOK_URL。")


def send_message(url: str, content: str) -> None:
    encoded = content.encode("utf-8")
    if len(encoded) > 2048:
        content = encoded[:2045].decode("utf-8", errors="ignore") + "…"
    body = json.dumps({"msgtype": "text", "text": {"content": content}}, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=body, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    try:
        with urlopen(request, timeout=8) as response:
            result = json.load(response)
    except HTTPError as exc:
        with exc:
            raise NotificationError(f"企业微信返回 HTTP {exc.code}。") from None
    except (OSError, ValueError):
        raise NotificationError("企业微信机器人连接失败或返回无法解析的响应。") from None
    code = result.get("errcode") if isinstance(result, dict) else None
    if type(code) is not int or code != 0:
        detail = f"（{code}）" if type(code) is int else ""
        raise NotificationError(f"企业微信未确认发送成功{detail}。")


def settle_fills(rows: list[dict], order_id: int, expected: Decimal) -> tuple[datetime, Decimal, dict[str, str]]:
    fills = {}
    try:
        for row in rows:
            if row["symbol"] == SYMBOL and int(row["orderId"]) == order_id:
                fills[int(row["id"])] = row
        realized, quantity, stamp = Decimal(0), Decimal(0), 0
        fees: dict[str, Decimal] = defaultdict(Decimal)
        for fill in fills.values():
            qty, pnl, fee = (Decimal(fill[field]) for field in ("qty", "realizedPnl", "commission"))
            if not all(value.is_finite() for value in (qty, pnl, fee)) or qty <= 0:
                raise ValueError
            quantity += qty
            realized += pnl
            fees[fill["commissionAsset"]] += fee
            stamp = max(stamp, int(fill["time"]))
        if quantity != expected or stamp <= 0:
            raise NotificationError("币安成交明细尚未齐全，稍后重新核对。")
        filled_at = (EPOCH + stamp * MILLISECOND).astimezone(DISPLAY_ZONE)
    except (InvalidOperation, KeyError, TypeError, ValueError, OverflowError):
        raise NotificationError("币安成交回执的盈亏或手续费格式无效。") from None
    return filled_at, realized, {asset: str(value) for asset, value in fees.items()}


def amount(value: Decimal, *, signed: bool = False) -> str:
    display = format(value, "+f" if signed and value else "f")
    return display.rstrip("0").rstrip(".") if "." in display else display


def trade_messages(
    report: dict, filled_at: str, realized: Decimal, fees: dict[str, str],
    cumulative: Decimal, cumulative_fees: dict[str, Decimal],
) -> tuple[str, str]:
    order = report["order"]
    action = order["action"]
    qty = Decimal(order["executed_quantity"])
    status = "已成交" if order["status"] == "FILLED" else "部分成交"
    if action == "全平":
        (position,) = report["positions"]
        side = "多单" if position["side"] == "LONG" else "空单"
        remaining = Decimal(position["quantity"]) - qty
        after = f"{side} {amount(remaining)} ETH" if remaining > 0 else "空仓"
        position_line = f"仓位变化：{side} {position['quantity']} ETH → {after}（按本单成交计算）"
        label = f"平{side[0]}"
    else:
        position_line = f"本单建立仓位：{'多单' if action == '开多' else '空单'} {order['executed_quantity']} ETH"
        label = action
    header = f"{SYMBOL} {label} · {status}\n成交时间：{filled_at}（北京时间）\n订单号：{order['order_id']}"
    details = [header, position_line, f"成交数量：{order['executed_quantity']} ETH",
               f"成交均价：{order['average_price']} USDT"]
    details.append("本单手续费：" + ("、".join(f"{value} {asset}" for asset, value in sorted(fees.items())) or "0"))
    if action == "全平":
        net = realized - Decimal(fees.get("USDT", "0"))
        details.extend((f"本单已实现盈亏：{amount(realized, signed=True)} USDT",
                        f"本单扣 USDT 手续费后：{amount(net, signed=True)} USDT",
                        f"策略累计已实现净盈亏：{amount(cumulative, signed=True)} USDT（截至本次成交）"))
        other_fees = [f"{amount(value)} {asset}" for asset, value in sorted(cumulative_fees.items()) if value and asset != "USDT"]
        if other_fees:
            details.append("累计另计手续费：" + "、".join(other_fees))
        details.append("累计从通知启用起算，仅含本程序的 ETHUSDT 成交，已扣 USDT 手续费，未计资金费。")
    (assessment,) = report["results"][SYMBOL]["assessments"]
    if action == "全平" and (check := assessment.get("close_check")) and check["status"] == "passed":
        evidence = [header, "AI 判断：全平", *close_check_lines(check)]
        return "\n".join(details), "\n".join(evidence)
    evidence = [header, f"AI 判断：{assessment['action']}", f"依据：{assessment['reason']}",
                f"后续观察条件：{assessment['condition']}"]
    if reference := assessment.get("reference"):
        evidence.append(f"引用 K 线：{reference['time']} · {reference['field']} {reference['price']}")
    return "\n".join(details), "\n".join(evidence)


class TradeNotifications:
    def __init__(self, connection: sqlite3.Connection, url: str) -> None:
        validate_webhook(url)
        self.connection = connection
        self.url = url
        with connection:
            connection.execute("CREATE TABLE IF NOT EXISTS wecom_config (id INTEGER PRIMARY KEY, activated_at TEXT)")
            connection.execute("""CREATE TABLE IF NOT EXISTS wecom_trades (
                hour TEXT PRIMARY KEY, filled_at TEXT NOT NULL, net_usdt TEXT NOT NULL, fees TEXT NOT NULL,
                summary TEXT NOT NULL, evidence TEXT NOT NULL, sent_parts INTEGER NOT NULL DEFAULT 0
            )""")
            connection.execute("INSERT OR IGNORE INTO wecom_config VALUES (1, ?)", (datetime.now(UTC).isoformat(),))

    def enqueue(self, read_fills: Callable[[int, datetime], list[dict]]) -> None:
        (activation,) = self.connection.execute("SELECT activated_at FROM wecom_config WHERE id = 1").fetchone()
        started = datetime.fromisoformat(activation)
        start_hour = (started - (started - EPOCH) % BAR_DURATION).isoformat()
        rows = self.connection.execute("""
            SELECT checks.hour, checks.result FROM checks LEFT JOIN wecom_trades USING (hour)
            WHERE checks.hour >= ? AND wecom_trades.hour IS NULL
              AND json_extract(checks.result, '$.order.status') IN (?, ?, ?, ?)
              AND CAST(json_extract(checks.result, '$.order.executed_quantity') AS REAL) > 0
              AND json_extract(checks.result, '$.order.order_id') IS NOT NULL
            ORDER BY checks.hour LIMIT ?
        """, (start_hour, *TERMINAL_FILLS, ORDER_BATCH_SIZE)).fetchall()
        for hour, raw in rows:
            report = json.loads(raw)
            order = report["order"]
            order_id = int(order["order_id"])
            filled_at, realized, fees = settle_fills(read_fills(order_id, datetime.fromisoformat(hour)), order_id,
                                                      Decimal(order["executed_quantity"]))
            if filled_at < started:
                with self.connection:
                    self.connection.execute("INSERT OR IGNORE INTO wecom_trades VALUES (?, ?, '0', '{}', '', '', 2)",
                                            (hour, filled_at.isoformat()))
                continue
            totals = self.connection.execute("SELECT net_usdt, fees FROM wecom_trades WHERE hour < ?", (hour,))
            net = realized - Decimal(fees.get("USDT", "0"))
            cumulative, cumulative_fees = net, {key: Decimal(value) for key, value in fees.items()}
            for previous_net, previous_fees in totals:
                cumulative += Decimal(previous_net)
                for asset, value in json.loads(previous_fees).items():
                    cumulative_fees[asset] = cumulative_fees.get(asset, Decimal(0)) + Decimal(value)
            summary, evidence = trade_messages(report, filled_at.strftime("%Y-%m-%d %H:%M:%S"),
                                               realized, fees, cumulative, cumulative_fees)
            with self.connection:
                self.connection.execute("INSERT OR IGNORE INTO wecom_trades VALUES (?, ?, ?, ?, ?, ?, 0)",
                                        (hour, filled_at.isoformat(), str(net), json.dumps(fees), summary, evidence))

    def deliver(self, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        if clock().astimezone(DISPLAY_ZONE).hour < QUIET_END_HOUR:
            return
        rows = self.connection.execute("""
            SELECT hour, summary, evidence, sent_parts FROM wecom_trades
            WHERE sent_parts < 2 ORDER BY filled_at, hour LIMIT ?
        """, (ORDER_BATCH_SIZE,)).fetchall()
        for hour, summary, evidence, sent in rows:
            for part, message in enumerate((summary, evidence)[sent:], start=sent + 1):
                if clock().astimezone(DISPLAY_ZONE).hour < QUIET_END_HOUR:
                    return
                send_message(self.url, message)
                with self.connection:
                    self.connection.execute("UPDATE wecom_trades SET sent_parts = ? WHERE hour = ?", (part, hour))
