"""策略与模拟盘配置。"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import dotenv_values

MODULE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = MODULE_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"
DATA_DIR = MODULE_DIR / "data"
DB_PATH = DATA_DIR / "zec_micro_sim.sqlite3"
LIVE_DB_PATH = DATA_DIR / "zec_micro_live.sqlite3"

SYMBOL = "ZECUSDT"
FAPI_BASE = "https://fapi.binance.com"
WS_PUBLIC_URL = "wss://fstream.binance.com/public/stream?streams=zecusdt@bookTicker"
WS_MARKET_URL = "wss://fstream.binance.com/market/stream?streams=zecusdt@aggTrade"
WS_USER_STREAM_BASE = "wss://fstream.binance.com/ws"

INITIAL_CAPITAL = 1000.0
MAKER_FEE = 0.0002       # 0.02% Maker 手续费
TAKER_FEE = 0.0005       # 0.05% Taker 手续费（硬止损/超时市价平仓）
STOP_SLIPPAGE = 0.0005   # 0.05% 紧急止损滑点
MMR = 0.005              # 0.5% 维持保证金率


@dataclass(frozen=True)
class CvdMakerConfig:
    """玩法 1：CVD 订单流避雷针 + 动态 ATR 做市（含轻仓成本保护与硬止损）。"""

    initial_capital: float = INITIAL_CAPITAL
    order_notional: float = 100.0
    max_units: int = 10
    atr_mult: float = 1.2
    min_half_spread: float = 0.0015   # 0.15% 最小半价差（往返 0.30% = 7.5x 双边 Maker 费）
    max_half_spread: float = 0.0060   # 0.60% 最大半价差（防止高波动期挂太远零成交）
    skew_ratio: float = 0.25
    protect_max_units: int = 5        # 前 5 份轻仓成本价保护
    profit_floor: float = 0.0012      # 保护线：成本价 ± 0.12%（3x 双边 Maker 费）
    heavy_min_edge_ratio: float = 0.5 # 重仓减仓单距中价最小缓冲比例（防刚加仓贴盘口割肉）
    cvd_window_sec: float = 60.0      # 60 秒主动买卖净流入窗口
    cvd_block_threshold: float = 0.35 # |FlowRatio| > 0.35 时暂停逆势开仓
    trend_window_bars: int = 60       # 60m 慢趋势过滤窗口（防温水煮青蛙单边慢涨/慢跌套牢）
    trend_block_pct: float = 0.015    # 60m 累计涨跌幅 >= ±1.5% 时暂停逆势新开/加仓
    quote_refresh_sec: float = 30.0   # 每 30 秒重算挂单价（让挂单停留盘口吃震荡成交）
    stop_loss_pct: float = 0.05       # 5% 硬止损（相对持仓均价）
    stop_cooldown_sec: float = 7200.0 # 触发硬止损后强制冷却 2 小时，避免单边市反复接飞刀
    daily_max_stops: int = 2          # 单日（UTC）最多触发 2 次硬止损，达到即熔断至次日 UTC 00:00
    daily_loss_limit_usd: float = 60.0 # 单日（UTC）净值回撤达 60 U 即熔断至次日 UTC 00:00
    maker_fee: float = MAKER_FEE
    taker_fee: float = TAKER_FEE
    stop_slippage: float = STOP_SLIPPAGE


@dataclass(frozen=True)
class SpikeSniperConfig:
    """玩法 2：爆量插针 + 订单流拐头高频狙击（绝不扛单）。"""

    initial_capital: float = INITIAL_CAPITAL
    order_notional: float = 300.0     # 单笔狙击名义金额（10x 杠杆占 30U 保证金）
    vol_spike_mult: float = 3.5       # 1m 成交额 >= 30m 均值的 3.5 倍
    price_spike_pct: float = 0.0120   # 1m 急速涨跌幅下限 >= 1.20%
    price_spike_atr_mult: float = 3.5 # 动态门槛：max(price_spike_pct, 3.5 * 60m ATR)
    trend_window_bars: int = 60       # 60m 趋势过滤窗口（单边强趋势中禁止逆势摸顶/抄底）
    trend_block_pct: float = 0.0150   # 60m 涨跌幅 >= ±1.50% 时屏蔽逆势方向狙击
    arm_ttl_sec: float = 90.0         # 发现爆量插针后最多观察 90 秒等待拐头
    confirm_window_sec: float = 20.0  # 20 秒订单流拐头确认窗口
    confirm_flow_flip: float = 0.20   # 砸盘后 FlowRatio >= +0.20 确认抄底（拉盘对称）
    entry_timeout_sec: float = 15.0   # Maker 进场单 15 秒未成交则撤单
    tp_pct: float = 0.0100            # +1.00% Maker 止盈（扣费后净盈亏比 ~1.55:1）
    sl_pct: float = 0.0050            # -0.50% Taker 硬止损
    max_hold_sec: float = 900.0       # 最长持仓 15 分钟强制平仓
    cooldown_sec: float = 60.0        # 平仓后冷却 60 秒
    maker_fee: float = MAKER_FEE
    taker_fee: float = TAKER_FEE
    stop_slippage: float = STOP_SLIPPAGE


@dataclass(frozen=True)
class LivePlay1Config:
    """玩法 1 (play1_cvd_mm) 主账户小资金逐仓实盘配置。"""

    mode: str = "DRY_RUN"             # "DRY_RUN" | "LIVE"
    symbol: str = SYMBOL
    margin_type: str = "ISOLATED"     # 逐仓：物理隔离主账户全仓保证金池
    leverage: int = 10                # 10x 逐仓（满仓 500U 仅锁 50U 保证金，强平距离 ~9% > 5% 硬止损）
    order_notional: float = 50.0      # 单份名义金额 50 U
    max_units: int = 10               # 最大库存 10 份（满仓 500 U 名义）
    atr_mult: float = 1.2
    min_half_spread: float = 0.0015   # 0.15% 最小半价差
    max_half_spread: float = 0.0060   # 0.60% 最大半价差
    skew_ratio: float = 0.25
    protect_max_units: int = 5        # 前 5 份轻仓成本价保护
    profit_floor: float = 0.0012      # 成本价 ± 0.12%
    heavy_min_edge_ratio: float = 0.5 # 重仓减仓单距中价最小缓冲比例（防刚加仓贴盘口割肉）
    cvd_window_sec: float = 60.0
    cvd_block_threshold: float = 0.35
    cvd_release_threshold: float = 0.25 # 迟滞防抖：触发 |Flow|>0.35 后需回落至 <0.25 才解除屏蔽
    trend_window_bars: int = 60       # 60m 慢趋势过滤窗口（防温水煮青蛙单边慢涨/慢跌套牢）
    trend_block_pct: float = 0.015    # 60m 累计涨跌幅 >= ±1.5% 时暂停逆势新开/加仓
    quote_refresh_sec: float = 60.0   # 60 秒重算周期（省单档：减少撤单率并保住盘口队列排位）
    quote_reprice_min_pct: float = 0.0010  # 0.10% 最小改价死区：低于此变动原地保留队列，大幅降撤单率
    stop_loss_pct: float = 0.05       # 5% 硬止损（交易所端 Algo STOP_MARKET + 本地双保险）
    stop_cooldown_sec: float = 7200.0 # 硬止损后冷却 2 小时
    daily_max_stops: int = 2          # UTC 单日最多 2 次硬止损
    daily_loss_limit_usd: float = 30.0 # 50U 单份等比缩放：UTC 单日亏 30U 熔断至次日 00:00
    reconcile_interval_sec: float = 5.0    # 5 秒轻量对账，消除 30 秒持仓同步盲区
    stop_modify_min_pct: float = 0.002
    min_avail_usdt: float = 20.0      # 可用余额低于 20U 时暂停新开/加仓（只允许减仓）
    binance_api_key: str = ""
    binance_api_secret: str = ""
    wecom_webhook_url: str = ""
    proxy: str = ""
    db_path: Path = LIVE_DB_PATH

    @property
    def is_live(self) -> bool:
        return self.mode.upper() == "LIVE"


def _read_env(path: Path = ENV_PATH) -> dict[str, str]:
    values = dotenv_values(path, interpolate=False, encoding="utf-8-sig") if path.is_file() else {}
    return {k: (v or "").strip() for k, v in values.items() if k}


def load_live_config(
    mode_override: str | None = None,
    env_path: Path = ENV_PATH,
) -> LivePlay1Config:
    file_env = _read_env(env_path)

    def get(name: str, default: str = "") -> str:
        return os.getenv(name, "").strip() or file_env.get(name, default).strip()

    def get_float(name: str, default: float) -> float:
        raw = get(name, "")
        try:
            return float(raw) if raw else default
        except ValueError:
            return default

    def get_int(name: str, default: int) -> int:
        raw = get(name, "")
        try:
            return int(raw) if raw else default
        except ValueError:
            return default

    raw_mode = (mode_override or get("ZEC_MICRO_MODE", "DRY_RUN")).upper()
    mode = "LIVE" if raw_mode == "LIVE" else "DRY_RUN"
    raw_db = get("ZEC_MICRO_LIVE_DB_PATH", "")
    db_path = Path(raw_db) if raw_db else LIVE_DB_PATH

    return LivePlay1Config(
        mode=mode,
        symbol=get("ZEC_MICRO_SYMBOL", SYMBOL).upper() or SYMBOL,
        margin_type=get("ZEC_MICRO_MARGIN_TYPE", "ISOLATED").upper() or "ISOLATED",
        leverage=max(1, get_int("ZEC_MICRO_LEVERAGE", 10)),
        order_notional=max(10.0, get_float("ZEC_MICRO_ORDER_NOTIONAL", 50.0)),
        max_units=max(1, get_int("ZEC_MICRO_MAX_UNITS", 10)),
        quote_refresh_sec=max(5.0, get_float("ZEC_MICRO_QUOTE_REFRESH_SEC", 60.0)),
        quote_reprice_min_pct=max(0.0, get_float("ZEC_MICRO_QUOTE_REPRICE_MIN_PCT", 0.0010)),
        stop_loss_pct=max(0.01, get_float("ZEC_MICRO_STOP_LOSS_PCT", 0.05)),
        stop_cooldown_sec=max(0.0, get_float("ZEC_MICRO_STOP_COOLDOWN_SEC", 7200.0)),
        daily_max_stops=max(1, get_int("ZEC_MICRO_DAILY_MAX_STOPS", 2)),
        daily_loss_limit_usd=max(5.0, get_float("ZEC_MICRO_DAILY_LOSS_LIMIT_USD", 30.0)),
        min_avail_usdt=max(0.0, get_float("ZEC_MICRO_MIN_AVAIL_USDT", 20.0)),
        binance_api_key=get("ZEC_MICRO_BINANCE_API_KEY") or get("BINANCE_API_KEY"),
        binance_api_secret=get("ZEC_MICRO_BINANCE_API_SECRET") or get("BINANCE_API_SECRET"),
        wecom_webhook_url=get("ZEC_MICRO_WECOM_WEBHOOK_URL") or get("WECOM_WEBHOOK_URL"),
        proxy=get("HTTPS_PROXY") or get("HTTP_PROXY"),
        db_path=db_path,
    )
