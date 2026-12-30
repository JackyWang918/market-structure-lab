"""现货 1D 水位分档价值维持执行引擎与轻量每日守护进程。"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, ROUND_UP
import logging
from pathlib import Path
import time
from typing import Any, Callable
from uuid import uuid4

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows 兼容回退
    fcntl = None  # type: ignore[assignment]

from .config import CoinConfig, DISPLAY_ZONE, MANAGED_COINS, RuntimeConfig
from .exchange import BinanceSpotClient
from .notify import send_wecom
from .storage import StateStore
from .strategy import (
    apply_fill,
    cents,
    compute_next_trigger,
    compute_sell_ratio,
    dec,
    initialize,
    mark_quantity,
    metrics,
    plan,
    waterline,
)

LOGGER = logging.getLogger(__name__)

TERMINAL_ORDER_STATUSES = ("FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH")
EXPLICIT_REJECT_CODES = (-1013, -1100, -1101, -1102, -1111, -1121, -1130)


@dataclass(frozen=True)
class CoinRunResult:
    account: str
    coin: str
    status: str  # filled / pending_wait / hold / dry_run / cash_gap_wait / rejected / skipped / error
    detail: str = ""


@contextmanager
def _exclusive_file_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as fp:
        if fcntl is not None:
            try:
                fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(fp, fcntl.LOCK_UN)
        else:
            yield True


class SpotVhbEngine:
    """水位分档价值维持实盘适配器（幂等下单、事务记账、资金账户按需划转）。"""

    def __init__(
        self,
        cfg: RuntimeConfig,
        *,
        store: StateStore | None = None,
        client: Any = None,
        notify_fn: Callable[[str, str, str], None] | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store or StateStore(cfg.db_path)
        self.client = client or BinanceSpotClient.from_config(cfg)
        self._notify_fn = notify_fn
        self._clock_fn = clock_fn or time.time
        self.balances: dict[str, Decimal] = {}
        self._managed_coins = set(MANAGED_COINS) | {c.coin.upper() for c in cfg.coins}

    def notify(self, account: str, coin: str, text: str) -> None:
        print(f"[{coin}] {text}")
        if self._notify_fn is not None:
            self._notify_fn(account, coin, text)
            return
        if not self.cfg.wecom_webhook_url:
            return
        # 通知失败绝不中断结算流程，也不在日志中打印异常字符串（防泄露 Webhook key）
        try:
            ok = send_wecom(
                self.cfg.wecom_webhook_url,
                account,
                coin,
                text,
                mode=self.cfg.mode,
            )
            if not ok:
                print(f"[{coin}] 企业微信推送未确认成功；消息已记录到策略日志。")
        except Exception as exc:
            print(f"[{coin}] 企业微信推送异常 ({type(exc).__name__})；消息已记录到策略日志。")

    def _asset_amount(self, value: Decimal) -> Decimal:
        return value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)

    def try_transfer_funding_usdt(
        self,
        required_usdt: Decimal,
        *,
        only_required: bool = True,
    ) -> tuple[bool, str]:
        try:
            if required_usdt <= 0:
                return False, "当前现货账户 USDT 已足够"

            funding_balance = self.client.get_funding_asset_balance("USDT")
            if not funding_balance:
                return False, "查询资金账户 USDT 失败"

            funding_free = self._asset_amount(dec(funding_balance.get("free", 0)))
            needed = dec(required_usdt).quantize(Decimal("0.00000001"), rounding=ROUND_UP)
            if funding_free < needed:
                return False, f"资金账户 USDT 不足，余额={funding_free}U"

            transfer_amount = needed if only_required else funding_free
            transfer_res = self.client.user_universal_transfer(
                asset="USDT",
                amount=str(transfer_amount),
                transfer_type="FUNDING_MAIN",
            )
            if not isinstance(transfer_res, dict) or not transfer_res.get("tranId"):
                code = transfer_res.get("code", "未知") if isinstance(transfer_res, dict) else "未收到确认"
                return False, f"资金账户转现货失败，code={code}；请检查划转权限和日志"

            self.balances["USDT"] = self.balances.get("USDT", Decimal("0")) + transfer_amount
            LOGGER.info(
                "账户 %s 已将资金账户 %s USDT 转入现货账户, tranId=%s",
                self.cfg.account,
                transfer_amount,
                transfer_res.get("tranId"),
            )
            return True, f"已从资金账户转入 {transfer_amount}U"
        except Exception as exc:
            return False, f"资金账户转现货异常 ({type(exc).__name__})；请检查网络、划转权限和日志"

    def extract_fees(self, coin: str, order: dict[str, Any]) -> tuple[Decimal, Decimal, Decimal]:
        fills = order.get("fills")
        if not isinstance(fills, list) or not fills:
            fills = self.client.get_order_trades(f"{coin}USDT", order["orderId"])
        if not isinstance(fills, list) or not fills or len(fills) >= 1000:
            raise ValueError("成交明细未完整返回，保留待核对订单，暂不继续下单")
        if abs(sum((dec(f.get("qty", 0)) for f in fills), Decimal(0)) - dec(order["executedQty"])) > Decimal("0.00000001"):
            raise ValueError("成交明细数量与订单不一致，等待核对")

        base_fee = quote_fee = other_fee = Decimal(0)
        conversions: list[dict[str, Any]] = []
        for fill in fills:
            if "commission" not in fill or "commissionAsset" not in fill:
                raise ValueError("成交明细缺少手续费")
            fee = dec(fill["commission"])
            if fee <= 0:
                continue
            asset = str(fill["commissionAsset"]).upper()
            if asset == coin:
                base_fee += fee
            elif asset == "USDT":
                quote_fee += fee
            elif asset in self._managed_coins:
                # 托管币种（ETH/SOL/BNB）本身按实时钱包余额记账，避免重复扣费
                continue
            else:
                timestamp = int(fill.get("time", order.get("transactTime", order.get("time", 0))))
                if timestamp <= 0:
                    raise ValueError("第三币种手续费缺少成交时间")
                minute = timestamp // 60_000 * 60_000
                candles = self.client.get_klines(
                    f"{asset}USDT",
                    interval="1m",
                    start_time=minute,
                    limit=1,
                )
                if not isinstance(candles, list) or not candles or int(candles[0][0]) != minute:
                    raise ValueError("无法折算第三币种手续费，等待核对")
                rate = dec(candles[0][4])
                other_fee += fee * rate
                conversions.append(
                    {
                        "asset": asset,
                        "commission": str(fee),
                        "minute": minute,
                        "usdtRate": str(rate),
                        "method": "1m candle close proxy",
                    }
                )
        order["feeConversions"] = conversions
        return base_fee, quote_fee, other_fee

    def settle(
        self,
        account: str,
        coin_cfg: CoinConfig,
        pending: dict[str, Any],
        order: dict[str, Any] | None,
    ) -> bool:
        coin = coin_cfg.coin
        if not isinstance(order, dict) or "orderId" not in order:
            return False
        if order.get("status") not in TERMINAL_ORDER_STATUSES:
            return False
        if order.get("symbol") not in (None, coin_cfg.symbol) or order.get("side") not in (None, pending["side"]):
            raise ValueError("订单交易对或方向不匹配")
        if order.get("clientOrderId") not in (None, pending["clientOrderId"]):
            raise ValueError("订单 clientOrderId 不匹配")

        state = self.store.read(account, coin)
        if state is None:
            raise ValueError(f"缺少 {account}/{coin} 持仓状态，无法核对订单")
        if dec(order.get("executedQty", 0)) > 0:
            fees = self.extract_fees(coin, order)
            state = apply_fill(state, pending, order, *fees)
        else:
            state["lastSignal"] = pending["signal"]

        for asset in (coin, "USDT"):
            refreshed = self.client.get_asset_balance(asset)
            if isinstance(refreshed, dict):
                self.balances[asset] = dec(refreshed.get("free", 0))
                if asset == coin:
                    total_qty = dec(refreshed.get("free", 0)) + dec(refreshed.get("locked", 0))
                    state = mark_quantity(state, total_qty)

        if self.store.finish(account, coin, state, order, pending):
            m = metrics(state, pending["price"])
            outcome = (
                "订单已核对"
                if dec(order.get("executedQty", 0)) > 0
                else "订单已终止，未成交；本轮不重下"
            )
            self.notify(
                account,
                coin,
                f"{outcome}: {pending['side']} / {order['status']}\n"
                f"成交数量: {order.get('executedQty', 0)}\n"
                f"永久维持目标: {dec(state['target']):.2f}U\n"
                f"剩余持仓成本: {dec(state['costBasis']):.2f}U\n"
                f"水位线: {dec(pending['waterline']):.4f}U\n"
                f"累计已兑现收益（含持仓减少损失）: {m['realized']:.2f}U\n"
                f"已加入目标的利润: {dec(state['profitAllocated']):.2f}U\n"
                f"累计本金: {m['capital']:.2f}U\n"
                f"资产总盈亏（含外部转入转出）: {m['profit']:+.2f}U / {m['returnPct']:+.2f}%",
            )
        return True

    def run_coin(self, account: str, coin_cfg: CoinConfig) -> CoinRunResult:
        coin = coin_cfg.coin
        dry_run = self.cfg.coin_is_dry_run(coin_cfg)

        pending = self.store.read(account, coin, "pending")
        if pending:
            order = self.client.get_order(coin_cfg.symbol, client_order_id=pending["clientOrderId"])
            if not self.settle(account, coin_cfg, pending, order):
                self.notify(account, coin, "原订单结果尚未确认；本轮只核对原订单，不重复提交。")
                return CoinRunResult(account, coin, "pending_wait", "原订单尚未终态")
            return CoinRunResult(account, coin, "filled", "原待核对订单已结算")

        days = int(coin_cfg.waterline_days)
        if not 2 <= days <= 998:
            raise ValueError("waterlineDays 必须介于 2 和 998")

        klines = self.client.get_klines(coin_cfg.symbol, interval="1d", limit=days + 2)
        if not klines:
            raise ValueError("获取日线失败")

        now_ms = int(self._clock_fn() * 1000)
        line, history = waterline(klines, days, now_ms)
        if now_ms - int(history[-1][6]) > 86_400_000:
            raise ValueError("日线历史过期，本轮不下单")

        price = dec(klines[-1][4])
        balance = self.client.get_asset_balance(coin)
        cash_balance = self.client.get_asset_balance("USDT")
        if not isinstance(balance, dict) or not isinstance(cash_balance, dict):
            raise ValueError("无法复核实时余额")
        if dec(balance.get("locked", 0)) > 0:
            self.notify(account, coin, "存在锁定持仓/其他挂单，本轮等待解除后再记账或交易。")
            return CoinRunResult(account, coin, "skipped", "存在锁定持仓")

        quantity = dec(balance.get("free", 0))
        wallet_cash = dec(cash_balance.get("free", 0))
        self.balances[coin] = quantity
        self.balances["USDT"] = wallet_cash

        state = self.store.read(account, coin)
        if state is None:
            state = initialize(quantity, price, coin_cfg.maintain_val, now_ms)
            if not dry_run:
                self.store.save(account, coin, state, "opening_mark")
            self.notify(
                account,
                coin,
                f"以当前为起点建账: {quantity} {coin} × {price}U\n"
                f"起始本金: {dec(state['totalContributed']):.2f}U；历史利润归零。\n"
                f"维持目标: {dec(state['target']):.2f}U；利润再投入比例: {coin_cfg.reinvestment_rate * 100:.0f}%",
            )

        changed_quantity = quantity != dec(state["quantity"])
        state = mark_quantity(state, quantity)
        if changed_quantity and not dry_run:
            self.store.save(account, coin, state, "wallet_quantity_mark")

        account_cash = self.store.account_cash(account)
        cash_gap = account_cash - wallet_cash
        target = dec(state["target"])
        deviation_pct = (quantity * price - target) / target
        reversal = dec(history[-2][4]) > dec(history[-2][1]) and dec(history[-1][4]) < dec(history[-1][1])
        ratio = compute_sell_ratio(coin_cfg, deviation_pct, reversal)

        planned_state, proposal = plan(
            state,
            coin_cfg,
            price,
            line,
            history[-2],
            history[-1],
            wallet_cash,
            ratio,
        )

        fee_buffer = Decimal(0)
        if not dry_run and proposal is not None and proposal["side"] == "BUY":
            fee_buffer = dec(coin_cfg.quote_fee_buffer_rate)
            if not 0 <= fee_buffer < 1:
                raise ValueError("quoteFeeBufferRate 必须介于 0 和 1")

        if cash_gap > Decimal("0.01"):
            base_gap = cents(target - quantity * price)
            minimum = dec(coin_cfg.min_trade_usdt)
            if dry_run or proposal is None or proposal["side"] != "BUY" or base_gap <= minimum:
                self.notify(account, coin, f"现货 USDT 比策略现金账面少 {cash_gap:.2f}U，本轮等待资金账目核对。")
                return CoinRunResult(account, coin, "cash_gap_wait", f"cash_gap={cash_gap:.2f}U")

            _, reason = self.try_transfer_funding_usdt(cash_gap, only_required=True)
            refreshed = self.client.get_asset_balance("USDT")
            if not isinstance(refreshed, dict) or "free" not in refreshed:
                self.notify(account, coin, "买入暂停：补齐账面现金后无法复核现货 USDT 余额。")
                return CoinRunResult(account, coin, "cash_gap_wait", "补齐后无法复核USDT余额")
            wallet_cash = dec(refreshed["free"])
            self.balances["USDT"] = wallet_cash
            if account_cash > wallet_cash + Decimal("0.01"):
                self.notify(
                    account,
                    coin,
                    f"买入暂停：现货 USDT 仍比策略现金账面少 {account_cash - wallet_cash:.2f}U。\n"
                    f"划转结果: {reason}",
                )
                return CoinRunResult(account, coin, "cash_gap_wait", f"补齐失败: {reason}")
            print(f"[{coin}] 已重新核对现货 USDT，策略现金差额已补齐。划转结果: {reason}")
            planned_state, proposal = plan(
                state,
                coin_cfg,
                price,
                line,
                history[-2],
                history[-1],
                wallet_cash,
                ratio,
            )

        state = planned_state
        if not dry_run:
            self.store.save(account, coin, state)

        if proposal is None:
            m = metrics(state, price)
            self.notify(
                account,
                coin,
                f"等待交易条件：价格 {price}U，水位线 {line:.4f}U，永久目标 {dec(state['target']):.2f}U。\n"
                f"实际持仓: {quantity} {coin} / 市值 {quantity * price:.2f}U\n"
                f"已兑现收益（含持仓减少损失） {m['realized']:.2f}U，已加入目标 {dec(state['profitAllocated']):.2f}U。\n"
                f"资产总盈亏（含外部转入转出）: {m['profit']:+.2f}U / {m['returnPct']:+.2f}%",
            )
            return CoinRunResult(account, coin, "hold", "未触发交易条件")

        if dry_run:
            self.notify(
                account,
                coin,
                f"模拟计划（未下单、未提高目标）：{proposal['side']} {proposal['amount']}U；"
                f"目标 {proposal['oldTarget']} → {proposal['newTarget']}U。",
            )
            return CoinRunResult(account, coin, "dry_run", f"{proposal['side']} {proposal['amount']}U")

        reserve = dec(coin_cfg.min_usdt_reserve)
        if proposal["side"] == "BUY":
            reserve = max(reserve, account_cash - dec(state["cash"]))
            required = dec(proposal["amount"]) * (1 + fee_buffer) + reserve - wallet_cash
            planned_amount = dec(proposal["amount"])
            transfer_reason = "现货余额已足够，无需划转"
            if required > 0:
                transferred, transfer_reason = self.try_transfer_funding_usdt(required, only_required=True)
                transfer_reason = ("成功：" if transferred else "失败：") + transfer_reason
                refreshed = self.client.get_asset_balance("USDT")
                if not isinstance(refreshed, dict):
                    self.notify(
                        account,
                        coin,
                        "买入暂停：划转后无法复核现货 USDT 余额；未提交订单、未提高目标，请检查账户及策略日志。",
                    )
                    raise ValueError("补仓前现金余额复核失败")
                wallet_cash = dec(refreshed.get("free", 0))
                self.balances["USDT"] = wallet_cash
                if account_cash > wallet_cash + Decimal("0.01"):
                    self.notify(account, coin, "买入暂停：划转后现货 USDT 低于策略现金账面。")
                    return CoinRunResult(account, coin, "cash_gap_wait", "划转后低于账面现金")

            available = max(Decimal(0), wallet_cash - reserve) / (1 + fee_buffer)
            if available < dec(proposal["amount"]):
                # 资金不足时仅补原目标，绝不推进阶段或提高永久目标
                proposal["increment"] = "0"
                proposal["newTarget"] = proposal["oldTarget"]
                proposal["stage"] = proposal["cycleId"] = None
                base_gap = max(Decimal(0), dec(state["target"]) - quantity * price)
                proposal["amount"] = str(min(base_gap, available).quantize(Decimal("0.01"), rounding=ROUND_DOWN))
                will_buy = dec(proposal["amount"]) > dec(coin_cfg.min_trade_usdt)
                self.notify(
                    account,
                    coin,
                    f"买入资金不足：计划买入 {planned_amount:.2f}U\n"
                    f"现货余额: {wallet_cash:.2f}U；保留额: {reserve:.2f}U\n"
                    f"可用于买入（扣费用余量）: {available:.2f}U\n"
                    f"划转结果: {transfer_reason}\n"
                    + (
                        f"本轮缩减为 {dec(proposal['amount']):.2f}U，仅补原目标；是否成交以后续订单通知为准。"
                        if will_buy
                        else "本轮不提交买单：可用金额不足或原目标补仓额未超过最小交易额。"
                    )
                    + "\n永久维持目标不提高；请检查资金账户余额、划转权限及现货余额。",
                )
            if dec(proposal["amount"]) <= dec(coin_cfg.min_trade_usdt):
                return CoinRunResult(account, coin, "skipped", "可用买单金额未超最小交易额")
        else:
            minimum, maximum, step = self.client.get_lot_size_rules(coin_cfg.symbol)
            if None in (minimum, maximum, step):
                raise ValueError("卖出前无法确认数量规则")
            max_sellable = max(Decimal(0), quantity - dec(coin_cfg.min_hold_quantity))
            requested = min(max_sellable, dec(proposal["amount"]) / price)
            sell_qty = (requested / dec(step)).to_integral_value(rounding=ROUND_DOWN) * dec(step)
            if (
                sell_qty < dec(minimum)
                or sell_qty > dec(maximum)
                or sell_qty * price <= dec(coin_cfg.min_trade_usdt)
            ):
                return CoinRunResult(account, coin, "skipped", "卖出数量不满足交易规则或最小交易额")
            proposal["sellQuantity"] = str(sell_qty)

        proposal["clientOrderId"] = "vhb-" + uuid4().hex[:28]
        self.store.prepare(account, coin, proposal)

        if proposal["side"] == "BUY":
            order = self.client.market_buy(
                quote_order_qty=proposal["amount"],
                symbol=coin_cfg.symbol,
                client_order_id=proposal["clientOrderId"],
            )
        else:
            order = self.client.market_sell(
                quantity=proposal["sellQuantity"],
                symbol=coin_cfg.symbol,
                client_order_id=proposal["clientOrderId"],
            )

        insufficient = (
            isinstance(order, dict)
            and order.get("code") == -2010
            and "insufficient balance" in str(order.get("msg", "")).lower()
        )
        if insufficient or (isinstance(order, dict) and order.get("code") in EXPLICIT_REJECT_CODES):
            self.store.reject(account, coin, proposal, order)
            reason = "可用余额不足" if insufficient else str(order.get("msg", order["code"]))
            self.notify(
                account,
                coin,
                f"{proposal['side']} 下单失败：交易所明确拒绝，code={order['code']}\n"
                f"原因: {reason}\n计划金额: {proposal['amount']}U\n"
                "该订单未成交；已清除本次待核对意图，不提高目标。下一日线信号再评估，不立即重下。",
            )
            return CoinRunResult(account, coin, "rejected", f"code={order['code']}")

        if not self.settle(account, coin_cfg, proposal, order):
            self.notify(account, coin, "下单结果待核对，订单意图已保存；后续查询原订单，暂不重下。")
            return CoinRunResult(account, coin, "pending_wait", "下单结果待核对")

        return CoinRunResult(account, coin, "filled", f"{proposal['side']} 已成交并入账")


def run_once(
    cfg: RuntimeConfig,
    *,
    coin_filter: str | None = None,
    engine: SpotVhbEngine | None = None,
) -> list[CoinRunResult]:
    """执行一轮全币种评估（带进程级排他文件锁，避免并发重复下单）。"""
    selected = cfg.coins
    if coin_filter:
        target_coin = coin_filter.strip().upper()
        selected = tuple(c for c in cfg.coins if c.coin == target_coin)
        if not selected:
            raise ValueError(f"未在配置中找到币种: {target_coin}")

    results: list[CoinRunResult] = []
    with _exclusive_file_lock(cfg.effective_lock_path) as acquired:
        if not acquired:
            print("已有现货价值维持策略进程运行，本轮跳过")
            return results

        runner = engine or SpotVhbEngine(cfg)
        print(
            f"===== spot_vhb_live run ({cfg.mode}) | account={cfg.account} | "
            f"coins={[c.coin for c in selected]} | {datetime.now(DISPLAY_ZONE).strftime('%Y-%m-%d %H:%M:%S')} ====="
        )
        for coin_cfg in selected:
            try:
                res = runner.run_coin(cfg.account, coin_cfg)
                results.append(res)
            except Exception as exc:
                LOGGER.exception("账户 %s 币种 %s 处理异常: %s", cfg.account, coin_cfg.coin, exc)
                runner.notify(
                    cfg.account,
                    coin_cfg.coin,
                    f"本轮策略处理异常 ({type(exc).__name__})，该币后续操作已停止。\n"
                    "若已提交订单，其结果可能尚未确认；保留待核对记录，下次查询原订单，不重复下单。\n"
                    "目标仅按已确认成交更新。请查看服务器策略日志，勿手动删除状态数据库。",
                )
                results.append(CoinRunResult(cfg.account, coin_cfg.coin, "error", type(exc).__name__))
    return results


def run_daemon(cfg: RuntimeConfig) -> None:
    """轻量常驻守护循环：每日北京时间 schedule_time（默认 08:03 = UTC 00:03）唤醒执行一次。"""
    LOGGER.info(
        "spot_vhb_live 守护进程已启动 | mode=%s | account=%s | coins=%s | 每日=%s (Asia/Shanghai) | db=%s",
        cfg.mode,
        cfg.account,
        ",".join(f"{c.coin}:{c.maintain_val}" for c in cfg.coins),
        cfg.schedule_time,
        cfg.db_path,
    )
    while True:
        now_bj = datetime.now(DISPLAY_ZONE)
        next_dt = compute_next_trigger(cfg.schedule_time, now_bj)
        wait_sec = max(1.0, (next_dt - now_bj).total_seconds())
        LOGGER.info(
            "下次触发: %s (Asia/Shanghai)，休眠 %.0f 秒...",
            next_dt.strftime("%Y-%m-%d %H:%M:%S"),
            wait_sec,
        )
        while True:
            remaining = (next_dt - datetime.now(DISPLAY_ZONE)).total_seconds()
            if remaining <= 0:
                break
            time.sleep(min(remaining, 30.0))

        try:
            outcomes = run_once(cfg)
            summary = ", ".join(f"{r.coin}:{r.status}" for r in outcomes) or "skipped(locked)"
            LOGGER.info("本轮执行完成: %s", summary)
        except Exception as exc:
            LOGGER.exception("本轮调度异常: %s", exc)
        time.sleep(2.0)
