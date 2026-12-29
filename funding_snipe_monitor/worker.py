"""极端资金费率后台监听与模拟/实盘执行引擎。"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import os
from pathlib import Path
import time

from .config import DB_PATH, MonitorConfig, load_config
from .exchange import FundingLiveExchange, LiveExchangeError
from .market import BinancePublicClient, BookTop, MarketApiError, PremiumTicker
from .notify import notify_close, notify_error, notify_open, notify_startup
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
        live_exchange: FundingLiveExchange | None = None,
    ) -> None:
        self.cfg = cfg or load_config()
        self.client = client or BinancePublicClient()
        self.db_path = db_path
        self.ws_feed = ws_feed
        self.live_exchange = live_exchange
        if self.cfg.is_live and self.live_exchange is None:
            self.live_exchange = FundingLiveExchange(
                self.cfg.binance_api_key,
                self.cfg.binance_api_secret,
                leverage=self.cfg.live_leverage,
                margin_type=self.cfg.live_margin_type,
            )
        self._vol_cache: dict[str, tuple[int, float]] = {}  # sym -> (ts_ms, vol_30m)
        self._logged_skips: set[tuple[str, int]] = set()

    def _get_vol_30m(self, sym: str, now_ms: int, force: bool = False) -> float | None:
        cached = self._vol_cache.get(sym)
        if not force and cached and (now_ms - cached[0]) < 180_000:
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
        sym = trade["symbol"]
        side = str(trade.get("side") or "SHORT").upper()
        is_long = side == "LONG"
        is_pos_dryrun = trade.get("mode") == "POS_DRY_RUN"
        entry_price = float(trade["entry_price"])
        notional = float(trade["notional_usdt"])
        qty = float(trade["qty"])
        settle_ms = int(trade["settlement_time_ms"])
        # 双重保险：只有主线 SHORT 且 mode == LIVE 才允许调用实盘交易所接口
        trade_is_live = (trade.get("mode") == "LIVE") and (not is_long) and (self.live_exchange is not None)
        close_order_id = ""
        wallet_after: float | None = None

        if trade_is_live:
            assert self.live_exchange is not None
            tag = f"{sym}_{settle_ms // 60000}"
            try:
                res = self.live_exchange.close_short_market(
                    symbol=sym,
                    qty=qty,
                    sl_algo_id=trade.get("sl_algo_id"),
                    client_tag=tag,
                    fallback_price=exit_price,
                )
                if res["already_closed_by_sl"]:
                    exit_reason = "STOP_LOSS_5%(EXCH)"
                    exit_price = float(trade["sl_price"])
                else:
                    exit_price = float(res["fill_price"])
                    close_order_id = str(res["order_id"])
            except LiveExchangeError as exc:
                add_log(db, now_ms, "WARN", f"[LIVE] 平空 {sym} 失败: {exc}", symbol=sym)
                notify_error(self.cfg, now_ms, sym, f"平空失败，请人工核对持仓: {exc}")
                return

        # 若在结算前就已经触发止损，则未经历资费结算，资费支出为 0
        if now_ms < settle_ms:
            settled_fr = 0.0
        else:
            if actual_fr is None:
                try:
                    actual_fr = self.client.fetch_settled_funding_rate(sym, settle_ms)
                except MarketApiError:
                    actual_fr = None
            settled_fr = float(actual_fr) if actual_fr is not None else float(trade["trigger_fr"])

        if is_long:
            price_pnl = (exit_price - entry_price) * qty
            # 正费率时多头付费（settled_fr > 0 => funding_pnl < 0）
            funding_pnl = (-notional * settled_fr) if now_ms >= settle_ms else 0.0
            adverse = max(float(trade["max_adverse_pct"]), (entry_price - exit_price) / entry_price)
        else:
            price_pnl = (entry_price - exit_price) * qty
            funding_pnl = (notional * settled_fr) if now_ms >= settle_ms else 0.0
            adverse = max(float(trade["max_adverse_pct"]), (exit_price - entry_price) / entry_price)

        fee = notional * (self.cfg.taker_fee_rate * 2.0)
        net_pnl = price_pnl + funding_pnl - fee
        net_ret = net_pnl / notional if notional > 0 else 0.0

        equity_after: float | None = None
        if not is_pos_dryrun:
            if trade_is_live and self.live_exchange is not None:
                try:
                    wallet_after = self.live_exchange.read_usdt_balance()["wallet"]
                except LiveExchangeError:
                    wallet_after = None

            equity_after = (
                wallet_after
                if wallet_after is not None
                else (get_equity(db, self.cfg.initial_equity_usdt) + net_pnl)
            )
            set_state(db, "equity_usdt", f"{equity_after:.6f}")

        db.execute(
            """
            UPDATE paper_trades
            SET actual_fr = ?, last_price = ?, max_adverse_pct = ?,
                exit_time_ms = ?, exit_price = ?, exit_reason = ?,
                close_order_id = ?,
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
                close_order_id or None,
                price_pnl,
                funding_pnl,
                fee,
                net_pnl,
                net_ret,
                equity_after,
                trade["id"],
            ),
        )
        if not is_pos_dryrun and equity_after is not None:
            db.execute(
                "INSERT OR REPLACE INTO equity_curve (ts_ms, equity_usdt, trade_id, note) VALUES (?, ?, ?, ?)",
                (now_ms, equity_after, trade["id"], f"{sym} {exit_reason} {net_pnl:+.2f}U"),
            )
        if is_pos_dryrun:
            mode_tag = "[POS_DRY_RUN] 模拟平多"
            eq_suffix = " (独立模拟)"
        else:
            mode_tag = "实盘平空" if trade_is_live else "模拟平空"
            eq_suffix = f" | 净值={equity_after:.2f}U" if equity_after is not None else ""
        add_log(
            db,
            now_ms,
            "CLOSE",
            (
                f"{mode_tag} {sym} [{exit_reason}] | 进={entry_price:.6g} 出={exit_price:.6g} | "
                f"价格PnL={price_pnl:+.2f}U 资费={funding_pnl:+.2f}U 费=-{fee:.2f}U | "
                f"净利={net_pnl:+.2f}U ({net_ret*100:+.2f}%){eq_suffix}"
            ),
            symbol=sym,
        )
        if trade_is_live:
            notify_close(
                self.cfg,
                ts_ms=now_ms,
                symbol=sym,
                exit_reason=exit_reason,
                entry_price=entry_price,
                exit_price=exit_price,
                settled_fr=settled_fr,
                price_pnl=price_pnl,
                funding_pnl=funding_pnl,
                fee=fee,
                net_pnl=net_pnl,
                net_ret=net_ret,
                wallet_usdt=wallet_after,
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

            side = str(tr.get("side") or "SHORT").upper()
            is_long = side == "LONG"
            entry_price = float(tr["entry_price"])
            sl_price = float(tr["sl_price"])
            settle_ms = int(tr["settlement_time_ms"])

            if is_long:
                mark_exit = book.bid_price
                adverse = max(float(tr["max_adverse_pct"]), (entry_price - mark_exit) / entry_price)
                sl_hit = mark_exit <= sl_price
            else:
                mark_exit = book.ask_price
                adverse = max(float(tr["max_adverse_pct"]), (mark_exit - entry_price) / entry_price)
                sl_hit = mark_exit >= sl_price

            if sl_hit:
                self._close_trade(db, tr, exit_price=mark_exit, exit_reason="STOP_LOSS_5%", now_ms=now_ms)
                continue

            if now_ms >= settle_ms + self.cfg.hold_after_settle_sec * 1000:
                self._close_trade(db, tr, exit_price=mark_exit, exit_reason="TIME_5M", now_ms=now_ms)
                continue

            db.execute(
                "UPDATE paper_trades SET last_price = ?, max_adverse_pct = ? WHERE id = ?",
                (mark_exit, adverse, tr["id"]),
            )
            tr["last_price"] = mark_exit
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
        opened_syms: set[str] = {
            t["symbol"] for t in open_trades if t.get("mode") != "POS_DRY_RUN"
        }
        candidates.sort(key=lambda x: x[0].funding_rate)

        for ticker, book, vol_30m, countdown_sec in candidates:
            sym = ticker.symbol
            settle_ms = ticker.next_funding_time_ms
            if sym in self.cfg.blacklist_symbols:
                continue
            if not (self.cfg.entry_window_min_sec <= countdown_sec <= self.cfg.entry_window_max_sec):
                continue
            if ticker.funding_rate > self.cfg.trigger_neg_fr:
                continue

            exists = db.execute(
                "SELECT 1 FROM paper_trades WHERE symbol = ? AND settlement_time_ms = ?",
                (sym, settle_ms),
            ).fetchone()
            if exists:
                continue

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

            ref_bid1 = book.bid_price
            open_order_id = ""
            sl_algo_id: str | None = None
            entry_slippage_bps = 0.0
            avail_usdt: float | None = None

            if self.cfg.is_live:
                assert self.live_exchange is not None
                try:
                    bal = self.live_exchange.read_usdt_balance()
                    avail_usdt = bal["available"]
                except LiveExchangeError as exc:
                    add_log(db, now_ms, "WARN", f"[LIVE] 查余额失败，跳过 {sym}: {exc}", symbol=sym)
                    continue

                if avail_usdt < self.cfg.live_min_avail_usdt:
                    key = (sym, settle_ms)
                    if key not in self._logged_skips:
                        self._logged_skips.add(key)
                        add_log(
                            db,
                            now_ms,
                            "SKIP",
                            f"[LIVE] 跳过 {sym}：可用余额 {avail_usdt:.1f}U 低于主线安全留底线 {self.cfg.live_min_avail_usdt:.0f}U",
                            symbol=sym,
                        )
                    continue

                # 主账户持仓防撞保护：若该币种已有任意方向持仓（例如 H3b 实盘在持），跳过开仓且不改保证金/杠杆
                try:
                    has_pos = self.live_exchange.has_any_position(sym)
                except LiveExchangeError as exc:
                    add_log(db, now_ms, "WARN", f"[LIVE] 查持仓防撞失败，保守跳过 {sym}: {exc}", symbol=sym)
                    continue
                if has_pos:
                    key = (sym, settle_ms)
                    if key not in self._logged_skips:
                        self._logged_skips.add(key)
                        add_log(
                            db,
                            now_ms,
                            "SKIP",
                            f"[LIVE] 跳过 {sym}：主账户已存在该币种持仓，防与其他实盘策略撞仓",
                            symbol=sym,
                        )
                    continue

                target_notional = min(self.cfg.live_notional_usdt, self.cfg.live_max_notional_usdt)
                tag = f"{sym}_{settle_ms // 60000}"
                try:
                    fill = self.live_exchange.open_short_with_stop(
                        symbol=sym,
                        notional_usdt=target_notional,
                        ref_price=ref_bid1,
                        stop_loss_pct=self.cfg.stop_loss_pct,
                        client_tag=tag,
                    )
                except LiveExchangeError as exc:
                    add_log(db, now_ms, "WARN", f"[LIVE] 开空 {sym} 失败: {exc}", symbol=sym)
                    notify_error(self.cfg, now_ms, sym, f"开空下单失败: {exc}")
                    continue

                open_order_id = str(fill["order_id"])
                sl_algo_id = fill["sl_algo_id"]
                entry_price = float(fill["fill_price"])
                qty = float(fill["fill_qty"])
                notional = float(fill["notional_usdt"])
                sl_price = float(fill["sl_price"])
                entry_slippage_bps = ((ref_bid1 - entry_price) / ref_bid1 * 10000) if ref_bid1 > 0 else 0.0
                if fill.get("sl_error"):
                    add_log(db, now_ms, "WARN", f"[LIVE] {sym} 服务端止损挂单失败(改由本地2s兜底): {fill['sl_error']}", symbol=sym)
            else:
                equity = get_equity(db, self.cfg.initial_equity_usdt)
                if equity <= 0:
                    continue
                notional = equity * self.cfg.position_notional_ratio
                entry_price = ref_bid1
                qty = notional / entry_price
                sl_price = entry_price * (1.0 + self.cfg.stop_loss_pct)

            db.execute(
                """
                INSERT INTO paper_trades (
                    symbol, settlement_time_ms, trigger_fr, vol_30m_usdt,
                    entry_time_ms, entry_price, entry_mark, entry_spread_pct,
                    notional_usdt, qty, sl_price, last_price, max_adverse_pct, status,
                    mode, side, open_order_id, sl_algo_id, entry_slippage_bps
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'OPEN', ?, 'SHORT', ?, ?, ?)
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
                    self.cfg.mode,
                    open_order_id or None,
                    sl_algo_id,
                    entry_slippage_bps,
                ),
            )
            opened_syms.add(sym)
            mode_tag = "实盘开空" if self.cfg.is_live else "模拟开空"
            add_log(
                db,
                now_ms,
                "OPEN",
                (
                    f"{mode_tag} {sym} | 预测资费={ticker.funding_rate*100:.3f}% | 30m量={fresh_vol/1e6:.2f}M U | "
                    f"开仓价={entry_price:.6g} (参考买一 {ref_bid1:.6g} 滑点 {entry_slippage_bps:+.1f}bps) | "
                    f"名义={notional:.1f}U | 止损={sl_price:.6g}"
                ),
                symbol=sym,
            )
            if self.cfg.is_live:
                notify_open(
                    self.cfg,
                    ts_ms=now_ms,
                    symbol=sym,
                    trigger_fr=ticker.funding_rate,
                    vol_30m=fresh_vol,
                    bid1=ref_bid1,
                    fill_price=entry_price,
                    notional=notional,
                    sl_price=sl_price,
                    sl_algo_id=sl_algo_id,
                    avail_usdt=avail_usdt,
                )
        return opened_syms

    def _maybe_open_pos_dryrun_trades(
        self,
        db,
        candidates: list[tuple[PremiumTicker, BookTop | None, float | None, int]],
        open_trades: list[dict],
        now_ms: int,
    ) -> set[str]:
        """正费率镜像副策略（>= +0.75% 付费做多逼空）：严格仅 DRY_RUN 模拟记录，绝不调用实盘下单。"""
        opened_syms: set[str] = {
            t["symbol"] for t in open_trades if t.get("mode") == "POS_DRY_RUN"
        }
        if not self.cfg.enable_pos_dryrun:
            return opened_syms

        candidates.sort(key=lambda x: x[0].funding_rate, reverse=True)

        for ticker, book, vol_30m, countdown_sec in candidates:
            sym = ticker.symbol
            settle_ms = ticker.next_funding_time_ms
            if sym in self.cfg.blacklist_symbols:
                continue
            if not (self.cfg.entry_window_min_sec <= countdown_sec <= self.cfg.entry_window_max_sec):
                continue
            if ticker.funding_rate < self.cfg.trigger_pos_fr:
                continue

            exists = db.execute(
                "SELECT 1 FROM paper_trades WHERE symbol = ? AND settlement_time_ms = ?",
                (sym, settle_ms),
            ).fetchone()
            if exists:
                continue

            fresh_vol = self._get_vol_30m(sym, now_ms, force=True)
            if fresh_vol is None:
                fresh_vol = vol_30m or 0.0

            if fresh_vol < self.cfg.pos_min_vol_30m_usdt:
                key = (sym, settle_ms)
                if key not in self._logged_skips:
                    self._logged_skips.add(key)
                    add_log(
                        db,
                        now_ms,
                        "SKIP",
                        f"[POS_DRY_RUN] 跳过 {sym}：正资费 {ticker.funding_rate*100:+.3f}% 达标，但 30m 成交额仅 {fresh_vol/1e6:.2f}M U (< {self.cfg.pos_min_vol_30m_usdt/1e6:.1f}M U)",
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
                        f"[POS_DRY_RUN] 跳过 {sym}：正费率模拟并发已达上限 ({self.cfg.max_concurrent_positions})",
                        symbol=sym,
                    )
                continue

            if book is None or book.ask_price <= 0:
                try:
                    book = self.client.fetch_book_ticker(sym)
                except MarketApiError:
                    continue

            if book.ask_price <= 0:
                continue

            notional = self.cfg.pos_dryrun_notional_usdt
            if notional <= 0:
                continue
            entry_price = book.ask_price
            qty = notional / entry_price
            sl_price = entry_price * (1.0 - self.cfg.stop_loss_pct)

            db.execute(
                """
                INSERT INTO paper_trades (
                    symbol, settlement_time_ms, trigger_fr, vol_30m_usdt,
                    entry_time_ms, entry_price, entry_mark, entry_spread_pct,
                    notional_usdt, qty, sl_price, last_price, max_adverse_pct, status,
                    mode, side, open_order_id, sl_algo_id, entry_slippage_bps
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'OPEN', 'POS_DRY_RUN', 'LONG', NULL, NULL, 0.0)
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
                    book.bid_price,
                ),
            )
            opened_syms.add(sym)
            add_log(
                db,
                now_ms,
                "OPEN",
                (
                    f"[POS_DRY_RUN] 模拟开多 {sym} | 预测资费={ticker.funding_rate*100:+.3f}% | 30m量={fresh_vol/1e6:.2f}M U | "
                    f"开多价(卖一)={entry_price:.6g} | 名义={notional:.1f}U | 止损(-{self.cfg.stop_loss_pct*100:.0f}%)={sl_price:.6g}"
                ),
                symbol=sym,
            )
        return opened_syms

    def run_once(self, now_ms: int | None = None) -> dict:
        """执行一次完整的全市场扫描 + 观察池更新 + 仓位管理（盘口优先直读 WebSocket）。"""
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
                eq0 = get_equity(db, self.cfg.initial_equity_usdt)
                if db.execute("SELECT COUNT(*) FROM equity_curve").fetchone()[0] == 0:
                    db.execute(
                        "INSERT INTO equity_curve (ts_ms, equity_usdt, trade_id, note) VALUES (?, ?, NULL, '初始本金')",
                        (ts_ms, eq0),
                    )

                open_trades = self._manage_open_trades(db, books, ts_ms)
                open_syms = {t["symbol"] for t in open_trades}

                watch_rows: list[tuple] = []
                trigger_candidates: list[tuple[PremiumTicker, BookTop | None, float | None, int]] = []
                pos_trigger_candidates: list[tuple[PremiumTicker, BookTop | None, float | None, int]] = []
                qualified_count = 0
                urgent = bool(open_trades)
                vol_fetches_this_cycle = 0

                for tk in tickers:
                    is_neg = tk.funding_rate <= self.cfg.watch_neg_fr
                    is_pos = tk.funding_rate >= self.cfg.watch_pos_fr
                    if not (is_neg or is_pos or tk.symbol in open_syms):
                        continue

                    countdown_sec = max(0, (tk.next_funding_time_ms - ts_ms) // 1000)
                    book = books.get(tk.symbol)
                    vol_30m: float | None = None

                    need_neg_vol = is_neg and (tk.funding_rate <= -0.0050 or countdown_sec <= 1200)
                    need_pos_vol = is_pos and self.cfg.enable_pos_dryrun and (
                        tk.funding_rate >= 0.0050 or countdown_sec <= 1200
                    )
                    if need_neg_vol or need_pos_vol:
                        is_urgent_trigger = (
                            (is_neg and tk.funding_rate <= self.cfg.trigger_neg_fr)
                            or (is_pos and self.cfg.enable_pos_dryrun and tk.funding_rate >= self.cfg.trigger_pos_fr)
                        )
                        cached_v = self._vol_cache.get(tk.symbol)
                        if cached_v and (ts_ms - cached_v[0]) < 180_000:
                            vol_30m = cached_v[1]
                        elif vol_fetches_this_cycle < 2 or is_urgent_trigger:
                            vol_30m = self._get_vol_30m(tk.symbol, ts_ms)
                            vol_fetches_this_cycle += 1
                        elif cached_v:
                            vol_30m = cached_v[1]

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
                    elif is_pos and self.cfg.enable_pos_dryrun and tk.funding_rate >= self.cfg.trigger_pos_fr:
                        if vol_30m is not None and vol_30m >= self.cfg.pos_min_vol_30m_usdt:
                            status = "QUALIFIED"
                            qualified_count += 1
                        else:
                            status = "LOW_LIQ"
                        pos_trigger_candidates.append((tk, book, vol_30m, countdown_sec))
                        if countdown_sec <= 120:
                            urgent = True
                    else:
                        status = "WATCHING"
                        if is_neg and tk.funding_rate <= -0.0100 and countdown_sec <= 90:
                            urgent = True
                        elif is_pos and self.cfg.enable_pos_dryrun and tk.funding_rate >= 0.0050 and countdown_sec <= 90:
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

                opened_short_syms = self._maybe_open_trades(db, trigger_candidates, open_trades, ts_ms)
                opened_pos_syms = self._maybe_open_pos_dryrun_trades(db, pos_trigger_candidates, open_trades, ts_ms)
                opened_syms = opened_short_syms | opened_pos_syms
                if opened_syms != open_syms:
                    watch_rows = [
                        (*r[:12], "OPEN" if r[0] in opened_syms else r[12], r[13])
                        for r in watch_rows
                    ]
                    urgent = True

                replace_watchlist(db, watch_rows)
                set_state(db, "mode", self.cfg.mode)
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

        wallet_usdt: float | None = None
        if self.cfg.is_live and self.live_exchange is not None:
            try:
                bal = self.live_exchange.read_usdt_balance()
                wallet_usdt = bal["wallet"]
            except LiveExchangeError as exc:
                wallet_usdt = None
                with closing(open_db(self.db_path)) as db:
                    with db:
                        add_log(db, now_ms_utc(), "WARN", f"[LIVE] 启动读取余额失败: {exc}")

        ts0 = now_ms_utc()
        with closing(open_db(self.db_path)) as db:
            with db:
                if wallet_usdt is not None:
                    set_state(db, "equity_usdt", f"{wallet_usdt:.6f}")
                size_desc = (
                    f"固定 {self.cfg.live_notional_usdt:.0f}U / 逐仓{self.cfg.live_leverage}x / 留底{self.cfg.live_min_avail_usdt:.0f}U"
                    if self.cfg.is_live
                    else f"模拟 {self.cfg.position_notional_ratio:.1f}x"
                )
                pos_desc = (
                    f" | 正费率模拟: >=+{self.cfg.trigger_pos_fr*100:.2f}% & 量>={self.cfg.pos_min_vol_30m_usdt/1e6:.1f}M U ({self.cfg.pos_dryrun_notional_usdt:.0f}U DRY_RUN)"
                    if self.cfg.enable_pos_dryrun
                    else ""
                )
                add_log(
                    db,
                    ts0,
                    "INFO",
                    (
                        f"[{self.cfg.mode}] 守护进程启动 (PID={os.getpid()}) | 观察={self.cfg.watch_neg_fr*100:.2f}% | "
                        f"触发={self.cfg.trigger_neg_fr*100:.2f}% | 量>={self.cfg.min_vol_30m_usdt/1e6:.1f}M U | "
                        f"{size_desc} | 最多{self.cfg.max_concurrent_positions}笔{pos_desc}"
                    ),
                )

        if self.cfg.is_live:
            notify_startup(self.cfg, ts0, wallet_usdt=wallet_usdt)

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
            sleep_sec = self.cfg.fast_poll_sec if urgent else self.cfg.scan_interval_sec
            time.sleep(sleep_sec)
