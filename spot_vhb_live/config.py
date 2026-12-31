"""现货 1D 水位分档价值维持（spot_vhb_live）配置模块。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"

DATA_DIR = PACKAGE_DIR / "data"
DRY_RUN_DB_PATH = DATA_DIR / "spot_vhb_dryrun.sqlite3"
LIVE_DB_PATH = DATA_DIR / "spot_vhb_live.sqlite3"
RUNTIME_DIR = DATA_DIR / "runtime"

BINANCE_SPOT_URL = "https://api.binance.com"
DISPLAY_ZONE = ZoneInfo("Asia/Shanghai")

MANAGED_COINS: tuple[str, ...] = ("ETH", "SOL", "BNB")
DEFAULT_ACCOUNT = "honey"
DEFAULT_COINS_SPEC = "ETH:1800,SOL:1800"
DEFAULT_SCHEDULE_TIME = "08:03"  # 北京时间 08:03 = UTC 00:03（日线收盘后 3 分钟）

DEFAULT_WATERLINE_DAYS = 365
DEFAULT_REINVESTMENT_RATE = Decimal("0")
DEFAULT_ALLOW_SELL = False
DEFAULT_QUOTE_FEE_BUFFER_RATE = Decimal("0.001")
DEFAULT_MIN_TRADE_USDT = Decimal("5")
DEFAULT_BUY_TRIGGER_GAP_USDT = Decimal("200")
DEFAULT_MIN_USDT_RESERVE = Decimal("0")
DEFAULT_MIN_HOLD_QUANTITY = Decimal("0")
DEFAULT_REQUIRE_SELL_REVERSAL = True
DEFAULT_NO_SELL_REVERSAL_RATIO = Decimal("0.50")
DEFAULT_SELL_REVERSAL_BOOST = Decimal("1.00")

DEFAULT_SELL_RATIO_STEPS: tuple[tuple[Decimal, Decimal], ...] = (
    (Decimal("0.00"), Decimal("1.00")),
    (Decimal("0.10"), Decimal("0.70")),
    (Decimal("0.20"), Decimal("0.40")),
    (Decimal("0.35"), Decimal("0.20")),
)

REQUEST_TIMEOUT = 20


@dataclass(frozen=True)
class CoinConfig:
    coin: str
    maintain_val: Decimal
    max_maintain_val: Decimal | None = None
    waterline_days: int = DEFAULT_WATERLINE_DAYS
    reinvestment_rate: Decimal = DEFAULT_REINVESTMENT_RATE
    quote_fee_buffer_rate: Decimal = DEFAULT_QUOTE_FEE_BUFFER_RATE
    min_trade_usdt: Decimal = DEFAULT_MIN_TRADE_USDT
    buy_trigger_gap_usdt: Decimal = DEFAULT_BUY_TRIGGER_GAP_USDT
    min_usdt_reserve: Decimal = DEFAULT_MIN_USDT_RESERVE
    min_hold_quantity: Decimal = DEFAULT_MIN_HOLD_QUANTITY
    require_sell_reversal: bool = DEFAULT_REQUIRE_SELL_REVERSAL
    allow_sell: bool = DEFAULT_ALLOW_SELL
    no_sell_reversal_ratio: Decimal = DEFAULT_NO_SELL_REVERSAL_RATIO
    sell_reversal_boost: Decimal = DEFAULT_SELL_REVERSAL_BOOST
    sell_ratio_steps: tuple[tuple[Decimal, Decimal], ...] = DEFAULT_SELL_RATIO_STEPS
    dry_run: bool | None = None

    @property
    def symbol(self) -> str:
        return f"{self.coin.upper()}USDT"

    def to_strategy_dict(self) -> dict:
        return {
            "maintainVal": self.maintain_val,
            "maxMaintainVal": self.max_maintain_val if self.max_maintain_val is not None else self.maintain_val,
            "waterlineDays": self.waterline_days,
            "reinvestmentRate": self.reinvestment_rate,
            "quoteFeeBufferRate": self.quote_fee_buffer_rate,
            "minTradeUsdt": self.min_trade_usdt,
            "buyTriggerGapUsdt": self.buy_trigger_gap_usdt,
            "minUsdtReserve": self.min_usdt_reserve,
            "minHoldQuantity": self.min_hold_quantity,
            "requireSellReversal": self.require_sell_reversal,
            "allowSell": self.allow_sell,
            "noSellReversalRatio": self.no_sell_reversal_ratio,
            "sellReversalBoost": self.sell_reversal_boost,
            "sellRatioSteps": [
                {"rise": rise, "sellRatio": ratio} for rise, ratio in self.sell_ratio_steps
            ],
        }


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str = "DRY_RUN"
    account: str = DEFAULT_ACCOUNT
    coins: tuple[CoinConfig, ...] = ()
    schedule_time: str = DEFAULT_SCHEDULE_TIME
    binance_api_key: str = ""
    binance_api_secret: str = ""
    wecom_webhook_url: str = ""
    proxy: str = ""
    base_url: str = BINANCE_SPOT_URL
    db_path: Path = DRY_RUN_DB_PATH
    lock_path: Path | None = None
    request_timeout: int = REQUEST_TIMEOUT

    @property
    def is_live(self) -> bool:
        return self.mode.upper() == "LIVE"

    @property
    def effective_lock_path(self) -> Path:
        if self.lock_path is not None:
            return self.lock_path
        return self.db_path.with_suffix(".lock")

    def coin_is_dry_run(self, coin_cfg: CoinConfig) -> bool:
        if coin_cfg.dry_run is not None:
            return bool(coin_cfg.dry_run)
        return not self.is_live


def _read_env(path: Path = ENV_PATH) -> dict[str, str]:
    values = dotenv_values(path, interpolate=False, encoding="utf-8-sig") if path.is_file() else {}
    return {k: (v or "").strip() for k, v in values.items() if k}


def _parse_bool(raw: str, default: bool) -> bool:
    if not raw:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_schedule_time(raw: str) -> str:
    text = (raw or DEFAULT_SCHEDULE_TIME).strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"无效的每日触发时间格式（应为 HH:MM）: {raw!r}")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"每日触发时间超出范围: {raw!r}")
    return f"{hh:02d}:{mm:02d}"


def parse_coins_spec(
    raw: str,
    *,
    waterline_days: int = DEFAULT_WATERLINE_DAYS,
    reinvestment_rate: Decimal = DEFAULT_REINVESTMENT_RATE,
    quote_fee_buffer_rate: Decimal = DEFAULT_QUOTE_FEE_BUFFER_RATE,
    min_trade_usdt: Decimal = DEFAULT_MIN_TRADE_USDT,
    buy_trigger_gap_usdt: Decimal = DEFAULT_BUY_TRIGGER_GAP_USDT,
    min_usdt_reserve: Decimal = DEFAULT_MIN_USDT_RESERVE,
    min_hold_quantity: Decimal = DEFAULT_MIN_HOLD_QUANTITY,
    require_sell_reversal: bool = DEFAULT_REQUIRE_SELL_REVERSAL,
    allow_sell: bool = DEFAULT_ALLOW_SELL,
) -> tuple[CoinConfig, ...]:
    text = (raw or DEFAULT_COINS_SPEC).strip()
    items: list[CoinConfig] = []
    seen: set[str] = set()
    for part in text.split(","):
        token = part.strip()
        if not token:
            continue
        if ":" not in token:
            raise ValueError(f"SPOT_VHB_COINS 项格式错误（应为 COIN:TARGET）: {token!r}")
        coin_raw, target_raw = token.split(":", 1)
        coin = coin_raw.strip().upper()
        if coin not in MANAGED_COINS:
            raise ValueError(f"不支持的币种 {coin!r}，仅支持 {MANAGED_COINS}")
        if coin in seen:
            continue
        target = Decimal(target_raw.strip())
        if target <= 0:
            raise ValueError(f"币种 {coin} 初始目标市值必须大于 0")
        seen.add(coin)
        items.append(
            CoinConfig(
                coin=coin,
                maintain_val=target,
                max_maintain_val=target,
                waterline_days=waterline_days,
                reinvestment_rate=reinvestment_rate,
                quote_fee_buffer_rate=quote_fee_buffer_rate,
                min_trade_usdt=min_trade_usdt,
                buy_trigger_gap_usdt=buy_trigger_gap_usdt,
                min_usdt_reserve=min_usdt_reserve,
                min_hold_quantity=min_hold_quantity,
                require_sell_reversal=require_sell_reversal,
                allow_sell=allow_sell,
            )
        )
    if not items:
        raise ValueError("SPOT_VHB_COINS 不能为空")
    return tuple(items)


def load_config(mode_override: str | None = None, env_path: Path = ENV_PATH) -> RuntimeConfig:
    file_env = _read_env(env_path)

    def get(name: str, default: str = "") -> str:
        return os.getenv(name, "").strip() or file_env.get(name, default).strip()

    def get_int(name: str, default: int) -> int:
        raw = get(name, "")
        return int(raw) if raw else default

    def get_dec(name: str, default: Decimal) -> Decimal:
        raw = get(name, "")
        return Decimal(raw) if raw else default

    raw_mode = (mode_override or get("SPOT_VHB_MODE", "DRY_RUN")).upper()
    mode = "LIVE" if raw_mode == "LIVE" else "DRY_RUN"

    account = get("SPOT_VHB_ACCOUNT", DEFAULT_ACCOUNT) or DEFAULT_ACCOUNT
    waterline_days = get_int("SPOT_VHB_WATERLINE_DAYS", DEFAULT_WATERLINE_DAYS)
    reinvestment_rate = get_dec("SPOT_VHB_REINVESTMENT_RATE", DEFAULT_REINVESTMENT_RATE)
    quote_fee_buffer_rate = get_dec("SPOT_VHB_QUOTE_FEE_BUFFER_RATE", DEFAULT_QUOTE_FEE_BUFFER_RATE)
    min_trade_usdt = get_dec("SPOT_VHB_MIN_TRADE_USDT", DEFAULT_MIN_TRADE_USDT)
    buy_trigger_gap_usdt = get_dec("SPOT_VHB_BUY_TRIGGER_GAP_USDT", DEFAULT_BUY_TRIGGER_GAP_USDT)
    min_usdt_reserve = get_dec("SPOT_VHB_MIN_USDT_RESERVE", DEFAULT_MIN_USDT_RESERVE)
    min_hold_quantity = get_dec("SPOT_VHB_MIN_HOLD_QUANTITY", DEFAULT_MIN_HOLD_QUANTITY)
    require_sell_reversal = _parse_bool(get("SPOT_VHB_REQUIRE_SELL_REVERSAL", ""), DEFAULT_REQUIRE_SELL_REVERSAL)
    allow_sell = _parse_bool(get("SPOT_VHB_ALLOW_SELL", ""), DEFAULT_ALLOW_SELL)

    coins = parse_coins_spec(
        get("SPOT_VHB_COINS", DEFAULT_COINS_SPEC),
        waterline_days=waterline_days,
        reinvestment_rate=reinvestment_rate,
        quote_fee_buffer_rate=quote_fee_buffer_rate,
        min_trade_usdt=min_trade_usdt,
        buy_trigger_gap_usdt=buy_trigger_gap_usdt,
        min_usdt_reserve=min_usdt_reserve,
        min_hold_quantity=min_hold_quantity,
        require_sell_reversal=require_sell_reversal,
        allow_sell=allow_sell,
    )

    schedule_time = parse_schedule_time(get("SPOT_VHB_SCHEDULE_TIME", DEFAULT_SCHEDULE_TIME))

    # 仅使用独立的 SPOT_VHB_* 密钥，不隐式回退到主合约账户 BINANCE_API_KEY，避免误操作账户
    account_prefix = f"SPOT_VHB_{account.upper()}_"
    api_key = get(f"{account_prefix}API_KEY") or get("SPOT_VHB_BINANCE_API_KEY")
    api_secret = get(f"{account_prefix}API_SECRET") or get("SPOT_VHB_BINANCE_API_SECRET")

    raw_db = get("SPOT_VHB_DB_PATH", "")
    if raw_db:
        db_path = Path(raw_db)
    else:
        db_path = LIVE_DB_PATH if mode == "LIVE" else DRY_RUN_DB_PATH

    raw_lock = get("SPOT_VHB_LOCK_PATH", "")
    lock_path = Path(raw_lock) if raw_lock else None

    return RuntimeConfig(
        mode=mode,
        account=account,
        coins=coins,
        schedule_time=schedule_time,
        binance_api_key=api_key,
        binance_api_secret=api_secret,
        wecom_webhook_url=get("SPOT_VHB_WECOM_WEBHOOK_URL") or get("WECOM_WEBHOOK_URL"),
        proxy=get("SPOT_VHB_PROXY") or get("HTTPS_PROXY") or get("HTTP_PROXY"),
        base_url=get("SPOT_VHB_BASE_URL", BINANCE_SPOT_URL) or BINANCE_SPOT_URL,
        db_path=db_path,
        lock_path=lock_path,
        request_timeout=max(5, get_int("SPOT_VHB_REQUEST_TIMEOUT", REQUEST_TIMEOUT)),
    )
