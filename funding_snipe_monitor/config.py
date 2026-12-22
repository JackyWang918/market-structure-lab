"""极端资金费率监听与模拟成交配置。"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from zoneinfo import ZoneInfo

PACKAGE_DIR = Path(__file__).resolve().parent
DATA_DIR = PACKAGE_DIR / "data"
DB_PATH = DATA_DIR / "monitor.sqlite3"
DISPLAY_ZONE = ZoneInfo("Asia/Shanghai")

FAPI_BASE = "https://fapi.binance.com"


@dataclass(frozen=True)
class MonitorConfig:
    # 观察池与触发阈值
    watch_neg_fr: float = -0.0030       # <= -0.30% 进入负费率观察池
    watch_pos_fr: float = 0.0030        # >= +0.30% 进入正费率对照观察池
    trigger_neg_fr: float = -0.0150     # <= -1.50% 触发模拟反空
    min_vol_30m_usdt: float = 5_000_000.0  # 结前 30m 成交额 >= 500 万 U（防极薄僵尸盘口）

    # 进出场窗口与风控
    entry_window_max_sec: int = 65      # 距结算 <= 65s（约 XX:58:55）允许开仓
    entry_window_min_sec: int = 20      # 距结算 >= 20s（约 XX:59:40）截止开仓，避免错过结算
    hold_after_settle_sec: int = 300    # 结算后持仓 5 分钟（300s）平仓
    stop_loss_pct: float = 0.05         # 盘中 +5% 硬止损（按实时 ask1 检查）

    # 模拟账户与成本参数
    initial_equity_usdt: float = 1000.0
    position_notional_ratio: float = 0.50  # 单笔名义仓位 = 账户净值 × 0.5x（轻仓控回撤）
    max_concurrent_positions: int = 3      # 同整点最多同时开 3 笔
    taker_fee_rate: float = 0.0005         # 单边 Taker 0.05%（双边 0.10%，盘口点差已通过 bid1/ask1 真实计入）

    # 轮询节奏
    scan_interval_sec: int = 15            # 常规全市场扫描间隔
    fast_poll_sec: int = 2                 # 临近结算或有持仓时的快速轮询间隔
    dashboard_port: int = 8520


def load_config() -> MonitorConfig:
    return MonitorConfig(
        watch_neg_fr=float(os.getenv("FS_WATCH_NEG_FR", "-0.0030")),
        watch_pos_fr=float(os.getenv("FS_WATCH_POS_FR", "0.0030")),
        trigger_neg_fr=float(os.getenv("FS_TRIGGER_NEG_FR", "-0.0150")),
        min_vol_30m_usdt=float(os.getenv("FS_MIN_VOL_30M", "5000000")),
        hold_after_settle_sec=int(os.getenv("FS_HOLD_SEC", "300")),
        stop_loss_pct=float(os.getenv("FS_STOP_LOSS_PCT", "0.05")),
        initial_equity_usdt=float(os.getenv("FS_INITIAL_EQUITY", "1000")),
        position_notional_ratio=float(os.getenv("FS_NOTIONAL_RATIO", "0.50")),
        max_concurrent_positions=int(os.getenv("FS_MAX_CONCURRENT", "3")),
        dashboard_port=int(os.getenv("FS_DASHBOARD_PORT", "8520")),
    )
