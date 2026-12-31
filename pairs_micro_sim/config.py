"""Configuration for 22-pair real-time orderbook Maker pairs simulator."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
DATA_DIR = MODULE_DIR / "data"
DB_PATH = DATA_DIR / "pairs_micro_sim.sqlite3"

FAPI_BASE = "https://fapi.binance.com"
WS_PUBLIC_BASE = "wss://fstream.binance.com/public/stream"
WS_MARKET_BASE = "wss://fstream.binance.com/market/stream"

# Full 22-pair universe (12 baseline + 10 screened high-liquidity fast-reverting pairs)
PAIRS: tuple[tuple[str, str, str], ...] = (
    ("XRPUSDT", "XLMUSDT", "Payment"),
    ("ARBUSDT", "OPUSDT", "ETH_L2"),
    ("SUIUSDT", "APTUSDT", "Move_L1"),
    ("DOGEUSDT", "1000SHIBUSDT", "Meme_A"),
    ("DOGEUSDT", "1000PEPEUSDT", "Meme_B"),
    ("ETHUSDT", "LDOUSDT", "ETH_Stake"),
    ("AAVEUSDT", "UNIUSDT", "ETH_DeFi"),
    ("ETHUSDT", "SOLUSDT", "Major_L1"),
    ("BTCUSDT", "ETHUSDT", "Big2"),
    ("SOLUSDT", "SUIUSDT", "Next_L1"),
    ("AVAXUSDT", "NEARUSDT", "Alt_L1"),
    ("WIFUSDT", "1000BONKUSDT", "Sol_Meme"),
    ("BNBUSDT", "ETHUSDT", "Exchange_L1"),
    ("LINKUSDT", "AAVEUSDT", "DeFi_Blue"),
    ("LINKUSDT", "AVAXUSDT", "Infra_L1"),
    ("AVAXUSDT", "DOTUSDT", "Old_L1_B"),
    ("ADAUSDT", "DOTUSDT", "Old_L1_A"),
    ("ADAUSDT", "XRPUSDT", "Old_Cap"),
    ("INJUSDT", "SEIUSDT", "Orderbook_L1"),
    ("SEIUSDT", "SUIUSDT", "Fast_L1"),
    ("SOLUSDT", "AVAXUSDT", "Alt_Major"),
    ("LTCUSDT", "BCHUSDT", "POW_Pay"),
)

SYMBOLS: tuple[str, ...] = tuple(sorted({s for a, b, _ in PAIRS for s in (a, b)}))

INITIAL_CAPITAL = 2000.0
GROSS_NOTIONAL = 1000.0
MAKER_FEE = 0.0002        # 0.02% Binance USD-M Futures regular Maker
TAKER_FEE = 0.0005        # 0.05% Binance USD-M Futures regular Taker
STOP_SLIPPAGE = 0.0003    # 0.03% extra slippage on emergency SL / time-stop exits


def build_public_ws_url(symbols: tuple[str, ...] = SYMBOLS) -> str:
    streams = "/".join(f"{s.lower()}@bookTicker" for s in symbols)
    return f"{WS_PUBLIC_BASE}?streams={streams}"


def build_market_ws_url(symbols: tuple[str, ...] = SYMBOLS) -> str:
    streams = "/".join(f"{s.lower()}@kline_5m" for s in symbols)
    return f"{WS_MARKET_BASE}?streams={streams}"


@dataclass(frozen=True)
class PairsSimConfig:
    """Shared frozen signal & risk config for A/B dual ledgers."""

    initial_capital: float = INITIAL_CAPITAL
    gross_notional: float = GROSS_NOTIONAL
    max_concurrent_pairs: int = 6
    window_bars: int = 144            # 12h of 5m closed bars
    entry_z: float = 3.5              # Z >= 3.5 gives ~4-7 signals/day across 22 pairs
    exit_z: float = 0.0               # Revert to spread mean
    min_expected_move: float = 0.006  # Min gross return >= 0.60% on 1,000 U
    hard_stop_pct: float = 0.012      # -1.2% hard stop on 1,000 U gross (-12 U, down from -20 U)
    max_hold_sec: float = 28800.0     # 8h time stop (avoids 12h+ rolling-mean drift fake TP)
    cooldown_sec: float = 7200.0      # 2h cooldown after stop-loss / time-stop / mean-drift exit
    maker_timeout_sec: float = 30.0   # Cancel unfilled Post-Only Maker after 30s
    maker_cancel_z_drop: float = 0.5  # Cancel entry Maker if |z_live| drops below entry_z - 0.5
    hedge_delay_ms: int = 400         # 400ms realistic delay between Maker fill & Taker hedge
    maker_fee: float = MAKER_FEE
    taker_fee: float = TAKER_FEE
    stop_slippage: float = STOP_SLIPPAGE
    beta_min: float = 0.3
    beta_max: float = 3.0
    funding_poll_sec: float = 300.0
    flat_eval_throttle_ms: int = 250  # Throttle flat-pair tick evals to 250ms (0 throttle when pending/open)
