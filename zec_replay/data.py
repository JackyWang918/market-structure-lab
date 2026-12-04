import csv
import json
import math
from calendar import monthrange
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from .config import (
    BAR_DURATION, BINANCE_URL, HISTORY_MONTHS, INTERVAL, PAGE_LIMIT,
    REQUEST_ATTEMPTS, REQUEST_TIMEOUT, SYMBOL,
)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MILLISECOND = timedelta(milliseconds=1)
CSV_FIELDS = ("open_time", "close_time", "open", "high", "low", "close", "volume")


class DataError(RuntimeError):
    pass


@dataclass(frozen=True)
class Candle:
    open_time: datetime
    close_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


def normalize(candles: Iterable[Candle], as_of: datetime) -> tuple[Candle, ...]:
    by_open = {}
    for candle in candles:
        if candle.close_time > as_of:
            continue
        if (candle.open_time - EPOCH) % BAR_DURATION or candle.close_time - candle.open_time != BAR_DURATION:
            raise DataError(f"K 线时间不符合 {INTERVAL} 周期：{candle.open_time.isoformat()}")
        values = (candle.open, candle.high, candle.low, candle.close, candle.volume)
        if (not all(math.isfinite(value) for value in values) or candle.volume < 0
                or not candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high):
            raise DataError(f"OHLCV 数值无效：{candle.open_time.isoformat()}")
        if by_open.setdefault(candle.open_time, candle) != candle:
            raise DataError(f"同一开盘时间的 K 线内容冲突：{candle.open_time.isoformat()}")

    ordered = tuple(by_open[stamp] for stamp in sorted(by_open))
    if not ordered:
        raise DataError("没有已收盘的 K 线")
    for previous, current in zip(ordered, ordered[1:]):
        if current.open_time != previous.close_time:
            missing = (current.open_time - previous.close_time) // BAR_DURATION
            raise DataError(f"数据缺口：从 {previous.close_time.isoformat()} 起缺 {missing} 根 {INTERVAL} K 线")
    return ordered


def parse_utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError(f"时间必须带时区：{value}")
    return stamp.astimezone(UTC)


def read_csv(path: Path) -> tuple[Candle, ...]:
    try:
        with path.open(newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            if not set(CSV_FIELDS).issubset(reader.fieldnames or ()):
                raise DataError(f"CSV 必须包含列 {', '.join(CSV_FIELDS)}")
            candles = []
            for row in reader:
                try:
                    candles.append(Candle(
                        parse_utc(row["open_time"]), parse_utc(row["close_time"]),
                        *(float(row[field]) for field in CSV_FIELDS[2:]),
                    ))
                except (ValueError, TypeError) as exc:
                    raise DataError(f"CSV 第 {reader.line_num} 行无法解析：{exc}") from exc
    except (OSError, csv.Error, UnicodeError) as exc:
        raise DataError(f"无法读取 {path}：{exc}") from exc
    return normalize(candles, datetime.now(UTC))


def write_csv(path: Path, candles: Iterable[Candle]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, newline="", encoding="utf-8", mode="w") as stream:
        temporary = Path(stream.name)
        try:
            writer = csv.writer(stream)
            writer.writerow(CSV_FIELDS)
            for candle in candles:
                writer.writerow((candle.open_time.isoformat(), candle.close_time.isoformat(),
                                 candle.open, candle.high, candle.low, candle.close, candle.volume))
            stream.close()
            temporary.replace(path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def subtract_months(stamp: datetime, months: int) -> datetime:
    year, month = divmod(stamp.year * 12 + stamp.month - 1 - months, 12)
    month += 1
    return stamp.replace(year=year, month=month, day=min(stamp.day, monthrange(year, month)[1]))


def request_json(endpoint: str, **params):
    url = f"{BINANCE_URL}{endpoint}"
    if params:
        url = f"{url}?{urlencode(params)}"
    for attempt in range(1, REQUEST_ATTEMPTS + 1):
        try:
            with urlopen(url, timeout=REQUEST_TIMEOUT) as response:
                return json.load(response)
        except (OSError, ValueError) as exc:
            if isinstance(exc, HTTPError):
                with exc:
                    reason = f"HTTP {exc.code} {exc.reason} {exc.read(400).decode('utf-8', errors='replace')}"
            else:
                reason = str(exc.reason) if isinstance(exc, URLError) else str(exc)
            if attempt == REQUEST_ATTEMPTS:
                raise DataError(f"请求币安失败（尝试 {attempt} 次）：{url} · {reason}") from exc
            sleep(2 ** (attempt - 1))


def fetch_history() -> tuple[Candle, ...]:
    server = request_json("/fapi/v1/time")
    try:
        as_of = EPOCH + int(server["serverTime"]) * MILLISECOND
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise DataError(f"币安服务器时间响应无效：{server!r}") from exc

    cutoff = as_of - (as_of - EPOCH) % BAR_DURATION
    start = subtract_months(cutoff, HISTORY_MONTHS)
    candles = []
    cursor = start
    while cursor < cutoff:
        page_end = min(cursor + PAGE_LIMIT * BAR_DURATION, cutoff)
        rows = request_json(
            "/fapi/v1/klines", symbol=SYMBOL, interval=INTERVAL, limit=PAGE_LIMIT,
            startTime=(cursor - EPOCH) // MILLISECOND,
            endTime=(page_end - EPOCH) // MILLISECOND - 1,
        )
        if not isinstance(rows, list):
            raise DataError(f"币安 K 线响应无效（{cursor.isoformat()}）：{rows!r}")
        for row in rows:
            try:
                open_time = EPOCH + int(row[0]) * MILLISECOND
                close_time = EPOCH + (int(row[6]) + 1) * MILLISECOND
                if start <= open_time and close_time <= cutoff:
                    candles.append(Candle(open_time, close_time, *(float(value) for value in row[1:6])))
            except (IndexError, KeyError, TypeError, ValueError, OverflowError) as exc:
                raise DataError(f"币安 K 线记录无法解析（分页起点 {cursor.isoformat()}）：{row!r}") from exc
        cursor = page_end

    if not candles:
        raise DataError(f"币安未返回 {SYMBOL} {INTERVAL} 的已收盘 K 线：{start.isoformat()} 至 {cutoff.isoformat()}")
    ordered = normalize(candles, cutoff)
    if ordered[0].open_time != start or ordered[-1].close_time != cutoff:
        raise DataError(
            f"数据首尾有缺口：预期 {start.isoformat()} 至 {cutoff.isoformat()}，"
            f"实际 {ordered[0].open_time.isoformat()} 至 {ordered[-1].close_time.isoformat()}"
        )
    return ordered
