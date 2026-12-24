"""配置加载模块（完全独立于 eth_pulse_live，仅复用 .env 中的凭据配置）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BJ_TZ = ZoneInfo("Asia/Shanghai")
PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
DEFAULT_DATA_DIR = PACKAGE_DIR / "data"


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_schedule_times(raw: str | None) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return ("09:30", "14:45")
    items: list[str] = []
    for part in raw.split(","):
        val = part.strip()
        if not val:
            continue
        hh, mm = val.split(":", 1)
        items.append(f"{int(hh):02d}:{int(mm):02d}")
    return tuple(items) if items else ("09:30", "14:45")


@dataclass(frozen=True)
class GoldMonitorConfig:
    symbol: str
    wecom_webhook_url: str
    deepseek_api_key: str
    deepseek_model: str
    deepseek_proxy_mode: str
    ai_enabled: bool
    schedule_times: tuple[str, ...]
    data_dir: Path
    lookback_days: int = 20
    request_timeout_sec: int = 12
    ai_timeout_sec: int = 35
    news_lookback_hours: int = 24
    news_max_items_for_ai: int = 40

    @property
    def kline_csv_path(self) -> Path:
        return self.data_dir / "kline_daily.csv"

    @property
    def briefings_jsonl_path(self) -> Path:
        return self.data_dir / "briefings.jsonl"

    @property
    def state_json_path(self) -> Path:
        return self.data_dir / "state.json"


def load_config(
    env_file: Path | None = None,
    *,
    data_dir: Path | None = None,
) -> GoldMonitorConfig:
    """从 .env 与环境变量加载配置。"""
    target_env = env_file or (PROJECT_ROOT / ".env")
    if target_env.exists():
        load_dotenv(target_env, override=False)

    symbol = (os.getenv("GOLD_SYMBOL") or "sh518880").strip().lower()
    wecom_webhook = (
        os.getenv("GOLD_WECOM_WEBHOOK_URL", "").strip()
        or os.getenv("WECOM_WEBHOOK_URL", "").strip()
    )
    deepseek_api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    deepseek_model = (
        os.getenv("GOLD_AI_MODEL", "").strip()
        or os.getenv("DEEPSEEK_MODEL", "").strip()
        or "deepseek-chat"
    )
    deepseek_proxy_mode = (
        os.getenv("DEEPSEEK_PROXY_MODE", "").strip().lower() or "system"
    )
    ai_enabled = _parse_bool(os.getenv("GOLD_AI_ENABLED"), default=True)
    schedule_times = _parse_schedule_times(os.getenv("GOLD_SCHEDULE_TIMES"))
    resolved_data_dir = Path(
        data_dir or os.getenv("GOLD_DATA_DIR") or DEFAULT_DATA_DIR
    )

    return GoldMonitorConfig(
        symbol=symbol,
        wecom_webhook_url=wecom_webhook,
        deepseek_api_key=deepseek_api_key,
        deepseek_model=deepseek_model,
        deepseek_proxy_mode=deepseek_proxy_mode,
        ai_enabled=ai_enabled,
        schedule_times=schedule_times,
        data_dir=resolved_data_dir,
    )
