from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TITLE = "ETH 结构回放器"
SYMBOL = "ETHUSDT"
MARKET_LABEL = "币安永续合约"
INTERVAL = "1h"
BAR_DURATION = timedelta(hours=int(INTERVAL.removesuffix("h")))
HISTORY_MONTHS = 12
REPLAY_MONTHS = 2
DISPLAY_ZONE = ZoneInfo("Asia/Shanghai")

BINANCE_URL = "https://fapi.binance.com"
PAGE_LIMIT = 499
REQUEST_ATTEMPTS = 3
REQUEST_TIMEOUT = 10

PROJECT_DIR = Path(__file__).resolve().parents[1]
CACHE_PATH = PROJECT_DIR / "data" / f"{SYMBOL}_{INTERVAL}.csv"
DEMO_PATH = PROJECT_DIR / "data" / f"demo_{INTERVAL}.csv"
CHART_BARS = 72
DAILY_CONTEXT_BARS = 20
BREAKOUT_LOOKBACK_BARS = 12
WINDOW_DRIFT_FRACTION = 0.08
RANGE_EDGE_FRACTION = 0.20
LEG_REVERSAL_FRACTION = 0.24
FAST_LEG_BARS = 3
FAST_LEG_MULTIPLIER = 2.5
