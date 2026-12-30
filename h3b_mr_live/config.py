"""H3b 4h 顺势回调均值回归实盘系统配置。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"

DATA_DIR = PACKAGE_DIR / "data"
DB_PATH = DATA_DIR / "h3b_mr_live.sqlite3"
RUNTIME_DIR = DATA_DIR / "runtime"
LOCK_PATH = RUNTIME_DIR / "worker.lock"

BINANCE_URL = "https://fapi.binance.com"
DISPLAY_ZONE = ZoneInfo("Asia/Shanghai")

# 默认标的池（静态模式或动态选池拉取失败时的兜底列表）
DEFAULT_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "SOLUSDT")

# 动态币池默认排除列表（强制剔除 ETHUSDT 留给脉冲主线、ZECUSDT 留给 ZEC 微观结构实盘，以及稳定币/商品/指数合约）
DEFAULT_EXCLUDE_SYMBOLS: tuple[str, ...] = (
    "ETHUSDT",
    "ZECUSDT",
    "USDCUSDT",
    "USDEUSDT",
    "FDUSDUSDT",
    "TUSDUSDT",
    "BUSDUSDT",
    "DAIUSDT",
    "EURUSDT",
    "XAUUSDT",
    "PAXGUSDT",
    "XAGUSDT",
    "BTCDOMUSDT",
    "DEFIUSDT",
)

# 核心策略参数（经全市场两年全周期 + 样本外验证）
EMA_SPAN = 60          # 4h EMA60 ≈ 10 日趋势方向
BB_PERIOD = 20         # 4h MA20 / STD20
ATR_PERIOD = 14        # 4h ATR14
Z_THRESHOLD = 1.8      # 顺势偏离阈值 |Z| >= 1.8
ATR_SL_MULT = 2.0      # 硬止损距离 = 2.0 * ATR14
SL_MIN_PCT = 0.02      # 止损下限 2%
SL_MAX_PCT = 0.08      # 止损上限 8%
MAX_HOLD_HOURS = 72    # 72 小时未触及止盈/止损则超时平仓

# 账户与仓位参数（动态 Top 12 扩容甜点档）
MARGIN_TYPE = "CROSSED"
LEVERAGE = 10
DEFAULT_RISK_USD = 15.0               # 单笔打硬止损预期最多亏 15 U
DEFAULT_MAX_NOTIONAL_USD = 600.0      # 单笔名义上限 600 U（40x R）
DEFAULT_MAX_SLOTS = 6                 # 总持仓上限 6 槽
DEFAULT_MAX_PER_SIDE = 3              # 单边（同方向）最多 3 槽
DEFAULT_DYNAMIC_TOP_N = 12            # 滚动 30d 成交额动态 Top 12（设为 0 退回静态 H3B_SYMBOLS）
DEFAULT_MIN_DAILY_VOL_USD = 100_000_000.0  # 30d 日均成交额底线 >= 1 亿 U
DEFAULT_MIN_LISTING_DAYS = 30         # 至少上市满 30 天
DEFAULT_POOL_REFRESH_HOURS = 24       # 每 24 小时刷新一次动态币池
DEFAULT_MIN_AVAIL_USDT = 120.0        # 实盘可用保证金安全垫下限（防吃穿主账户公共余额池）

# 调度与网络参数
CLOSE_DELAY = timedelta(seconds=25)   # 4h 收盘后延迟 25s（与 eth_pulse_live 的 +12s 错峰并避开整点瞬时拥堵）
POLL_INTERVAL_SECONDS = 60            # 每 60s 轻量对账（查止盈/止损成交与 72h 超时）
LOOKBACK_4H_BARS = 180                # 30 天 4h K 线，确保 EMA60 充分收敛
REQUEST_TIMEOUT = 12
TAKER_FEE_RATE = 0.0005
MAKER_FEE_RATE = 0.0002


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str = "DRY_RUN"  # "DRY_RUN" | "LIVE"
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS
    risk_usd: float = DEFAULT_RISK_USD
    max_notional_usd: float = DEFAULT_MAX_NOTIONAL_USD
    max_slots: int = DEFAULT_MAX_SLOTS
    max_per_side: int = 0                 # 0 = 不单独限制单边（保持兼容）
    dynamic_top_n: int = 0                # >0 时启用动态 30d 成交额 Top N 选池
    min_daily_vol_usd: float = DEFAULT_MIN_DAILY_VOL_USD
    min_listing_days: int = DEFAULT_MIN_LISTING_DAYS
    pool_refresh_hours: int = DEFAULT_POOL_REFRESH_HOURS
    exclude_symbols: tuple[str, ...] = DEFAULT_EXCLUDE_SYMBOLS
    leverage: int = LEVERAGE
    margin_type: str = MARGIN_TYPE
    min_avail_usdt: float = DEFAULT_MIN_AVAIL_USDT
    binance_api_key: str = ""
    binance_api_secret: str = ""
    wecom_webhook_url: str = ""

    @property
    def is_live(self) -> bool:
        return self.mode.upper() == "LIVE"


def _read_env(path: Path = ENV_PATH) -> dict[str, str]:
    values = dotenv_values(path, interpolate=False, encoding="utf-8-sig") if path.is_file() else {}
    return {k: (v or "").strip() for k, v in values.items() if k}


def load_config(mode_override: str | None = None, env_path: Path = ENV_PATH) -> RuntimeConfig:
    file_env = _read_env(env_path)

    def get(name: str, default: str = "") -> str:
        return os.getenv(name, "").strip() or file_env.get(name, default).strip()

    raw_mode = (mode_override or get("H3B_MODE", "DRY_RUN")).upper()
    mode = "LIVE" if raw_mode == "LIVE" else "DRY_RUN"

    raw_syms = get("H3B_SYMBOLS", "")
    if raw_syms:
        symbols = tuple(s.strip().upper() for s in raw_syms.split(",") if s.strip())
    else:
        symbols = DEFAULT_SYMBOLS

    def get_float(name: str, default: float) -> float:
        raw = get(name, "")
        try:
            v = float(raw)
            return v if v > 0 else default
        except ValueError:
            return default

    def get_int(name: str, default: int) -> int:
        raw = get(name, "")
        try:
            v = int(raw)
            return v if v > 0 else default
        except ValueError:
            return default

    def get_nonneg_int(name: str, default: int) -> int:
        raw = get(name, "")
        try:
            v = int(raw)
            return v if v >= 0 else default
        except ValueError:
            return default

    def get_nonneg_float(name: str, default: float) -> float:
        raw = get(name, "")
        try:
            v = float(raw)
            return v if v >= 0 else default
        except ValueError:
            return default

    raw_excl = get("H3B_EXCLUDE_SYMBOLS", "")
    if raw_excl:
        extra = tuple(s.strip().upper() for s in raw_excl.split(",") if s.strip())
        exclude_symbols = tuple(dict.fromkeys(DEFAULT_EXCLUDE_SYMBOLS + extra))
    else:
        exclude_symbols = DEFAULT_EXCLUDE_SYMBOLS

    # 若显式指定了 H3B_SYMBOLS 且未显式设置 H3B_DYNAMIC_TOP_N，则默认关闭动态池以兼容旧配置
    default_dyn_n = 0 if (raw_syms and not get("H3B_DYNAMIC_TOP_N", "")) else DEFAULT_DYNAMIC_TOP_N

    return RuntimeConfig(
        mode=mode,
        symbols=symbols,
        risk_usd=get_float("H3B_RISK_USD", DEFAULT_RISK_USD),
        max_notional_usd=get_float("H3B_MAX_NOTIONAL_USD", DEFAULT_MAX_NOTIONAL_USD),
        max_slots=get_int("H3B_MAX_SLOTS", DEFAULT_MAX_SLOTS),
        max_per_side=get_nonneg_int("H3B_MAX_PER_SIDE", DEFAULT_MAX_PER_SIDE),
        dynamic_top_n=get_nonneg_int("H3B_DYNAMIC_TOP_N", default_dyn_n),
        min_daily_vol_usd=get_float("H3B_MIN_DAILY_VOL_USD", DEFAULT_MIN_DAILY_VOL_USD),
        min_listing_days=get_int("H3B_MIN_LISTING_DAYS", DEFAULT_MIN_LISTING_DAYS),
        pool_refresh_hours=get_int("H3B_POOL_REFRESH_HOURS", DEFAULT_POOL_REFRESH_HOURS),
        exclude_symbols=exclude_symbols,
        leverage=get_int("H3B_LEVERAGE", LEVERAGE),
        margin_type=get("H3B_MARGIN_TYPE", MARGIN_TYPE).upper() or MARGIN_TYPE,
        min_avail_usdt=get_nonneg_float("H3B_MIN_AVAIL_USDT", DEFAULT_MIN_AVAIL_USDT),
        binance_api_key=get("BINANCE_API_KEY"),
        binance_api_secret=get("BINANCE_API_SECRET"),
        wecom_webhook_url=get("WECOM_WEBHOOK_URL"),
    )
