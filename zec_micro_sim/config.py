"""策略与模拟盘配置。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
DATA_DIR = MODULE_DIR / "data"
DB_PATH = DATA_DIR / "zec_micro_sim.sqlite3"

SYMBOL = "ZECUSDT"
FAPI_BASE = "https://fapi.binance.com"
WS_PUBLIC_URL = "wss://fstream.binance.com/public/stream?streams=zecusdt@bookTicker"
WS_MARKET_URL = "wss://fstream.binance.com/market/stream?streams=zecusdt@aggTrade"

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
    atr_mult: float = 4.0
    min_half_spread: float = 0.0030   # 0.30% 最小半价差
    max_half_spread: float = 0.0150   # 1.50% 最大半价差
    skew_ratio: float = 0.2
    protect_max_units: int = 5        # 前 5 份轻仓成本价保护
    profit_floor: float = 0.0008      # 保护线：成本价 ± 0.08%
    cvd_window_sec: float = 60.0      # 60 秒主动买卖净流入窗口
    cvd_block_threshold: float = 0.30 # |FlowRatio| > 0.30 时暂停逆势开仓
    quote_refresh_sec: float = 5.0    # 每 5 秒重算挂单价
    stop_loss_pct: float = 0.05       # 5% 硬止损（相对持仓均价）
    maker_fee: float = MAKER_FEE
    taker_fee: float = TAKER_FEE
    stop_slippage: float = STOP_SLIPPAGE


@dataclass(frozen=True)
class SpikeSniperConfig:
    """玩法 2：爆量插针 + 订单流拐头高频狙击（绝不扛单）。"""

    initial_capital: float = INITIAL_CAPITAL
    order_notional: float = 300.0     # 单笔狙击名义金额（10x 杠杆占 30U 保证金）
    vol_spike_mult: float = 3.0       # 1m 成交额 >= 30m 均值的 3 倍
    price_spike_pct: float = 0.0080   # 1m 急速涨跌幅 >= 0.80%
    arm_ttl_sec: float = 90.0         # 发现爆量插针后最多观察 90 秒等待拐头
    confirm_window_sec: float = 20.0  # 20 秒订单流拐头确认窗口
    confirm_flow_flip: float = 0.15   # 砸盘后 FlowRatio >= +0.15 确认抄底（拉盘对称）
    entry_timeout_sec: float = 30.0   # Maker 进场单 30 秒未成交则撤单
    tp_pct: float = 0.0060            # +0.60% Maker 止盈
    sl_pct: float = 0.0050            # -0.50% Taker 硬止损
    max_hold_sec: float = 900.0       # 最长持仓 15 分钟强制平仓
    cooldown_sec: float = 60.0        # 平仓后冷却 60 秒
    maker_fee: float = MAKER_FEE
    taker_fee: float = TAKER_FEE
    stop_slippage: float = STOP_SLIPPAGE
