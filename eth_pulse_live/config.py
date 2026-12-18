"""ETH 1m 脉冲质检实盘系统配置。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"

DATA_DIR = PACKAGE_DIR / "data"
DB_PATH = DATA_DIR / "eth_pulse_live.sqlite3"
RUNTIME_DIR = DATA_DIR / "runtime"
LOCK_PATH = RUNTIME_DIR / "worker.lock"

SYMBOL = "ETHUSDT"
BINANCE_URL = "https://fapi.binance.com"
DISPLAY_ZONE = ZoneInfo("Asia/Shanghai")

# 交易参数（全仓、10倍杠杆、自动适配单向/双向持仓、轻仓 0.1 / 普通仓 0.3）
MARGIN_TYPE = "CROSSED"
LEVERAGE = 10
NORMAL_QUANTITY = Decimal("0.3")
LIGHT_QUANTITY = Decimal("0.1")
TAKER_FEE_RATE = 0.0005
MAKER_FEE_RATE = 0.0002

# 1m 脉冲过滤阈值（信号当小时最大 |close - open| / open >= 0.5%）
PULSE_THRESHOLD = 0.005
MIN_1M_BARS_PER_HOUR = 55

# 灾难硬止损（默认 3% 盘中兜底 STOP_MARKET，按标记价格触发；设 0 可关闭）
DISASTER_STOP_PCT: float | None = 0.03

# 分批止盈 + 余半保本（两年样本外验证 2% 平半会伤急跌熊市胖尾，默认关闭；
# 如需启用可在 .env 设 ETH_PULSE_PARTIAL_TP_PCT=0.03，仅对 >=0.25 ETH 普通仓生效）
PARTIAL_TP_PCT: float | None = None
PARTIAL_TP_FRACTION: float = 0.5
PARTIAL_TP_MIN_QUANTITY: Decimal = Decimal("0.25")

# 调度与行情拉取参数
CLOSE_DELAY = timedelta(seconds=12)
LOOKBACK_1H_BARS = 600  # 25 天 1h K 线，满足 20 日线 + 72h 结构窗口
REQUEST_TIMEOUT = 12
DRY_RUN_INITIAL_EQUITY = 1000.0
DEFAULT_DASHBOARD_PORT = 8510


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str = "DRY_RUN"  # "DRY_RUN" | "LIVE"
    binance_api_key: str = ""
    binance_api_secret: str = ""
    wecom_webhook_url: str = ""
    news_enabled: bool = True
    news_ai_summary: bool = True
    ws_enabled: bool = True
    orderbook_enabled: bool = True
    binance_square_proxy: str = ""
    disaster_stop_pct: float | None = DISASTER_STOP_PCT
    partial_tp_pct: float | None = PARTIAL_TP_PCT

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

    raw_mode = (mode_override or get("ETH_PULSE_MODE", "DRY_RUN")).upper()
    mode = "LIVE" if raw_mode == "LIVE" else "DRY_RUN"

    news_enabled_raw = get("ETH_PULSE_NEWS_ENABLED", "1").lower()
    news_ai_raw = get("ETH_PULSE_NEWS_AI", "1").lower()
    ws_enabled_raw = get("ETH_PULSE_WS_ENABLED", "1").lower()
    orderbook_enabled_raw = get("ETH_PULSE_ORDERBOOK_ENABLED", "1").lower()
    stop_raw = get("ETH_PULSE_DISASTER_STOP_PCT", "")
    disaster_stop = DISASTER_STOP_PCT
    if stop_raw:
        try:
            val = float(stop_raw)
            disaster_stop = val if val > 0 else None
        except ValueError:
            disaster_stop = DISASTER_STOP_PCT

    tp_raw = get("ETH_PULSE_PARTIAL_TP_PCT", "")
    partial_tp = PARTIAL_TP_PCT
    if tp_raw:
        try:
            val = float(tp_raw)
            partial_tp = val if val > 0 else None
        except ValueError:
            partial_tp = PARTIAL_TP_PCT

    return RuntimeConfig(
        mode=mode,
        binance_api_key=get("BINANCE_API_KEY"),
        binance_api_secret=get("BINANCE_API_SECRET"),
        wecom_webhook_url=get("WECOM_WEBHOOK_URL"),
        news_enabled=news_enabled_raw not in {"0", "false", "no"},
        news_ai_summary=news_ai_raw not in {"0", "false", "no"},
        ws_enabled=ws_enabled_raw not in {"0", "false", "no"},
        orderbook_enabled=orderbook_enabled_raw not in {"0", "false", "no"},
        binance_square_proxy=get("BINANCE_SQUARE_NEWS_PROXY"),
        disaster_stop_pct=disaster_stop,
        partial_tp_pct=partial_tp,
    )
