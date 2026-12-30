"""极端资金费率监听与模拟/实盘执行配置。"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"
DATA_DIR = PACKAGE_DIR / "data"
DB_PATH = DATA_DIR / "monitor.sqlite3"
DISPLAY_ZONE = ZoneInfo("Asia/Shanghai")

FAPI_BASE = "https://fapi.binance.com"


@dataclass(frozen=True)
class MonitorConfig:
    # 运行模式："DRY_RUN"（本地模拟观察）| "LIVE"（新加坡实盘小额）
    mode: str = "DRY_RUN"

    # 观察池与触发阈值
    watch_neg_fr: float = -0.0030          # <= -0.30% 进入负费率观察池
    watch_pos_fr: float = 0.0030           # >= +0.30% 进入正费率对照观察池
    trigger_neg_fr: float = -0.0150        # <= -1.50% 触发反空
    min_vol_30m_usdt: float = 5_000_000.0  # 结前 30m 成交额 >= 500 万 U

    # 正费率镜像副策略（严格仅 DRY_RUN 模拟观察，绝不触碰实盘下单）
    enable_pos_dryrun: bool = True         # 是否启用正费率付费做多逼空模拟记录
    trigger_pos_fr: float = 0.0075         # >= +0.75% 触发模拟开多
    pos_min_vol_30m_usdt: float = 2_000_000.0  # 结前 30m 成交额 >= 200 万 U
    pos_dryrun_notional_usdt: float = 100.0    # 固定 100U 模拟名义（独立记账，不混入主线净值）

    # 进出场窗口与风控
    entry_window_max_sec: int = 65         # 距结算 <= 65s（约 XX:58:55）允许开仓
    entry_window_min_sec: int = 20         # 距结算 >= 20s（约 XX:59:40）截止开仓
    hold_after_settle_sec: int = 300       # 结算后持仓 5 分钟（300s）平仓
    stop_loss_pct: float = 0.05            # 盘中 +5% 硬止损
    max_concurrent_positions: int = 5      # 同整点最多同时开 5 笔
    blacklist_symbols: tuple[str, ...] = ("ETHUSDT", "BTCUSDT")  # 隔离 ETH 主线与 BTC（ZEC 实盘已停，已解除屏蔽）

    # 模拟盘口径（DRY_RUN）
    initial_equity_usdt: float = 400.0
    position_notional_ratio: float = 2.50  # DRY_RUN 单笔名义 = 净值 × 2.5x
    taker_fee_rate: float = 0.0005         # 单边 Taker 0.05%

    # 实盘小额口径（LIVE：风险降 10 倍，固定单笔 100U 名义 + 逐仓 5x 占 20U 保证金）
    live_notional_usdt: float = 100.0
    live_max_notional_usdt: float = 120.0  # 硬顶上限保护
    live_leverage: int = 5
    live_margin_type: str = "ISOLATED"
    live_min_avail_usdt: float = 250.0     # 主账户 P3 优先级：留底 250U，资金宽裕时再参与极端负资费反空

    # 凭证与推送
    binance_api_key: str = ""
    binance_api_secret: str = ""
    wecom_webhook_url: str = ""

    # 轮询节奏
    scan_interval_sec: int = 10
    fast_poll_sec: int = 2
    dashboard_port: int = 8520

    @property
    def is_live(self) -> bool:
        return self.mode.upper() == "LIVE"


def _read_env_val(file_env: dict[str, str | None], key: str, default: str = "") -> str:
    val = os.getenv(key)
    if val is not None and val != "":
        return val
    fval = file_env.get(key)
    return fval if fval not in (None, "") else default


def load_config(mode_override: str | None = None) -> MonitorConfig:
    file_env = dotenv_values(ENV_PATH) if ENV_PATH.is_file() else {}
    mode = (mode_override or _read_env_val(file_env, "FS_MODE", "DRY_RUN")).upper()
    if mode not in ("DRY_RUN", "LIVE"):
        mode = "DRY_RUN"

    wecom = _read_env_val(file_env, "FS_WECOM_WEBHOOK_URL") or _read_env_val(file_env, "WECOM_WEBHOOK_URL")

    return MonitorConfig(
        mode=mode,
        watch_neg_fr=float(_read_env_val(file_env, "FS_WATCH_NEG_FR", "-0.0030")),
        watch_pos_fr=float(_read_env_val(file_env, "FS_WATCH_POS_FR", "0.0030")),
        trigger_neg_fr=float(_read_env_val(file_env, "FS_TRIGGER_NEG_FR", "-0.0150")),
        min_vol_30m_usdt=float(_read_env_val(file_env, "FS_MIN_VOL_30M", "5000000")),
        enable_pos_dryrun=_read_env_val(file_env, "FS_ENABLE_POS_DRYRUN", "1").lower() in ("1", "true", "yes", "on"),
        trigger_pos_fr=float(_read_env_val(file_env, "FS_TRIGGER_POS_FR", "0.0075")),
        pos_min_vol_30m_usdt=float(_read_env_val(file_env, "FS_POS_MIN_VOL_30M", "2000000")),
        pos_dryrun_notional_usdt=float(_read_env_val(file_env, "FS_POS_DRYRUN_NOTIONAL_USDT", "100")),
        hold_after_settle_sec=int(_read_env_val(file_env, "FS_HOLD_SEC", "300")),
        stop_loss_pct=float(_read_env_val(file_env, "FS_STOP_LOSS_PCT", "0.05")),
        max_concurrent_positions=int(_read_env_val(file_env, "FS_MAX_CONCURRENT", "5")),
        initial_equity_usdt=float(_read_env_val(file_env, "FS_INITIAL_EQUITY", "400")),
        position_notional_ratio=float(_read_env_val(file_env, "FS_NOTIONAL_RATIO", "2.50")),
        live_notional_usdt=float(_read_env_val(file_env, "FS_LIVE_NOTIONAL_USDT", "100")),
        live_leverage=int(_read_env_val(file_env, "FS_LIVE_LEVERAGE", "5")),
        live_min_avail_usdt=float(_read_env_val(file_env, "FS_LIVE_MIN_AVAIL_USDT", "250")),
        binance_api_key=_read_env_val(file_env, "BINANCE_API_KEY"),
        binance_api_secret=_read_env_val(file_env, "BINANCE_API_SECRET"),
        wecom_webhook_url=wecom,
        dashboard_port=int(_read_env_val(file_env, "FS_DASHBOARD_PORT", "8520")),
    )
