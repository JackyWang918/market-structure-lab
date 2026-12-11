from collections.abc import Sequence
from dataclasses import asdict
from decimal import Decimal, InvalidOperation

from .config import BAR_DURATION
from .data import Candle
from .deepseek import candle_time, local_ranges, parse_reference
from .price_action import describe_price_action

LIVE_TREND_BARS = 24


def previous_range_comparison(candles: Sequence[Candle]) -> dict | None:
    """Compare two successive closes to the same range known at the earlier close."""
    window = candles[-10:]
    if len(window) < 10 or any(newer.close_time - older.close_time != BAR_DURATION
                               for older, newer in zip(window, window[1:])):
        return None
    prior_range = local_ranges(window[:-1])[0]
    high, low = prior_range["高"], prior_range["低"]
    previous, current = window[-2:]
    prior_position = prior_range["当前收盘相对区间"]
    position = "上方" if current.close > high else "下方" if current.close < low else "区间内"
    change = {
        ("区间内", "区间内"): "两轮收盘均在上轮区间内",
        ("区间内", "上方"): "本轮收盘突破上轮区间上沿",
        ("区间内", "下方"): "本轮收盘跌破上轮区间下沿",
        ("上方", "上方"): "本轮收盘仍在上轮区间上沿上方",
        ("下方", "下方"): "本轮收盘仍在上轮区间下沿下方",
        ("上方", "区间内"): "本轮收盘跌回上轮区间",
        ("下方", "区间内"): "本轮收盘收回上轮区间下沿",
        ("上方", "下方"): "本轮收盘从上轮区间上方转至下方",
        ("下方", "上方"): "本轮收盘从上轮区间下方转至上方",
    }[(prior_position, position)]
    if prior_position == "下方" and current.close == low:
        change = "本轮恰好收在上轮区间下沿"
    if prior_position == "上方" and current.close == high:
        change = "本轮恰好收在上轮区间上沿"
    return {
        "上轮收盘时间": candle_time(previous), "上轮收盘": previous.close, "上轮位置": prior_position,
        "本轮收盘时间": candle_time(current), "本轮收盘": current.close, "本轮位置": position,
        "上轮区间": {key: prior_range[key] for key in ("起止", "高", "高点时间", "低", "低点时间")},
        "变化": change,
    }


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
                 prices: dict, current_time: str, *, trackable: bool, candidate_provided: bool = True) -> dict:
    close = {"time": current_time, "field": "收", "price": prices[current_time]["收"]}
    check = {"side": side, "close": close, "level": level}
    if not trackable:
        return {**check, "status": "untracked"}
    if level is not None:
        threshold = level["reference"]["price"]
        crossed = close["price"] > threshold if side == "SHORT" else close["price"] < threshold
        status = ("passed" if action == "全平" else "breached") if crossed else "not_breached"
        return {**check, "status": status}
    pending = {**check, "status": "pending"}
    if action != "继续观察":
        return {**pending, "registration_issue": "requires_observation"}
    if candidate is None:
        return {**pending, "registration_issue": "no_candidate" if candidate_provided else "missing_field"}
    try:
        ref = parse_reference(candidate, prices)
    except (KeyError, TypeError, ValueError):
        return {**pending, "registration_issue": "invalid_reference"}
    checked = {**pending, "candidate": asdict(ref)}
    if ref.time >= current_time:
        return {**checked, "registration_issue": "reference_not_earlier"}
    valid_fields = {"高", "收"} if side == "SHORT" else {"低", "收"}
    if ref.field not in valid_fields:
        return {**checked, "registration_issue": "wrong_field"}
    still_valid = close["price"] < ref.price if side == "SHORT" else close["price"] > ref.price
    if not still_valid:
        return {**checked, "registration_issue": "not_on_valid_side"}
    return {**check, "status": "registered", "level": {"registered_at": current_time, "reference": asdict(ref)}}


def registration_issue_line(check: dict) -> str | None:
    issues = {
        "requires_observation": "失效位只能在继续观察时登记。",
        "no_candidate": "模型未给出可登记的候选失效位。",
        "missing_field": "模型漏填了独立的失效位字段。",
        "invalid_reference": "候选无法对应到输入 K 线中的时间和价位字段。",
        "reference_not_earlier": "候选引用必须早于本轮收盘。",
        "wrong_field": "候选价位字段与该仓位方向不符。",
        "not_on_valid_side": "本轮收盘已触及或越过候选价位。",
    }
    issue = issues.get(check.get("registration_issue"))
    return f"未登记原因 · {issue}" if issue else None


def close_check_lines(check: dict) -> list[str]:
    close, level = check["close"], check["level"]
    close_line = f"本轮收盘 · {close['time']} · {close['price']} USDT"
    status = check["status"]
    if status == "untracked":
        return ["结构核验 · 缺少可用于识别同一仓位的快照信息，本轮不允许自动全平。", close_line]
    if level is None:
        lines = ["结构核验 · 尚无已登记的失效位，本轮不允许自动全平。", close_line]
        if issue := registration_issue_line(check):
            lines.append(issue)
        if ref := check.get("candidate"):
            lines.append(f"候选价位 · {ref['time']} · {ref['field']} {ref['price']} USDT")
        return lines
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
