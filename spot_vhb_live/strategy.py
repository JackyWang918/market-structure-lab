"""纯策略计算与单币种记账逻辑（水位分档再投入 + 不对称卖出比例）。"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from statistics import median
from typing import Any

from .config import (
    CoinConfig,
    DEFAULT_NO_SELL_REVERSAL_RATIO,
    DEFAULT_SELL_RATIO_STEPS,
    DEFAULT_SELL_REVERSAL_BOOST,
    DISPLAY_ZONE,
    parse_schedule_time,
)

PRICE_STEPS: tuple[Decimal, ...] = tuple(Decimal(v) for v in ("0.95", "0.85", "0.75", "0.65", "0.55"))
BUDGET_STEPS: tuple[Decimal, ...] = tuple(Decimal(v) for v in ("0.10", "0.15", "0.20", "0.25", "0.30"))


def dec(value: Any) -> Decimal:
    result = value if isinstance(value, Decimal) else Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Non-finite accounting value")
    return result


def cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _cfg_dict(cfg: CoinConfig | dict[str, Any]) -> dict[str, Any]:
    return cfg.to_strategy_dict() if isinstance(cfg, CoinConfig) else cfg


def initialize(quantity: Any, price: Any, target: Any, timestamp: int) -> dict[str, Any]:
    quantity_d, price_d, target_d = dec(quantity), dec(price), dec(target)
    if quantity_d < 0 or price_d <= 0 or target_d <= 0:
        raise ValueError("Invalid opening position")
    value = quantity_d * price_d
    return {
        "version": 1,
        "openedAtMs": timestamp,
        "openingPrice": str(price_d),
        "openingQuantity": str(quantity_d),
        "initialTarget": str(target_d),
        "target": str(target_d),
        "quantity": str(quantity_d),
        "costBasis": str(value),
        "cash": "0",
        "totalContributed": str(value),
        "withdrawals": "0",
        "realizedProfit": "0",
        "profitAllocated": "0",
        "fees": "0",
        "cycle": None,
        "cycleCount": 0,
        "lastSignal": None,
    }


def mark_quantity(state: dict[str, Any], quantity: Any) -> dict[str, Any]:
    """按钱包实时持仓记账；外部转入/转出计入收益而非本金。

    转入不增加本金成本；转出按比例核减持仓成本并计入已实现损益，
    保持 realized + unrealized == total profit，不改变交易信号、策略现金账面与永久目标。
    """
    quantity_d = dec(quantity)
    if quantity_d < 0:
        raise ValueError("Negative wallet quantity")
    updated = deepcopy(state)
    previous = dec(updated["quantity"])
    if quantity_d < previous:
        removed_cost = dec(updated["costBasis"]) * (previous - quantity_d) / previous
        updated["costBasis"] = str(dec(updated["costBasis"]) - removed_cost)
        updated["realizedProfit"] = str(dec(updated["realizedProfit"]) - removed_cost)
    updated["quantity"] = str(quantity_d)
    return updated


def waterline(klines: list[list[Any]], days: int, now_ms: int) -> tuple[Decimal, list[list[Any]]]:
    if not 2 <= days <= 998:
        raise ValueError("waterlineDays must be between 2 and 998")
    closed = [k for k in klines if isinstance(k, list) and len(k) > 6 and int(k[6]) <= now_ms]
    if len(closed) < days:
        raise ValueError(f"Need {days} completed daily candles for waterline")
    history = closed[-days:]
    if any(int(b[0]) - int(a[0]) != 86_400_000 for a, b in zip(history, history[1:])):
        raise ValueError("Daily history has gaps or duplicates")
    return median([dec(k[4]) for k in history]), history


def compute_sell_ratio(
    cfg: CoinConfig | dict[str, Any],
    base_deviation_pct: Decimal,
    sell_reversal: bool,
) -> Decimal:
    """不对称卖出比例：涨越多卖出比例越低；无卖出反转时减半。"""
    raw = _cfg_dict(cfg)
    rise_pct = max(Decimal("0"), dec(base_deviation_pct))
    raw_steps = raw.get("sellRatioSteps")
    steps: list[tuple[Decimal, Decimal]] = []
    if isinstance(raw_steps, (list, tuple)) and raw_steps:
        for step in raw_steps:
            if isinstance(step, dict):
                threshold = step.get("rise")
                if threshold is None:
                    threshold = step.get("risePct")
                ratio_val = step.get("sellRatio")
                if threshold is not None and ratio_val is not None:
                    steps.append((dec(threshold), dec(ratio_val)))
            elif isinstance(step, (list, tuple)) and len(step) == 2:
                steps.append((dec(step[0]), dec(step[1])))
    if not steps:
        steps = list(DEFAULT_SELL_RATIO_STEPS)
    steps.sort(key=lambda item: item[0])

    ratio = Decimal("1")
    for threshold, step_ratio in steps:
        if rise_pct >= threshold:
            ratio = step_ratio

    if not sell_reversal:
        ratio *= dec(raw.get("noSellReversalRatio", DEFAULT_NO_SELL_REVERSAL_RATIO))
    else:
        ratio *= dec(raw.get("sellReversalBoost", DEFAULT_SELL_REVERSAL_BOOST))

    return max(Decimal("0"), min(ratio, Decimal("1")))


def cap_sell_quantity(
    cfg: CoinConfig | dict[str, Any],
    have_coins: Decimal,
    requested_amount: Decimal,
    coin_price: Decimal,
) -> tuple[Decimal, Decimal]:
    """按最低持币量限制卖单，返回 (实际可卖数量, 对应市值)。"""
    if coin_price <= 0:
        raise ValueError("coin_price 必须大于 0")
    raw = _cfg_dict(cfg)
    min_hold = dec(raw.get("minHoldQuantity", 0))
    if min_hold < 0:
        raise ValueError("minHoldQuantity 不能小于 0")
    max_sell_qty = max(Decimal("0"), dec(have_coins) - min_hold)
    requested_qty = max(Decimal("0"), dec(requested_amount)) / dec(coin_price)
    sell_qty = min(requested_qty, max_sell_qty)
    return sell_qty, money(sell_qty * dec(coin_price))


def plan(
    state: dict[str, Any],
    cfg: CoinConfig | dict[str, Any],
    price: Any,
    line: Any,
    previous: list[Any],
    current: list[Any],
    wallet_cash: Any,
    sell_ratio: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """返回更新后的周期状态与交易提案；此函数永不提前提交永久目标。"""
    raw = _cfg_dict(cfg)
    updated = deepcopy(state)
    price_d, line_d = dec(price), dec(line)
    if price_d <= 0 or line_d <= 0:
        raise ValueError("Prices must be positive")
    signal = int(current[0])
    if updated["lastSignal"] is not None and signal <= updated["lastSignal"]:
        return updated, None
    rate = dec(raw.get("reinvestmentRate", "0"))
    if not 0 <= rate <= 1:
        raise ValueError("reinvestmentRate must be between 0 and 1")
    minimum = dec(raw.get("minTradeUsdt", 5))
    buy_trigger_gap = dec(raw.get("buyTriggerGapUsdt", minimum))
    reserve = dec(raw.get("minUsdtReserve", 0))
    if minimum < 0 or buy_trigger_gap < 0 or reserve < 0:
        raise ValueError("Trade threshold/reserve cannot be negative")

    if rate == 0:
        cfg_target = raw.get("maintainVal")
        if cfg_target is not None and dec(cfg_target) > 0:
            updated["target"] = str(dec(cfg_target))
        updated["cycle"] = None

    target, quantity = dec(updated["target"]), dec(updated["quantity"])
    allowance = max(
        Decimal(0),
        rate * max(Decimal(0), dec(updated["realizedProfit"])) - dec(updated["profitAllocated"]),
    )
    cycle = updated["cycle"]
    if cycle is not None and price_d >= dec(cycle["waterline"]):
        cycle = None
    if cycle is None and price_d <= line_d * PRICE_STEPS[0]:
        budget = cents(
            min(
                allowance,
                max(Decimal(0), dec(updated["cash"])),
                max(Decimal(0), dec(wallet_cash) - reserve),
            )
        )
        if budget * min(BUDGET_STEPS) > minimum:
            updated["cycleCount"] += 1
            cycle = {
                "id": updated["cycleCount"],
                "waterline": str(line_d),
                "budget": str(budget),
                "spent": "0",
                "nextStage": 0,
            }
    updated["cycle"] = cycle

    buy_reversal = dec(previous[4]) < dec(previous[1]) and dec(current[4]) > dec(current[1])
    sell_reversal = dec(previous[4]) > dec(previous[1]) and dec(current[4]) < dec(current[1])

    increment = Decimal(0)
    if cycle and cycle["nextStage"] < len(PRICE_STEPS) and buy_reversal and price_d < line_d:
        stage = cycle["nextStage"]
        chunk = cents(dec(cycle["budget"]) * BUDGET_STEPS[stage])
        if stage == len(PRICE_STEPS) - 1:
            chunk = dec(cycle["budget"]) - dec(cycle["spent"])
        if (
            price_d <= dec(cycle["waterline"]) * PRICE_STEPS[stage]
            and minimum < chunk <= allowance
            and target + chunk - quantity * price_d > minimum
        ):
            increment = chunk

    desired_target = target + increment
    deviation = quantity * price_d - desired_target
    side: str | None = None
    amount = Decimal(0)
    allow_sell = bool(raw.get("allowSell", False))
    buy_threshold = max(minimum, buy_trigger_gap)
    if -deviation >= buy_threshold and -deviation > minimum and buy_reversal:
        side, amount = "BUY", cents(-deviation)
    elif allow_sell and quantity * price_d - target > minimum:
        if not raw.get("requireSellReversal", True) or sell_reversal:
            side, amount = "SELL", cents((quantity * price_d - target) * dec(sell_ratio))
            increment = Decimal(0)

    if side is None or amount <= minimum:
        return updated, None

    return updated, {
        "side": side,
        "amount": str(amount),
        "price": str(price_d),
        "signal": signal,
        "waterline": str(line_d),
        "increment": str(increment),
        "oldTarget": str(target),
        "newTarget": str(target + increment),
        "cycleId": cycle["id"] if increment else None,
        "stage": cycle["nextStage"] if increment else None,
    }


def apply_fill(
    state: dict[str, Any],
    proposal: dict[str, Any],
    order: dict[str, Any],
    base_fee: Any = 0,
    quote_fee: Any = 0,
    other_fee_usdt: Any = 0,
) -> dict[str, Any]:
    """按终态订单的实际成交部分记账；不接受未完成订单。"""
    if order.get("status") not in ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"):
        raise ValueError("Cannot book a nonterminal order")
    updated = deepcopy(state)
    qty = dec(order.get("executedQty", 0))
    quote = dec(order.get("cummulativeQuoteQty", 0))
    bf, qf, of = dec(base_fee), dec(quote_fee), dec(other_fee_usdt)
    if min(qty, quote, bf, qf, of) < 0 or qty == 0:
        raise ValueError("Executed quantity must be positive")
    if quote <= 0:
        raise ValueError("Positive execution requires quote amount")

    position = dec(updated["quantity"])
    cost = dec(updated["costBasis"])
    cash = dec(updated["cash"])
    fees = qf + of + bf * quote / qty

    if proposal["side"] == "BUY":
        if bf >= qty:
            raise ValueError("Base commission exceeds acquisition")
        spent = quote + qf + of
        addition = max(Decimal(0), spent - cash)
        updated["totalContributed"] = str(dec(updated["totalContributed"]) + addition)
        cash = max(Decimal(0), cash - spent)
        position += qty - bf
        cost += spent
        # 部分成交或资金不足缩减买单记账但不永久提高维持目标
        if (
            dec(proposal["increment"]) > 0
            and order["status"] == "FILLED"
            and quote >= dec(proposal["amount"]) - Decimal("0.01")
        ):
            cycle = updated["cycle"]
            if not cycle or cycle["id"] != proposal["cycleId"] or cycle["nextStage"] != proposal["stage"]:
                raise ValueError("Stale reinvestment proposal")
            increment = dec(proposal["increment"])
            updated["target"] = str(dec(updated["target"]) + increment)
            updated["profitAllocated"] = str(dec(updated["profitAllocated"]) + increment)
            cycle["spent"] = str(dec(cycle["spent"]) + increment)
            cycle["nextStage"] += 1
    elif proposal["side"] == "SELL":
        removed = qty + bf
        if removed > position + Decimal("0.00000001"):
            raise ValueError("Sale exceeds tracked holdings")
        removed = min(removed, position)
        removed_cost = cost * removed / position
        proceeds = quote - qf - of
        if proceeds < 0:
            raise ValueError("Fees exceed proceeds")
        updated["realizedProfit"] = str(dec(updated["realizedProfit"]) + proceeds - removed_cost)
        cost -= removed_cost
        position -= removed
        cash += proceeds
    else:
        raise ValueError("Unknown order side")

    updated.update(
        quantity=str(position),
        costBasis=str(cost),
        cash=str(cash),
        fees=str(dec(updated["fees"]) + fees),
        lastSignal=proposal["signal"],
        lastAction=proposal["side"].lower(),
        lastPrice=str(quote / qty),
    )
    return updated


def metrics(state: dict[str, Any], price: Any) -> dict[str, Decimal]:
    price_d = dec(price)
    equity = dec(state["cash"]) + dec(state["quantity"]) * price_d
    capital = dec(state["totalContributed"])
    profit = equity + dec(state.get("withdrawals", 0)) - capital
    return {
        "equity": equity,
        "capital": capital,
        "profit": profit,
        "returnPct": profit / capital * 100 if capital else Decimal(0),
        "realized": dec(state["realizedProfit"]),
        "unrealized": dec(state["quantity"]) * price_d - dec(state["costBasis"]),
    }


def compute_next_trigger(schedule_time: str, now_bj: datetime) -> datetime:
    """计算下一个每日触发时间点（北京时间，默认 08:03）。"""
    hhmm = parse_schedule_time(schedule_time)
    hh, mm = map(int, hhmm.split(":", 1))
    now = now_bj.astimezone(DISPLAY_ZONE)
    cand = datetime(now.year, now.month, now.day, hh, mm, 0, tzinfo=DISPLAY_ZONE)
    if cand <= now:
        cand += timedelta(days=1)
    return cand
