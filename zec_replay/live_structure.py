from collections.abc import Sequence
from dataclasses import asdict
from decimal import Decimal, InvalidOperation

from .data import Candle
from .deepseek import candle_time, local_ranges, parse_reference
from .price_action import describe_price_action

LIVE_TREND_BARS = 24


def live_structure_context(candles: Sequence[Candle], ranges: Sequence[dict] | None = None) -> dict | None:
    """Describe the broader trend and the close's short-term position independently."""
    if len(candles) < LIVE_TREND_BARS:
        return None
    window = candles[-LIVE_TREND_BARS:]
    trend = describe_price_action(window)
    previous_range = (local_ranges(candles) if ranges is None else ranges)[0]
    return {
        "趋势": {
            "周期": "近24小时",
            "方向": trend.direction.value,
            "起止": [candle_time(window[0]), candle_time(window[-1])],
            "首尾收盘差": round(window[-1].close - window[0].close, 8),
        },
        "前8小时区间": previous_range,
    }


def position_identity(position: dict) -> tuple | None:
    updated = position.get("updateTime")
    if type(updated) is not int or updated <= 0 or position.get("side") not in {"LONG", "SHORT"}:
        return None
    try:
        entry, qty = (Decimal(position[key]) for key in ("entryPrice", "quantity"))
        if entry.is_finite() and qty.is_finite() and entry > 0 and qty > 0:
            return position["side"], entry, qty, updated
    except (InvalidOperation, KeyError, TypeError, ValueError):
        pass
    return None


def unchanged_levels(previous: dict | None, positions: list[dict]) -> dict:
    if not previous:
        return {}
    earlier = {identity for item in previous["positions"] if (identity := position_identity(item)) is not None}
    levels = previous.get("close_levels", {})
    return {item["side"]: levels[item["side"]] for item in positions
            if position_identity(item) in earlier and item["side"] in levels}


def assess_close(side: str, action: str, level: dict | None, candidate: dict | None,
                 prices: dict, current_time: str, *, trackable: bool) -> dict:
    close = {"time": current_time, "field": "收", "price": prices[current_time]["收"]}
    check = {"side": side, "close": close, "level": level}
    if not trackable:
        return {**check, "status": "untracked"}
    if level is not None:
        threshold = level["reference"]["price"]
        crossed = close["price"] > threshold if side == "SHORT" else close["price"] < threshold
        status = ("passed" if action == "全平" else "breached") if crossed else "not_breached"
        return {**check, "status": status}
    if action == "继续观察" and candidate is not None:
        try:
            ref = parse_reference(candidate, prices)
            valid_fields = {"高", "收"} if side == "SHORT" else {"低", "收"}
            still_valid = close["price"] < ref.price if side == "SHORT" else close["price"] > ref.price
            if ref.time < current_time and ref.field in valid_fields and still_valid:
                level = {"registered_at": current_time, "reference": asdict(ref)}
                return {**check, "status": "registered", "level": level}
        except (KeyError, TypeError, ValueError):
            pass
    return {**check, "status": "pending"}


def close_check_lines(check: dict) -> list[str]:
    close, level = check["close"], check["level"]
    close_line = f"本轮收盘 · {close['time']} · {close['price']} USDT"
    status = check["status"]
    if status == "untracked":
        return ["结构核验 · 缺少可用于识别同一仓位的快照信息，本轮不允许自动全平。", close_line]
    if level is None:
        return ["结构核验 · 尚无已登记的失效位，本轮不允许自动全平。", close_line]
    verdict = {
        "registered": "本轮登记失效位，自下一轮起生效",
        "passed": "收盘已越过失效位",
        "breached": "收盘已越过失效位，本轮 AI 未提出全平",
        "not_breached": "收盘未越过失效位",
    }[status]
    ref = level["reference"]
    direction = "高于" if check["side"] == "SHORT" else "低于"
    return [f"结构核验 · {verdict}", close_line,
            f"失效条件 · 小时收盘严格{direction} {ref['price']} USDT",
            f"价位来源 · {ref['time']} · {ref['field']} {ref['price']} · {level['registered_at']} 登记"]
