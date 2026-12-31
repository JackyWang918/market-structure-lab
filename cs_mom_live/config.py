"""方向 2（8h 截面动量轮动）配置模块。"""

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
DB_PATH = DATA_DIR / "cs_mom_live.sqlite3"
LIVE_DB_PATH = DATA_DIR / "cs_mom_real.sqlite3"
RUNTIME_DIR = DATA_DIR / "runtime"

BINANCE_URL = "https://fapi.binance.com"
DISPLAY_ZONE = ZoneInfo("Asia/Shanghai")

# 强制排除 ETH 主线币种（ETHUSDT）以及稳定币/商品/指数合约（ZEC 实盘已停，已解除屏蔽）
DEFAULT_EXCLUDE_SYMBOLS: tuple[str, ...] = (
    "ETHUSDT",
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

# 策略核心参数（与 H3b 动态 Top 12 物理隔离：留 13~14 缓冲带，取 Rank 15~45）
DEFAULT_RANK_MIN = 15
DEFAULT_RANK_MAX = 45
DEFAULT_POOL_EXIT_RANK_MIN = 13         # 已持仓出池上界缓冲（仍与 H3b Top 12 物理隔离）
DEFAULT_POOL_EXIT_RANK_MAX = 50         # 已持仓出池下界缓冲（避免 45/46 边界抖动）
DEFAULT_PREFILTER_TOP_N = 150           # 24h 成交额预筛数量（覆盖 30d 靠前但短时缩量币，避免排名整体漂移）
DEFAULT_MIN_LISTING_DAYS = 30
DEFAULT_LOOKBACK_DAYS = 14
DEFAULT_K_LEGS = 5
DEFAULT_RANK_BUFFER = 5
DEFAULT_LEG_NOTIONAL_USD = 100.0        # 每腿名义价值 100 U（可配置，不受单币杠杆上限影响）
DEFAULT_TARGET_LEVERAGE = 10            # 目标杠杆上限 10x（单币平台上限更低时自动向下钳位，如 5x）
DEFAULT_MARGIN_TYPE = "CROSSED"         # 实盘默认全仓（避免 10x 逐仓被 -9.5% 提前强平，交易所端挂 -20% Algo 硬止损）
DEFAULT_MIN_AVAIL_USDT = 50.0           # 主账户 P1 最高优先级：仅留 50U 极底缓冲，优先保障 8h 调仓
DEFAULT_LEG_STOP_PCT = 0.20             # 单腿 -20% 灾备硬止损
DEFAULT_SHORT_MIN_FUNDING_8H = -0.001   # 空头屏蔽最近 8h 资金费率 <= -0.10%
DEFAULT_MAX_LONG_ENTRY_MOM_14D = 2.0    # 新开多 14d 涨幅过热上限（+200%，已持老仓不受限；<=0 表示关闭）
DEFAULT_LONG_TRIM_TRIGGER_MULT = 2.0    # 多头翻倍抽利触发倍数（当前市值 >= 2.0x 初始名义时减回底仓；<=1.0 表示关闭）
DEFAULT_TAKER_FEE_RATE = 0.0005         # 模拟单边手续费 0.05%

REBALANCE_UTC_HOURS: tuple[int, ...] = (0, 8, 16)
CLOSE_DELAY = timedelta(seconds=15)     # P1 优先于 H3b(+30s) 挑币，与 eth-pulse(+12s, 仅ETH) 错峰
POLL_INTERVAL_SECONDS = 60
REQUEST_TIMEOUT = 15


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str = "DRY_RUN"
    rank_min: int = DEFAULT_RANK_MIN
    rank_max: int = DEFAULT_RANK_MAX
    pool_exit_rank_min: int = DEFAULT_POOL_EXIT_RANK_MIN
    pool_exit_rank_max: int = DEFAULT_POOL_EXIT_RANK_MAX
    prefilter_top_n: int = DEFAULT_PREFILTER_TOP_N
    min_listing_days: int = DEFAULT_MIN_LISTING_DAYS
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    k_legs: int = DEFAULT_K_LEGS
    rank_buffer: int = DEFAULT_RANK_BUFFER
    leg_notional_usd: float = DEFAULT_LEG_NOTIONAL_USD
    target_leverage: int = DEFAULT_TARGET_LEVERAGE
    margin_type: str = DEFAULT_MARGIN_TYPE
    min_avail_usdt: float = DEFAULT_MIN_AVAIL_USDT
    leg_stop_pct: float = DEFAULT_LEG_STOP_PCT
    short_min_funding_8h: float = DEFAULT_SHORT_MIN_FUNDING_8H
    max_long_entry_mom_14d: float = DEFAULT_MAX_LONG_ENTRY_MOM_14D
    long_trim_trigger_mult: float = DEFAULT_LONG_TRIM_TRIGGER_MULT
    taker_fee_rate: float = DEFAULT_TAKER_FEE_RATE
    exclude_symbols: tuple[str, ...] = DEFAULT_EXCLUDE_SYMBOLS
    binance_api_key: str = ""
    binance_api_secret: str = ""
    wecom_webhook_url: str = ""
    proxy: str = ""
    db_path: Path = DB_PATH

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

    def get_int(name: str, default: int) -> int:
        raw = get(name, "")
        return int(raw) if raw else default

    def get_float(name: str, default: float) -> float:
        raw = get(name, "")
        return float(raw) if raw else default

    raw_mode = (mode_override or get("CS_MOM_MODE", "DRY_RUN")).upper()
    mode = "LIVE" if raw_mode == "LIVE" else "DRY_RUN"

    rank_min = get_int("CS_MOM_RANK_MIN", DEFAULT_RANK_MIN)
    rank_max = get_int("CS_MOM_RANK_MAX", DEFAULT_RANK_MAX)
    pool_exit_rank_min = min(rank_min, get_int("CS_MOM_POOL_EXIT_RANK_MIN", DEFAULT_POOL_EXIT_RANK_MIN))
    pool_exit_rank_max = max(rank_max, get_int("CS_MOM_POOL_EXIT_RANK_MAX", DEFAULT_POOL_EXIT_RANK_MAX))
    prefilter_top_n = max(rank_max + 50, get_int("CS_MOM_PREFILTER_TOP_N", DEFAULT_PREFILTER_TOP_N))

    raw_excl = get("CS_MOM_EXCLUDE_SYMBOLS", "")
    if raw_excl:
        extra = tuple(s.strip().upper() for s in raw_excl.split(",") if s.strip())
        exclude_symbols = tuple(dict.fromkeys(DEFAULT_EXCLUDE_SYMBOLS + extra))
    else:
        exclude_symbols = DEFAULT_EXCLUDE_SYMBOLS

    raw_db = get("CS_MOM_DB_PATH", "")
    if raw_db:
        db_path = Path(raw_db)
    else:
        db_path = LIVE_DB_PATH if mode == "LIVE" else DB_PATH

    return RuntimeConfig(
        mode=mode,
        rank_min=rank_min,
        rank_max=rank_max,
        pool_exit_rank_min=pool_exit_rank_min,
        pool_exit_rank_max=pool_exit_rank_max,
        prefilter_top_n=prefilter_top_n,
        min_listing_days=get_int("CS_MOM_MIN_LISTING_DAYS", DEFAULT_MIN_LISTING_DAYS),
        lookback_days=get_int("CS_MOM_LOOKBACK_DAYS", DEFAULT_LOOKBACK_DAYS),
        k_legs=get_int("CS_MOM_K_LEGS", DEFAULT_K_LEGS),
        rank_buffer=get_int("CS_MOM_RANK_BUFFER", DEFAULT_RANK_BUFFER),
        leg_notional_usd=get_float("CS_MOM_LEG_NOTIONAL_USD", DEFAULT_LEG_NOTIONAL_USD),
        target_leverage=max(1, get_int("CS_MOM_LEVERAGE", DEFAULT_TARGET_LEVERAGE)),
        margin_type=get("CS_MOM_MARGIN_TYPE", DEFAULT_MARGIN_TYPE).upper() or DEFAULT_MARGIN_TYPE,
        min_avail_usdt=max(0.0, get_float("CS_MOM_MIN_AVAIL_USDT", DEFAULT_MIN_AVAIL_USDT)),
        leg_stop_pct=get_float("CS_MOM_LEG_STOP_PCT", DEFAULT_LEG_STOP_PCT),
        short_min_funding_8h=get_float("CS_MOM_SHORT_MIN_FUNDING_8H", DEFAULT_SHORT_MIN_FUNDING_8H),
        max_long_entry_mom_14d=get_float("CS_MOM_MAX_LONG_ENTRY_MOM_14D", DEFAULT_MAX_LONG_ENTRY_MOM_14D),
        long_trim_trigger_mult=get_float("CS_MOM_LONG_TRIM_TRIGGER_MULT", DEFAULT_LONG_TRIM_TRIGGER_MULT),
        taker_fee_rate=get_float("CS_MOM_TAKER_FEE_RATE", DEFAULT_TAKER_FEE_RATE),
        exclude_symbols=exclude_symbols,
        binance_api_key=get("CS_MOM_BINANCE_API_KEY") or get("BINANCE_API_KEY"),
        binance_api_secret=get("CS_MOM_BINANCE_API_SECRET") or get("BINANCE_API_SECRET"),
        wecom_webhook_url=get("CS_MOM_WECOM_WEBHOOK_URL") or get("WECOM_WEBHOOK_URL"),
        proxy=get("HTTPS_PROXY") or get("HTTP_PROXY"),
        db_path=db_path,
    )
