"""极端资金费率后台监听与模拟成交引擎（纯只读行情 + 本地模拟账本）。"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import os
from pathlib import Path
import time

from .config import DB_PATH, MonitorConfig, load_config
from .market import BinancePublicClient, BookTop, MarketApiError, PremiumTicker
from .storage import (
    add_log,
    get_equity,
    list_open_trades,
    open_db,
    replace_watchlist,
    set_state,
)
from .ws_client import AllMarketWsFeed


def now_ms_utc() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


class FundingMonitorWorker:
    def __init__(
        self,
        cfg: MonitorConfig | None = None,
        client: BinancePublicClient | None = None,
        db_path: Path = DB_PATH,
        ws_feed: AllMarketWsFeed | None = None,
    ) -> None:
        self.cfg = cfg or load_config()
        self.client = client or BinancePublicClient()
        self.db_path = db_path
        self.ws_feed = ws_feed
        self._vol_cache: dict[str, tuple[int, float]] = {}  # sym -> (ts_ms, vol_30m)
        self._logged_skips: set[tuple[str, int]] = set()

    def _get_vol_30m(self, sym: str, now_ms: int, force: bool = False) -> float | None:
        cached = self._vol_cache.get(sym)
        if not force and cached and (now_ms - cached[0]) < 60_000:
            return cached[1]
        try:
            vol = self.client.fetch_vol_30m_usdt(sym)
            self._vol_cache[sym] = (now_ms, vol)
            return vol
        except MarketApiError:
            return cached[1] if cached else None

    def _close_trade(
        self,
        db,
        trade: dict,
        *,
        exit_price: float,
        exit_reason: str,
        now_ms: int,
        actual_fr: float | None = None,
    ) -> None:
        entry_price = float(trade["entry_price"])
        notional = float(trade["notional_usdt"])
        qty = float(trade["qty"])
        settle_ms = int(trade["settlement_time_ms"])

        # 若在结算前就已经触发止损，则未经历资费结算，资费支出为 0
        if now_ms < settle_ms:
            settled_fr = 0.0
        else:
            if actual_fr is None:
                try:
                    actual_fr = self.client.fetch_settled_funding_rate(trade["symbol"], settle_ms)
                except MarketApiError:
                    actual_fr = None
            settled_fr = float(actual_fr) if actual_fr is not None else float(trade["trigger_fr"])

        price_pnl = (entry_price - exit_price) * qty
        # 负费率时 actual_fr < 0，做空需支付资费 -> funding_pnl < 0
        funding_pnl = notional * settled_fr if now_ms >= settle_ms else 0.0
        fee = notional * (self.cfg.taker_fee_rate * 2.0)
        net_pnl = price_pnl + funding_pnl - fee
        net_ret = net_pnl / notional if notional > 0 else 0.0

        equity = get_equity(db, self.cfg.initial_equity_usdt) + net_pnl
        set_state(db, "equity_usdt", f"{equity:.6f}")

        adverse = max(float(trade["max_adverse_pct"]), (exit_price - entry_price) / entry_price)
        db.execute(
            """
            UPDATE paper_trades
            SET actual_fr = ?, last_price = ?, max_adverse_pct = ?,
                exit_time_ms = ?, exit_price = ?, exit_reason = ?,
                price_pnl_usdt = ?, funding_pnl_usdt = ?, fee_usdt = ?,
                net_pnl_usdt = ?, net_return_pct = ?, equity_after = ?,
                status = 'CLOSED'
            WHERE id = ?
            """,
            (
                settled_fr,
                exit_price,
                adverse,
                now_ms,
                exit_price,
                exit_reason,
                price_pnl,
                funding_pnl,
                fee,
                net_pnl,
                net_ret,
                equity,
                trade["id"],
            ),
        )
        db.execute(
            "INSERT OR REPLACE INTO equity_curve (ts_ms, equity_usdt, trade_id, note) VALUES (?, ?, ?, ?)",
            (now_ms, equity, trade["id"], f"{trade['symbol']} {exit_reason} {net_pnl:+.2f}U"),
        )
        add_log(
            db,
            now_ms,
            "CLOSE",
            (
                f"模拟平空 {trade['symbol']} [{exit_reason}] | 进={entry_price:.6g} 出={exit_price:.6g} | "
                f"价格PnL={price_pnl:+.2f}U 资费={funding_pnl:+.2f}U 费=-{fee:.2f}U | "
                f"净利={net_pnl:+.2f}U ({net_ret*100:+.2f}%) | 净值={equity:.2f}U"
            ),
            symbol=trade["symbol"],
        )

    def _manage_open_trades(self, db, books: dict[str, BookTop], now_ms: int) -> list[dict]:
        open_trades = list_open_trades(db)
        remaining: list[dict] = []
        for tr in open_trades:
            sym = tr["symbol"]
            book = books.get(sym)
            if book is None:
                try:
                    book = self.client.fetch_book_ticker(sym)
                except MarketApiError:
                    remaining.append(tr)
                    continue

            ask1 = book.ask_price
            entry_price = float(tr["entry_price"])
            sl_price = float(tr["sl_price"])
            settle_ms = int(tr["settlement_time_ms"])
            adverse = max(float(tr["max_adverse_pct"]), (ask1 - entry_price) / entry_price)

            if ask1 >= sl_price:
                self._close_trade(db, tr, exit_price=ask1, exit_reason="STOP_LOSS_5%", now_ms=now_ms)
                continue

            if now_ms >= settle_ms + self.cfg.hold_after_settle_sec * 1000:
                self._close_trade(db, tr, exit_price=ask1, exit_reason="TIME_5M", now_ms=now_ms)
                continue

            db.execute(
                "UPDATE paper_trades SET last_price = ?, max_adverse_pct = ? WHERE id = ?",
                (ask1, adverse, tr["id"]),
            )
            tr["last_price"] = ask1
            tr["max_adverse_pct"] = adverse
            remaining.append(tr)
        return remaining

    def _maybe_open_trades(
        self,
        db,
        candidates: list[tuple[PremiumTicker, BookTop | None, float | None, int]],
        open_trades: list[dict],
        now_ms: int,
    ) -> set[str]:
        opened_syms: set[str] = {t["symbol"] for t in open_trades}
        # 按费率从最负到较负排序，优先最极端标的
        candidates.sort(key=lambda x: x[0].funding_rate)

        for ticker, book, vol_30m, countdown_sec in candidates:
            sym = ticker.symbol
            settle_ms = ticker.next_funding_time_ms
            if not (self.cfg.entry_window_min_sec <= countdown_sec <= self.cfg.entry_window_max_sec):
                continue
            if ticker.funding_rate > self.cfg.trigger_neg_fr:
                continue

            # 检查该 (symbol, settlement_time_ms) 是否已开过仓（防重复）
            exists = db.execute(
                "SELECT 1 FROM paper_trades WHERE symbol = ? AND settlement_time_ms = ?",
                (sym, settle_ms),
            ).fetchone()
            if exists:
                continue

            # 实时拉取最新 30m 成交额与盘口确认
            fresh_vol = self._get_vol_30m(sym, now_ms, force=True)
            if fresh_vol is None:
                fresh_vol = vol_30m or 0.0

            if fresh_vol < self.cfg.min_vol_30m_usdt:
                key = (sym, settle_ms)
                if key not in self._logged_skips:
                    self._logged_skips.add(key)
                    add_log(
                        db,
                        now_ms,
                        "SKIP",
                        f"跳过 {sym}：资费 {ticker.funding_rate*100:.3f}% 达标，但 30m 成交额仅 {fresh_vol/1e6:.2f}M U (< {self.cfg.min_vol_30m_usdt/1e6:.1f}M U)",
                        symbol=sym,
                    )
                continue

            if len(opened_syms) >= self.cfg.max_concurrent_positions:
                key = (sym, settle_ms)
                if key not in self._logged_skips:
                    self._logged_skips.add(key)
                    add_log(
                        db,
                        now_ms,
                        "SKIP",
                        f"跳过 {sym}：已达同整点最大并发持仓上限 ({self.cfg.max_concurrent_positions})",
                        symbol=sym,
                    )
                continue

            if book is None or book.bid_price <= 0:
                try:
                    book = self.client.fetch_book_ticker(sym)
                except MarketApiError:
                    continue

            equity = get_equity(db, self.cfg.initial_equity_usdt)
            notional = equity * self.cfg.position_notional_ratio
            entry_price = book.bid_price  # 模拟市价开空按买一价成交
            qty = notional / entry_price
            sl_price = entry_price * (1.0 + self.cfg.stop_loss_pct)

            db.execute(
                """
                INSERT INTO paper_trades (
                    symbol, settlement_time_ms, trigger_fr, vol_30m_usdt,
                    entry_time_ms, entry_price, entry_mark, entry_spread_pct,
                    notional_usdt, qty, sl_price, last_price, max_adverse_pct, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'OPEN')
                """,
                (
                    sym,
                    settle_ms,
                    ticker.funding_rate,
                    fresh_vol,
                    now_ms,
                    entry_price,
                    ticker.mark_price,
                    book.spread_pct,
                    notional,
                    qty,
                    sl_price,
                    book.ask_price,
                ),
            )
            opened_syms.add(sym)
            add_log(
                db,
                now_ms,
                "OPEN",
                (
                    f"模拟开空 {sym} | 预测资费={ticker.funding_rate*100:.3f}% | 30m量={fresh_vol/1e6:.2f}M U | "
                    f"买一开仓价={entry_price:.6g} (点差 {book.spread_pct*100:.3f}%) | "
                    f"名义={notional:.1f}U | 止损={sl_price:.6g}"
                ),
                symbol=sym,
            )
        return opened_syms

    def run_once(self, now_ms: int | None = None) -> dict:
        """执行一次完整的全市场扫描 + 观察池更新 + 模拟仓位管理（优先使用 WebSocket 实时快照，零 REST 抖动）。"""
        ts_ms = now_ms if now_ms is not None else now_ms_utc()
        tickers: list[PremiumTicker] | None = None
        books: dict[str, BookTop] = {}
        data_source = "REST"

        if self.ws_feed is not None:
            ws_tickers, ws_books = self.ws_feed.snapshot(max_age_ms=30_000)
            if ws_tickers is not None:
                tickers = ws_tickers
                books = ws_books
                data_source = "WS"

        if tickers is None:
            tickers = self.client.fetch_all_premium_index()
            if self.ws_feed is not None:
                _, ws_books = self.ws_feed.snapshot()
                if len(ws_books) >= 50:
                    books = ws_books
                    data_source = "REST+WS盘口"
            if not books:
                books = self.client.fetch_all_book_tickers()

        with closing(open_db(self.db_path)) as db:
            with db:
                # 初始化资金曲线起点
                eq0 = get_equity(db, self.cfg.initial_equity_usdt)
                if db.execute("SELECT COUNT(*) FROM equity_curve").fetchone()[0] == 0:
                    db.execute(
                        "INSERT INTO equity_curve (ts_ms, equity_usdt, trade_id, note) VALUES (?, ?, NULL, '初始本金')",
                        (ts_ms, eq0),
                    )

                # 1. 先管理已有模拟持仓（止损 / 到期平仓）
                open_trades = self._manage_open_trades(db, books, ts_ms)
                open_syms = {t["symbol"] for t in open_trades}

                # 2. 筛选观察池
                watch_rows: list[tuple] = []
                trigger_candidates: list[tuple[PremiumTicker, BookTop | None, float | None, int]] = []
                qualified_count = 0
                urgent = bool(open_trades)

                for tk in tickers:
                    is_neg = tk.funding_rate <= self.cfg.watch_neg_fr
                    is_pos = tk.funding_rate >= self.cfg.watch_pos_fr
                    if not (is_neg or is_pos or tk.symbol in open_syms):
                        continue

                    countdown_sec = max(0, (tk.next_funding_time_ms - ts_ms) // 1000)
                    book = books.get(tk.symbol)
                    vol_30m: float | None = None

                    # 对较极端负费率或临近结算的观察币补充 30m 成交额
                    if is_neg and (tk.funding_rate <= -0.0050 or countdown_sec <= 1200):
                        vol_30m = self._get_vol_30m(tk.symbol, ts_ms)

                    if tk.symbol in open_syms:
                        status = "OPEN"
                    elif is_neg and tk.funding_rate <= self.cfg.trigger_neg_fr:
                        if vol_30m is not None and vol_30m >= self.cfg.min_vol_30m_usdt:
                            status = "QUALIFIED"
                            qualified_count += 1
                        else:
                            status = "LOW_LIQ"
                        trigger_candidates.append((tk, book, vol_30m, countdown_sec))
                        if countdown_sec <= 120:
                            urgent = True
                    else:
                        status = "WATCHING"
                        if is_neg and tk.funding_rate <= -0.0100 and countdown_sec <= 90:
                            urgent = True

                    watch_rows.append(
                        (
                            tk.symbol,
                            "NEG" if tk.funding_rate < 0 else "POS",
                            tk.funding_rate,
                            tk.next_funding_time_ms,
                            countdown_sec,
                            tk.mark_price,
                            tk.index_price,
                            tk.basis_pct,
                            book.bid_price if book else None,
                            book.ask_price if book else None,
                            book.spread_pct if book else None,
                            vol_30m,
                            status,
                            ts_ms,
                        )
                    )

                # 3. 检查是否触发新的模拟开空
                opened_syms = self._maybe_open_trades(db, trigger_candidates, open_trades, ts_ms)
                if opened_syms != open_syms:
                    # 同步刚开仓标的的状态标签为 OPEN
                    watch_rows = [
                        (*r[:12], "OPEN" if r[0] in opened_syms else r[12], r[13])
                        for r in watch_rows
                    ]
                    urgent = True

                replace_watchlist(db, watch_rows)
                set_state(db, "last_scan_ms", str(ts_ms))
                set_state(db, "total_symbols_scanned", str(len(tickers)))
                set_state(db, "watch_count", str(len(watch_rows)))
                set_state(db, "qualified_count", str(qualified_count))
                set_state(db, "open_count", str(len(opened_syms)))
                set_state(db, "worker_pid", str(os.getpid()))
                set_state(db, "data_source", data_source)
                set_state(db, "last_error", "")

        return {
            "ts_ms": ts_ms,
            "total_scanned": len(tickers),
            "watch_count": len(watch_rows),
            "qualified_count": qualified_count,
            "open_count": len(opened_syms),
            "urgent": urgent,
        }

    def run_forever(self) -> None:
        if self.ws_feed is None:
            self.ws_feed = AllMarketWsFeed()
        self.ws_feed.start()

        with closing(open_db(self.db_path)) as db:
            with db:
                add_log(
                    db,
                    now_ms_utc(),
                    "INFO",
                    (
                        f"监听守护进程启动 (PID={os.getpid()}，WebSocket 全市场实时推流) | "
                        f"观察阈值={self.cfg.watch_neg_fr*100:.2f}% | "
                        f"模拟开空阈值={self.cfg.trigger_neg_fr*100:.2f}% | 流动性门槛={self.cfg.min_vol_30m_usdt/1e6:.1f}M U"
                    ),
                )
        # 等待 WebSocket 拿到首帧（最多 6 秒），避免刚启动就走 REST
        for _ in range(12):
            ws_t, _ = self.ws_feed.snapshot()
            if ws_t is not None:
                break
            time.sleep(0.5)

        while True:
            urgent = False
            try:
                res = self.run_once()
                urgent = bool(res["urgent"])
            except Exception as exc:
                ts_ms = now_ms_utc()
                with closing(open_db(self.db_path)) as db:
                    with db:
                        set_state(db, "last_error", str(exc)[:300])
                        add_log(db, ts_ms, "WARN", f"扫描异常: {exc}")
            # 常规每 10 秒刷一次（临近结算或有持仓时每 2 秒，盘口直读 WS 零 REST 压力）
            sleep_sec = self.cfg.fast_poll_sec if urgent else 10
            time.sleep(sleep_sec)
