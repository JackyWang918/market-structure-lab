"""1h 山寨破位纯空（Donchian Short + ETH DVOL双排雷）配置模块。"""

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
DB_PATH = DATA_DIR / "donchian_short_live.sqlite3"

BINANCE_URL = "https://fapi.binance.com"
DISPLAY_ZONE = ZoneInfo("Asia/Shanghai")

# 独立子账户 LIVE 模式默认仅排除稳定币/商品/指数合约（解锁完整 Top 30）
LIVE_EXCLUDE_SYMBOLS: tuple[str, ...] = (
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

# DRY_RUN 默认额外剔除主账户实盘 4 币（ETH/BTC/SOL/ZEC）
DEFAULT_EXCLUDE_SYMBOLS: tuple[str, ...] = (
    "ETHUSDT",
    "BTCUSDT",
    "SOLUSDT",
    "ZECUSDT",
) + LIVE_EXCLUDE_SYMBOLS

# 经 5 年 95 币纯样本外验证的核心参数（连续 5 年全正宽高原）
DEFAULT_TOP_N = 30                      # 滚动 30d 成交额 Top 30（已剔除上述排除币）
DEFAULT_PREFILTER_TOP_N = 80            # 24h 成交额预筛前 80 币再算精确 30d 成交额
DEFAULT_MIN_LISTING_DAYS = 30
DEFAULT_POOL_CACHE_HOURS = 4            # Top 30 币池每 4 小时重算一次，减轻每小时 REST 负担

DEFAULT_DONCHIAN_LEN = 20               # 20h 最低价破位
DEFAULT_VOL_MULT = 1.5                  # 1h 成交额 >= 1.5x 近 24h 均量
DEFAULT_TBR_MAX_SHORT = 0.44            # 主动买入占比 <= 44%（主动砸盘 >= 56%）
DEFAULT_EMA_4H_SPAN = 60                # 4h EMA60 空头顺势过滤

DEFAULT_SL_ATR = 2.0                    # 初始硬止损：入场价 + 2.0 * ATR14
DEFAULT_TRAIL_ATR = 3.5                 # 移动止损：最低价 + 3.5 * ATR14
DEFAULT_MAX_HOLD_HOURS = 72             # 最长持仓 72 小时强制平仓

DEFAULT_INITIAL_CAPITAL_USD = 5000.0
DEFAULT_SLOT_NOTIONAL_USD = 200.0       # 单槽 200 U（本金 4%）
DEFAULT_MAX_SLOTS = 20                  # 最多同时持 20 槽空单（最大敞口 4000 U = 80%）
DEFAULT_SAME_BAR_MAX_ENTRIES = 20       # 同小时最多新开 20 币（不额外限流，直到满 20 槽）
DEFAULT_TARGET_LEVERAGE = 5             # 展示保证金口径（5x 逐仓，单槽占 40 U，满仓占 800 U）
DEFAULT_MARGIN_TYPE = "CROSSED"         # 实盘默认全仓（避免 10x 逐仓被高波山寨插针抢在止损前强平）
DEFAULT_MIN_AVAIL_USDT = 30.0           # 实盘可用保证金安全垫下限
DEFAULT_TRAIL_MODIFY_MIN_PCT = 0.002    # 实盘移动止损至少下移 0.2% 才改挂条件单，防频繁撤挂

DEFAULT_TAKER_FEE_RATE = 0.0005         # 单边 0.05%（双边 0.10%）
DEFAULT_STOP_SLIPPAGE = 0.0010          # 止损/移动止损模拟额外滑点 0.10%

# ETH 宏观波动率双排雷（与 eth_pulse_live 完全同源）
DEFAULT_DVOL_GATE_ENABLED = True
DEFAULT_DVOL_LOOKBACK_DAYS = 60
DEFAULT_DVOL_MAX_PCT = 0.75
DEFAULT_DVOL_MIN_SPREAD_RV7 = 0.0
DEFAULT_RV7_FALLBACK_MAX_PCT = 0.70

# 调度错峰：eth-pulse(+12s) / h3b(+25s) / donchian(+35s) / cs-mom(+45s)
CLOSE_DELAY = timedelta(seconds=35)
POLL_INTERVAL_SECONDS = 60
REQUEST_TIMEOUT = 15


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str = "DRY_RUN"
    top_n: int = DEFAULT_TOP_N
    prefilter_top_n: int = DEFAULT_PREFILTER_TOP_N
    min_listing_days: int = DEFAULT_MIN_LISTING_DAYS
    pool_cache_hours: int = DEFAULT_POOL_CACHE_HOURS
    donchian_len: int = DEFAULT_DONCHIAN_LEN
    vol_mult: float = DEFAULT_VOL_MULT
    tbr_max_short: float = DEFAULT_TBR_MAX_SHORT
    ema_4h_span: int = DEFAULT_EMA_4H_SPAN
    sl_atr: float = DEFAULT_SL_ATR
    trail_atr: float = DEFAULT_TRAIL_ATR
    max_hold_hours: int = DEFAULT_MAX_HOLD_HOURS
    initial_capital_usd: float = DEFAULT_INITIAL_CAPITAL_USD
    slot_notional_usd: float = DEFAULT_SLOT_NOTIONAL_USD
    max_slots: int = DEFAULT_MAX_SLOTS
    same_bar_max_entries: int = DEFAULT_SAME_BAR_MAX_ENTRIES
    target_leverage: int = DEFAULT_TARGET_LEVERAGE
    margin_type: str = DEFAULT_MARGIN_TYPE
    min_avail_usdt: float = DEFAULT_MIN_AVAIL_USDT
    trail_modify_min_pct: float = DEFAULT_TRAIL_MODIFY_MIN_PCT
    taker_fee_rate: float = DEFAULT_TAKER_FEE_RATE
    stop_slippage: float = DEFAULT_STOP_SLIPPAGE
    dvol_gate_enabled: bool = DEFAULT_DVOL_GATE_ENABLED
    dvol_lookback_days: int = DEFAULT_DVOL_LOOKBACK_DAYS
    dvol_max_pct: float = DEFAULT_DVOL_MAX_PCT
    dvol_min_spread_rv7: float = DEFAULT_DVOL_MIN_SPREAD_RV7
    rv7_fallback_max_pct: float = DEFAULT_RV7_FALLBACK_MAX_PCT
    exclude_symbols: tuple[str, ...] = DEFAULT_EXCLUDE_SYMBOLS
    binance_api_key: str = ""
    binance_api_secret: str = ""
    wecom_webhook_url: str = ""
    proxy: str = ""
    db_path: Path = DB_PATH


def _read_env(path: Path = ENV_PATH) -> dict[str, str]:
    values = dotenv_values(path, interpolate=False, encoding="utf-8-sig") if path.is_file() else {}
    return {k: (v or "").strip() for k, v in values.items() if k}


def load_config(env_path: Path = ENV_PATH) -> RuntimeConfig:
    file_env = _read_env(env_path)

    def get(name: str, default: str = "") -> str:
        return os.getenv(name, "").strip() or file_env.get(name, default).strip()

    def get_int(name: str, default: int) -> int:
        raw = get(name, "")
        return int(raw) if raw else default

    def get_float(name: str, default: float) -> float:
        raw = get(name, "")
        return float(raw) if raw else default

    def get_bool(name: str, default: bool) -> bool:
        raw = get(name, "").lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        return default

    mode = get("DONCHIAN_MODE", "DRY_RUN").upper()
    if mode not in ("DRY_RUN", "LIVE"):
        mode = "DRY_RUN"

    raw_excl = get("DONCHIAN_EXCLUDE_SYMBOLS", "")
    if raw_excl:
        exclude_symbols = tuple(s.strip().upper() for s in raw_excl.split(",") if s.strip())
    else:
        exclude_symbols = LIVE_EXCLUDE_SYMBOLS if mode == "LIVE" else DEFAULT_EXCLUDE_SYMBOLS

    raw_db = get("DONCHIAN_DB_PATH", "")
    db_path = Path(raw_db) if raw_db else DB_PATH

    return RuntimeConfig(
        mode=mode,
        top_n=get_int("DONCHIAN_TOP_N", DEFAULT_TOP_N),
        prefilter_top_n=get_int("DONCHIAN_PREFILTER_TOP_N", DEFAULT_PREFILTER_TOP_N),
        min_listing_days=get_int("DONCHIAN_MIN_LISTING_DAYS", DEFAULT_MIN_LISTING_DAYS),
        pool_cache_hours=max(1, get_int("DONCHIAN_POOL_CACHE_HOURS", DEFAULT_POOL_CACHE_HOURS)),
        donchian_len=get_int("DONCHIAN_LEN", DEFAULT_DONCHIAN_LEN),
        vol_mult=get_float("DONCHIAN_VOL_MULT", DEFAULT_VOL_MULT),
        tbr_max_short=get_float("DONCHIAN_TBR_MAX_SHORT", DEFAULT_TBR_MAX_SHORT),
        ema_4h_span=get_int("DONCHIAN_EMA_4H_SPAN", DEFAULT_EMA_4H_SPAN),
        sl_atr=get_float("DONCHIAN_SL_ATR", DEFAULT_SL_ATR),
        trail_atr=get_float("DONCHIAN_TRAIL_ATR", DEFAULT_TRAIL_ATR),
        max_hold_hours=get_int("DONCHIAN_MAX_HOLD_HOURS", DEFAULT_MAX_HOLD_HOURS),
        initial_capital_usd=get_float("DONCHIAN_INITIAL_CAPITAL_USD", DEFAULT_INITIAL_CAPITAL_USD),
        slot_notional_usd=get_float("DONCHIAN_SLOT_NOTIONAL_USD", DEFAULT_SLOT_NOTIONAL_USD),
        max_slots=get_int("DONCHIAN_MAX_SLOTS", DEFAULT_MAX_SLOTS),
        same_bar_max_entries=get_int("DONCHIAN_SAME_BAR_MAX_ENTRIES", DEFAULT_SAME_BAR_MAX_ENTRIES),
        target_leverage=max(1, get_int("DONCHIAN_LEVERAGE", DEFAULT_TARGET_LEVERAGE)),
        margin_type=get("DONCHIAN_MARGIN_TYPE", DEFAULT_MARGIN_TYPE).upper() or DEFAULT_MARGIN_TYPE,
        min_avail_usdt=get_float("DONCHIAN_MIN_AVAIL_USDT", DEFAULT_MIN_AVAIL_USDT),
        trail_modify_min_pct=get_float("DONCHIAN_TRAIL_MODIFY_MIN_PCT", DEFAULT_TRAIL_MODIFY_MIN_PCT),
        taker_fee_rate=get_float("DONCHIAN_TAKER_FEE_RATE", DEFAULT_TAKER_FEE_RATE),
        stop_slippage=get_float("DONCHIAN_STOP_SLIPPAGE", DEFAULT_STOP_SLIPPAGE),
        dvol_gate_enabled=get_bool("DONCHIAN_DVOL_GATE_ENABLED", DEFAULT_DVOL_GATE_ENABLED),
        dvol_lookback_days=get_int("DONCHIAN_DVOL_LOOKBACK_DAYS", DEFAULT_DVOL_LOOKBACK_DAYS),
        dvol_max_pct=get_float("DONCHIAN_DVOL_MAX_PCT", DEFAULT_DVOL_MAX_PCT),
        dvol_min_spread_rv7=get_float("DONCHIAN_DVOL_MIN_SPREAD_RV7", DEFAULT_DVOL_MIN_SPREAD_RV7),
        rv7_fallback_max_pct=get_float("DONCHIAN_RV7_FALLBACK_MAX_PCT", DEFAULT_RV7_FALLBACK_MAX_PCT),
        exclude_symbols=exclude_symbols,
        binance_api_key=get("DONCHIAN_BINANCE_API_KEY") or get("HONEY_BINANCE_API_KEY"),
        binance_api_secret=get("DONCHIAN_BINANCE_API_SECRET") or get("HONEY_BINANCE_API_SECRET"),
        wecom_webhook_url=get("DONCHIAN_WECOM_WEBHOOK_URL") or get("WECOM_WEBHOOK_URL"),
        proxy=get("HTTPS_PROXY") or get("HTTP_PROXY"),
        db_path=db_path,
    )
