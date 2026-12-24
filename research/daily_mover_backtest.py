"""Backtest daily_mover_monitor signals (daily-mover-v2 & trend-research-v1) on Binance USD-M perpetuals.

Usage:
    uv run python research/daily_mover_backtest.py
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import sqlite3
from statistics import mean, median
from time import sleep

import requests


PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DB = PROJECT_ROOT / "data" / "daily_mover_1d_cache.sqlite3"
BINANCE_URL = "https://fapi.binance.com"
HISTORY_LIMIT = 400  # ~13 months of daily candles
CUTOFF_DATE = date(2026, 12, 23)  # last completed UTC day
FEE_SLIP_ONE_WAY = 0.0015  # 0.05% fee + 0.10% slippage


@dataclass(frozen=True)
class Bar:
    day: date
    open: float
    high: float
    low: float
    close: float
    qvol: float


def _init_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS klines_1d (
            symbol TEXT NOT NULL,
            open_date TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            quote_volume REAL NOT NULL,
            PRIMARY KEY (symbol, open_date)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    con.commit()
    return con


def _fetch_symbols() -> list[str]:
    r = requests.get(f"{BINANCE_URL}/fapi/v1/exchangeInfo", timeout=15)
    r.raise_for_status()
    syms = [
        str(s["symbol"])
        for s in r.json().get("symbols", [])
        if s.get("contractType") == "PERPETUAL"
        and s.get("status") == "TRADING"
        and s.get("quoteAsset") in ("USDT", "USDC")
    ]
    return sorted(set(syms))


def _fetch_one_symbol(symbol: str, end_ms: int) -> tuple[str, list[tuple]]:
    session = requests.Session()
    for attempt in range(4):
        try:
            resp = session.get(
                f"{BINANCE_URL}/fapi/v1/klines",
                params={
                    "symbol": symbol,
                    "interval": "1d",
                    "endTime": end_ms,
                    "limit": HISTORY_LIMIT,
                },
                timeout=15,
            )
            if resp.status_code in (418, 429) or resp.status_code >= 500:
                sleep(1.0 * (attempt + 1))
                continue
            resp.raise_for_status()
            rows = []
            for k in resp.json():
                open_dt = datetime.fromtimestamp(int(k[0]) / 1000, UTC).date()
                close_ms = int(k[6])
                if open_dt <= CUTOFF_DATE and close_ms <= end_ms:
                    rows.append(
                        (
                            symbol,
                            open_dt.isoformat(),
                            float(k[1]),
                            float(k[2]),
                            float(k[3]),
                            float(k[4]),
                            float(k[7]),
                        )
                    )
            return symbol, rows
        except Exception:
            if attempt == 3:
                return symbol, []
            sleep(0.8 * (attempt + 1))
    return symbol, []


def ensure_cache() -> dict[str, list[Bar]]:
    con = _init_db(CACHE_DB)
    cur = con.cursor()
    meta = dict(cur.execute("SELECT key, value FROM meta").fetchall())
    if meta.get("cutoff_date") != CUTOFF_DATE.isoformat():
        symbols = _fetch_symbols()
        print(f"Fetching 1d klines for {len(symbols)} perpetuals up to {CUTOFF_DATE}...", flush=True)
        end_dt = datetime(CUTOFF_DATE.year, CUTOFF_DATE.month, CUTOFF_DATE.day, 23, 59, 59, 999000, UTC)
        end_ms = int(end_dt.timestamp() * 1000)
        done = 0
        batch_rows: list[tuple] = []
        with ThreadPoolExecutor(max_workers=8) as ex:
            futures = {ex.submit(_fetch_one_symbol, sym, end_ms): sym for sym in symbols}
            for fut in as_completed(futures):
                _, rows = fut.result()
                batch_rows.extend(rows)
                done += 1
                if done % 100 == 0 or done == len(symbols):
                    print(f"  fetched {done}/{len(symbols)} symbols ({len(batch_rows)} bars)", flush=True)
        cur.executemany(
            "INSERT OR REPLACE INTO klines_1d VALUES (?, ?, ?, ?, ?, ?, ?)",
            batch_rows,
        )
        cur.execute(
            "INSERT OR REPLACE INTO meta VALUES ('cutoff_date', ?)",
            (CUTOFF_DATE.isoformat(),),
        )
        con.commit()
    else:
        print(f"Using cached 1d klines from {CACHE_DB} (cutoff={CUTOFF_DATE})", flush=True)

    series: dict[str, list[Bar]] = {}
    for sym, d_str, o, h, l, c, qv in cur.execute(
        "SELECT symbol, open_date, open, high, low, close, quote_volume FROM klines_1d ORDER BY symbol, open_date"
    ):
        series.setdefault(sym, []).append(Bar(date.fromisoformat(d_str), o, h, l, c, qv))
    con.close()
    return series


def _is_contiguous(bars: list[Bar]) -> bool:
    for i in range(1, len(bars)):
        if (bars[i].day - bars[i - 1].day).days != 1:
            return False
    return True


def _detect_daily_mover(window11: list[Bar]) -> tuple[str, float, float] | None:
    """Exact replica of daily_mover_monitor.detector.detect."""
    if len(window11) != 11 or window11[0].close <= 0:
        return None
    if not _is_contiguous(window11):
        return None
    change_10d = (window11[-1].close - window11[0].close) / window11[0].close * 100.0
    if change_10d < 20.0:
        return None

    def _win(days: int, min_rise: float):
        rows = window11[-days:]
        low_idx = min(range(days), key=lambda idx: rows[idx].low)
        high_idx = max(range(days), key=lambda idx: rows[idx].high)
        lo = rows[low_idx].low
        hi = rows[high_idx].high
        if lo <= 0 or low_idx >= high_idx:
            return None
        rise = (hi - lo) / lo * 100.0
        if rise < min_rise:
            return None
        peak = max(r.high for r in rows[low_idx:])
        dd = (peak - rows[-1].close) / peak * 100.0
        return rise, dd

    five = _win(5, 50.0)
    seven = _win(7, 80.0)
    if five and seven:
        return "5D+7D", five[0], five[1]
    if five:
        return "5D 涨50%+", five[0], five[1]
    if seven:
        return "7D 涨80%+", seven[0], seven[1]
    return None


def _trend_candidate_reason(bars: list[Bar]) -> bool:
    """Exact replica of daily_mover_monitor.trend.candidate_reason."""
    if len(bars) < 21 or not _is_contiguous(bars[-21:]):
        return False
    recent = bars[-1]
    if recent.close <= 0:
        return False
    if median(b.qvol for b in bars[-5:]) < 100_000.0:
        return False
    prior_high = max(b.close for b in bars[-21:-1])
    if recent.close <= prior_high * 1.01:
        return False
    if recent.close < bars[-5].close * 1.08:
        return False
    return True


def _trend_analyze(bars: list[Bar], prior_stage: str | None) -> dict | None:
    """Exact replica of daily_mover_monitor.trend.analyze."""
    if len(bars) < 21 or not _is_contiguous(bars[-min(30, len(bars)):]):
        return None
    close = bars[-1].close
    prev14 = max(b.close for b in bars[-15:-1])
    prev30 = max(b.close for b in bars[-31:-1]) if len(bars) >= 31 else None
    new14 = close > prev14
    new30 = (close > prev30) if prev30 is not None else False
    center10 = median(b.close for b in bars[-10:])
    prior_center10 = median(b.close for b in bars[-20:-10])
    pivots = [
        bars[i].low
        for i in range(2, len(bars) - 2)
        if all(bars[i].low < bars[j].low for j in (i - 2, i - 1, i + 1, i + 2))
    ]
    prior_peak = max(b.close for b in bars[-30:-1])
    drawdown = (prior_peak - close) / prior_peak * 100.0 if prior_peak > close else 0.0
    lows_rising = len(pivots) >= 2 and pivots[-1] > pivots[-2]
    lows_falling = len(pivots) >= 2 and pivots[-1] < pivots[-2]

    if new30:
        stage = "再次扩张" if prior_stage and prior_stage not in ("初次扩张", "再次扩张") else (prior_stage or "初次扩张")
    elif prior_stage in ("走弱", "回升观察") and close > max(b.close for b in bars[-6:-1]) and center10 >= prior_center10:
        stage = "回升观察"
    elif drawdown >= 25.0 or (lows_falling and center10 < prior_center10 * 0.95):
        stage = "走弱"
    elif new14:
        stage = "再次扩张" if prior_stage and prior_stage not in ("初次扩张", "再次扩张") else (prior_stage or "初次扩张")
    elif close >= prior_peak * 0.85 and center10 >= prior_center10 * 0.98:
        stage = "高位整理"
    else:
        stage = "回撤观察"

    return {
        "stage": stage,
        "stage_changed": bool(prior_stage and prior_stage != stage),
        "new30": new30,
        "center_rising": center10 > prior_center10,
        "lows_rising": lows_rising,
    }


@dataclass
class Event:
    group: str
    symbol: str
    signal_day: date
    entry_price: float
    fut_bars: list[Bar]


def _sim_trade(entry: float, fut: list[Bar], sl_pct: float, trail_act: float, trail_dd: float, max_days: int) -> tuple[float, str]:
    """Simulate causal trade with hard SL + trailing TP + max hold days."""
    sl_price = entry * (1.0 - sl_pct)
    peak = entry
    trailing = False
    n = min(len(fut), max_days)
    for i in range(n):
        b = fut[i]
        # Conservative intraday ordering: check stop before new peak on same bar
        if b.low <= sl_price:
            exit_p = min(b.open, sl_price) if b.open <= sl_price else sl_price
            net = (exit_p * (1.0 - FEE_SLIP_ONE_WAY)) / (entry * (1.0 + FEE_SLIP_ONE_WAY)) - 1.0
            return net, "SL" if not trailing else "TRAIL"
        if b.high > peak:
            peak = b.high
        if not trailing and peak >= entry * (1.0 + trail_act):
            trailing = True
        if trailing:
            trail_stop = peak * (1.0 - trail_dd)
            if trail_stop > sl_price:
                sl_price = trail_stop
            if b.low <= sl_price:
                exit_p = sl_price
                net = (exit_p * (1.0 - FEE_SLIP_ONE_WAY)) / (entry * (1.0 + FEE_SLIP_ONE_WAY)) - 1.0
                return net, "TRAIL"
    exit_p = fut[n - 1].close
    net = (exit_p * (1.0 - FEE_SLIP_ONE_WAY)) / (entry * (1.0 + FEE_SLIP_ONE_WAY)) - 1.0
    return net, "TIME"


def _summarize(name: str, events: list[Event]) -> None:
    # Require at least 30 forward days for clean 30d stats
    ev30 = [e for e in events if len(e.fut_bars) >= 30]
    ev60 = [e for e in events if len(e.fut_bars) >= 60]
    if not ev30:
        print(f"{name:<28} N=0")
        return

    max_30 = [max(b.high for b in e.fut_bars[:30]) / e.entry_price - 1.0 for e in ev30]
    end_30 = [e.fut_bars[29].close / e.entry_price - 1.0 for e in ev30]
    mdd_30 = [min(b.low for b in e.fut_bars[:30]) / e.entry_price - 1.0 for e in ev30]

    hit50_30 = sum(x >= 0.50 for x in max_30) / len(ev30) * 100
    hit100_30 = sum(x >= 1.00 for x in max_30) / len(ev30) * 100
    hit100_60 = (
        sum(max(b.high for b in e.fut_bars[:60]) / e.entry_price - 1.0 >= 1.00 for e in ev60) / len(ev60) * 100
        if ev60 else 0.0
    )

    r1 = [_sim_trade(e.entry_price, e.fut_bars, 0.20, 0.30, 0.20, 60)[0] for e in ev30]
    r2 = [_sim_trade(e.entry_price, e.fut_bars, 0.15, 0.25, 0.15, 45)[0] for e in ev30]

    def _stats(rets: list[float]) -> str:
        wins = [x for x in rets if x > 0]
        losses = [x for x in rets if x <= 0]
        wr = len(wins) / len(rets) * 100
        avg_w = mean(wins) * 100 if wins else 0.0
        avg_l = mean(losses) * 100 if losses else 0.0
        ev = mean(rets) * 100
        pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else 9.99
        return f"WR={wr:4.1f}% EV={ev:+5.2f}% PF={pf:4.2f} (+{avg_w:4.1f}%/{avg_l:5.1f}%)"

    print(
        f"{name:<28} N={len(ev30):4d} | "
        f"30d>=50%:{hit50_30:4.1f}% 30d翻倍:{hit100_30:4.1f}% 60d翻倍:{hit100_60:4.1f}% | "
        f"30d期末中位:{median(end_30)*100:+6.1f}% 均值:{mean(end_30)*100:+6.1f}% 最大回撤中位:{median(mdd_30)*100:+5.1f}% | "
        f"R1(-20/T20): {_stats(r1)} | R2(-15/T15): {_stats(r2)}"
    )


def main() -> None:
    series = ensure_cache()
    btc = {b.day: b for b in series.get("BTCUSDT", [])}
    btc_days = sorted(btc.keys())
    btc_ret5: dict[date, float] = {}
    for i in range(5, len(btc_days)):
        d = btc_days[i]
        d_prev = btc_days[i - 4]  # align with bars[-5]
        if btc[d_prev].close > 0:
            btc_ret5[d] = btc[d].close / btc[d_prev].close - 1.0

    groups: dict[str, list[Event]] = {
        "1_mover_all(5D50/7D80)": [],
        "1a_mover_low_dd(<=15%)": [],
        "1b_mover_high_dd(>15%)": [],
        "2_trend_init(20d新高+5d8%)": [],
        "2a_init+放量(>=2.5x)": [],
        "2b_init+相对BTC5d>=10%": [],
        "2c_init+中盘(1M~50M)+未暴涨": [],
        "2d_init+放量+强BTC+未暴涨": [],
        "3_trend_reexpand(再次扩张)": [],
        "3a_reexpand+全齐(今天简报)": [],
        "3b_reexpand+放量(>=2.0x)": [],
    }

    btw_log: list[str] = []

    for sym, bars in series.items():
        if len(bars) < 55:
            continue
        last_mover_day: date | None = None
        watch_active = False
        last_high_day: date | None = None
        prior_stage: str | None = None
        last_reexpand_day: date | None = None

        for i in range(20, len(bars) - 1):
            b = bars[i]
            next_open = bars[i + 1].open
            if next_open <= 0:
                continue
            fut = bars[i + 1:]

            # 1. Daily Mover v2
            if i >= 10:
                dm = _detect_daily_mover(bars[i - 10: i + 1])
                if dm is not None and (last_mover_day is None or (b.day - last_mover_day).days >= 15):
                    sig_name, rise_pct, dd_pct = dm
                    last_mover_day = b.day
                    ev = Event("mover", sym, b.day, next_open, fut)
                    groups["1_mover_all(5D50/7D80)"].append(ev)
                    if dd_pct <= 15.0:
                        groups["1a_mover_low_dd(<=15%)"].append(ev)
                    else:
                        groups["1b_mover_high_dd(>15%)"].append(ev)
                    if sym == "BTWUSDT":
                        max30 = max(x.high for x in fut[:30]) / next_open - 1.0 if fut else 0.0
                        btw_log.append(f"  {b.day} [异动榜 {sig_name}] rise={rise_pct:.1f}% dd={dd_pct:.1f}% entry={next_open:.5f} -> 30d最高={max30*100:+.1f}%")

            # 2. Trend Research v1 state machine
            hist = bars[max(0, i - 89): i + 1]
            if not watch_active:
                if _trend_candidate_reason(hist):
                    watch_active = True
                    last_high_day = b.day
                    prior_stage = None
                    ev = Event("trend_init", sym, b.day, next_open, fut)
                    groups["2_trend_init(20d新高+5d8%)"].append(ev)

                    med_vol20 = median(x.qvol for x in bars[max(0, i - 20): i]) if i >= 20 else 0.0
                    med_vol5 = median(x.qvol for x in bars[i - 4: i + 1])
                    vol_ratio = (b.qvol / med_vol20) if med_vol20 > 0 else 0.0
                    ret5 = b.close / bars[i - 4].close - 1.0
                    rs5 = ret5 - btc_ret5.get(b.day, 0.0)
                    low30 = min(x.close for x in bars[max(0, i - 29): i + 1])
                    ext30 = b.close / low30 - 1.0 if low30 > 0 else 9.9

                    if vol_ratio >= 2.5:
                        groups["2a_init+放量(>=2.5x)"].append(ev)
                    if rs5 >= 0.10:
                        groups["2b_init+相对BTC5d>=10%"].append(ev)
                    if 1_000_000 <= med_vol5 <= 50_000_000 and ext30 <= 0.60:
                        groups["2c_init+中盘(1M~50M)+未暴涨"].append(ev)
                    if vol_ratio >= 2.5 and rs5 >= 0.10 and ext30 <= 0.60:
                        groups["2d_init+放量+强BTC+未暴涨"].append(ev)

                    if sym == "BTWUSDT":
                        max30 = max(x.high for x in fut[:30]) / next_open - 1.0 if fut else 0.0
                        btw_log.append(f"  {b.day} [趋势首次入池] vol={vol_ratio:.1f}x rs5={rs5*100:+.1f}% ext30={ext30*100:+.1f}% entry={next_open:.5f} -> 30d最高={max30*100:+.1f}%")

            if watch_active:
                res = _trend_analyze(hist, prior_stage)
                if res is not None:
                    if res["new30"]:
                        last_high_day = b.day
                    if res["stage_changed"] and res["stage"] == "再次扩张":
                        if last_reexpand_day is None or (b.day - last_reexpand_day).days >= 10:
                            last_reexpand_day = b.day
                            ev = Event("reexpand", sym, b.day, next_open, fut)
                            groups["3_trend_reexpand(再次扩张)"].append(ev)
                            if res["new30"] and res["center_rising"] and res["lows_rising"]:
                                groups["3a_reexpand+全齐(今天简报)"].append(ev)
                            med_vol20 = median(x.qvol for x in bars[max(0, i - 20): i]) if i >= 20 else 0.0
                            vol_ratio = (b.qvol / med_vol20) if med_vol20 > 0 else 0.0
                            if vol_ratio >= 2.0:
                                groups["3b_reexpand+放量(>=2.0x)"].append(ev)
                            if sym == "BTWUSDT":
                                max30 = max(x.high for x in fut[:30]) / next_open - 1.0 if fut else 0.0
                                btw_log.append(f"  {b.day} [转入再次扩张] new30={res['new30']} ctr={res['center_rising']} low={res['lows_rising']} entry={next_open:.5f} -> 30d最高={max30*100:+.1f}%")
                    prior_stage = res["stage"]
                    if last_high_day and (b.day - last_high_day).days >= 120:
                        watch_active = False
                        prior_stage = None

    print("\n================ 回测汇总 (截至 2026-12-23，次日开盘入场，双边0.30%成本) ================")
    for name, evs in groups.items():
        _summarize(name, evs)

    if "BTWUSDT" in series:
        btw_bars = series["BTWUSDT"]
        lo = min(btw_bars, key=lambda x: x.low)
        hi = max(btw_bars, key=lambda x: x.high)
        print(f"\n================ BTWUSDT 专项复盘 ({btw_bars[0].day} ~ {btw_bars[-1].day}, {len(btw_bars)}根日K) ================")
        print(f"最低点: {lo.day} low={lo.low:.5f} | 最高点: {hi.day} high={hi.high:.5f} (区间倍数 {hi.high/lo.low:.2f}x)")
        for line in btw_log:
            print(line)


if __name__ == "__main__":
    main()
