import argparse
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO, TextIOWrapper
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import local
from time import sleep
from zipfile import ZipFile

import requests

from .config import PROJECT_DIR, REQUEST_ATTEMPTS, REQUEST_TIMEOUT, SYMBOL
from .data import EPOCH, MILLISECOND, DataError

ARCHIVE = "https://data.binance.vision/data/futures/um"
ARCHIVE_ORIGIN = "https://s3.ap-northeast-1.amazonaws.com/data.binance.vision/data/futures/um"
DAILY_MARKET_PATH = PROJECT_DIR / "data" / f"{SYMBOL}_1d_market.csv"
DAY = timedelta(days=1)
PRICE_FIELDS = ("open", "high", "low", "close")
FLOW_FIELDS = ("volume_eth", "taker_buy_eth", "taker_sell_eth", "volume_usdt", "taker_buy_usdt", "taker_sell_usdt")
OI_FIELDS = ("oi_time_utc", "open_interest_eth", "open_interest_usdt")
FIELDS = ("date_utc", *PRICE_FIELDS, *FLOW_FIELDS, *OI_FIELDS)
archive_connections = local()


def archive_csv(path: str, *, header: bool = False) -> list | None:
    session = getattr(archive_connections, "session", None)
    if session is None:
        session = archive_connections.session = requests.Session()
    for attempt in range(REQUEST_ATTEMPTS):
        base = ARCHIVE if attempt == 0 else ARCHIVE_ORIGIN
        url = f"{base}/{path}.zip"
        try:
            with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status_code == 404:
                    return None
                response.raise_for_status()
                content = response.content
            break
        except requests.RequestException as exc:
            if attempt + 1 == REQUEST_ATTEMPTS:
                raise DataError(f"下载失败 · {url} · {exc}") from exc
            sleep(2 ** attempt)

    with ZipFile(BytesIO(content)) as archive:
        name = archive.namelist()[0]
        with TextIOWrapper(archive.open(name), encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream) if header else csv.reader(stream))


def parse_klines(rows: list[list[str]]) -> dict[date, dict]:
    candles = {}
    for row in rows:
        if row[0] == "open_time":
            continue
        stamp = EPOCH + int(row[0]) * MILLISECOND
        if stamp.time() != time() or int(row[6]) != (stamp + DAY - EPOCH) // MILLISECOND - 1:
            raise DataError(f"日 K 时间无效 · {stamp.isoformat()}")
        opening, high, low, close, volume = map(Decimal, row[1:6])
        quote, buy, buy_quote = map(Decimal, (row[7], row[9], row[10]))
        numbers = (opening, high, low, close, volume, quote, buy, buy_quote)
        if (not all(value.is_finite() for value in numbers)
                or not 0 < low <= min(opening, close) <= max(opening, close) <= high
                or not 0 <= buy <= volume or not 0 <= buy_quote <= quote):
            raise DataError(f"日 K 价格或成交量无效 · {stamp.date()}")
        candle = dict(zip((*PRICE_FIELDS, *FLOW_FIELDS), (
            opening, high, low, close, volume, buy, volume - buy, quote, buy_quote, quote - buy_quote,
        )))
        if candles.setdefault(stamp.date(), candle) != candle:
            raise DataError(f"日 K 数据重复且值不同 · {stamp.date()}")
    return candles


def day_candle(day: date) -> dict | None:
    rows = archive_csv(f"daily/klines/{SYMBOL}/1d/{SYMBOL}-1d-{day}")
    return parse_klines(rows).get(day) if rows else None


def day_oi(day: date) -> dict | None:
    rows = archive_csv(f"daily/metrics/{SYMBOL}/{SYMBOL}-metrics-{day}", header=True)
    if not rows:
        return None
    samples = {}
    for row in rows:
        stamp = datetime.fromisoformat(row["create_time"]).replace(tzinfo=UTC)
        if stamp.date() != day or row["symbol"] != SYMBOL:
            raise DataError(f"OI 日期或交易对不符 · {day}")
        if not row["sum_open_interest"] or not row["sum_open_interest_value"]:
            continue
        values = Decimal(row["sum_open_interest"]), Decimal(row["sum_open_interest_value"])
        if not all(value.is_finite() and value >= 0 for value in values):
            raise DataError(f"OI 数值无效 · {stamp.isoformat()}")
        if samples.setdefault(stamp, values) != values:
            raise DataError(f"同一时间的 OI 数值不同 · {stamp.isoformat()}")
    if not samples:
        return None
    latest = max(samples)
    return dict(zip(OI_FIELDS, (latest.isoformat(), *samples[latest])))


def fetch_daily_market(end: date | None = None) -> list[dict]:
    latest_closed = datetime.now(UTC).date() - DAY
    if end is not None and end > latest_closed:
        raise DataError("结束日期须为已收盘的 UTC 日期。")

    if end is None:
        for offset in range(7):
            candidate = latest_closed - offset * DAY
            if day_candle(candidate) is not None and day_oi(candidate) is not None:
                end = candidate
                break
        else:
            raise DataError("最近七个已收盘日里没有找到同时发布的 K 线和 OI 归档。")

    days = [end - offset * DAY for offset in range(364, -1, -1)]
    months = sorted({day.strftime("%Y-%m") for day in days})
    candles = {}
    data = []
    with ThreadPoolExecutor(max_workers=12) as pool:
        monthly = [pool.submit(archive_csv, f"monthly/klines/{SYMBOL}/1d/{SYMBOL}-1d-{month}") for month in months]
        oi_requests = {day: pool.submit(day_oi, day) for day in days}
        for request in monthly:
            candles.update(parse_klines(request.result() or []))
        daily = {day: pool.submit(day_candle, day) for day in days if day not in candles}
        for day in days:
            candle = candles[day] if day in candles else daily[day].result()
            if candle is None:
                raise DataError(f"币安归档缺少日 K · {day}")
            data.append({"date_utc": day.isoformat(), **candle, **(oi_requests[day].result() or {})})
    return data


def write_daily_market(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, newline="", encoding="utf-8", mode="w") as stream:
        temporary = Path(stream.name)
        try:
            writer = csv.DictWriter(stream, FIELDS)
            writer.writeheader()
            writer.writerows(rows)
            stream.close()
            temporary.replace(path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="下载最近 365 根已收盘的 ETHUSDT 永续日 K、主动成交与 OI")
    parser.add_argument("--end", type=date.fromisoformat, help="结束日期（UTC），默认使用最新已归档日期")
    parser.add_argument("--output", type=Path, default=DAILY_MARKET_PATH)
    args = parser.parse_args()
    print("正在下载币安 ETHUSDT 永续日线和 OI 归档…", flush=True)
    rows = fetch_daily_market(args.end)
    write_daily_market(args.output, rows)
    oi_count = sum("open_interest_eth" in row for row in rows)
    print(f"{rows[0]['date_utc']} 至 {rows[-1]['date_utc']} · {len(rows)} 根日 K · {oi_count} 天 OI · {args.output}")


if __name__ == "__main__":
    main()
