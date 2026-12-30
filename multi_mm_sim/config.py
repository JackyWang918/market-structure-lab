"""多币种轻量级 CVD 做市模拟盘配置（方案 B：降杠杆 + 宽价差 + 宽止损 + 24h 冷却）。"""

from __future__ import annotations

from pathlib import Path

from zec_micro_sim.config import CvdMakerConfig, MAKER_FEE, STOP_SLIPPAGE, TAKER_FEE

MODULE_DIR = Path(__file__).resolve().parent
DATA_DIR = MODULE_DIR / "data"
DB_PATH = DATA_DIR / "multi_mm_sim.sqlite3"

FAPI_BASE = "https://fapi.binance.com"
WS_PUBLIC_BASE = "wss://fstream.binance.com/public/stream?streams="
WS_MARKET_BASE = "wss://fstream.binance.com/market/stream?streams="

# 五维体检 + 低相关性筛选出的 6 币黄金做市池（平均两两日收益相关性 ~0.56）
DEFAULT_SYMBOLS: tuple[str, ...] = (
    "HYPEUSDT",
    "SOLUSDT",
    "APTUSDT",
    "ONDOUSDT",
    "TAOUSDT",
    "LTCUSDT",
)

INITIAL_CAPITAL_PER_COIN = 500.0


def build_default_maker_config() -> CvdMakerConfig:
    """方案 B（稳健 2x 档：单币 500U 本金、100U/份、12% 宽止损、24h 冷却）。"""
    return CvdMakerConfig(
        initial_capital=INITIAL_CAPITAL_PER_COIN,
        order_notional=100.0,          # 单份 100U，满仓 10 份 = 1000U 名义（500U 本金对应 2.0x 上限）
        max_units=10,
        atr_mult=2.5,                  # 动态半价差 = 2.5x 60m ATR
        min_half_spread=0.0050,        # 0.50% 最小半价差（过滤贴盘口逆向选择毒流）
        max_half_spread=0.0150,        # 1.50% 最大半价差
        skew_ratio=0.25,
        protect_max_units=5,           # 前 5 份轻仓成本价保护
        profit_floor=0.0012,
        heavy_min_edge_ratio=0.5,
        cvd_window_sec=60.0,
        cvd_block_threshold=0.35,      # 实时 1m 主动买卖净流入比避雷针
        trend_window_bars=60,
        trend_block_pct=0.015,         # 60m 慢趋势过滤
        quote_refresh_sec=60.0,        # 60s 重挂，贴近实盘低撤单率
        stop_loss_pct=0.12,            # 12% 宽止损：躲开日常波动误杀，只截断真单边
        stop_cooldown_sec=86400.0,     # 触发硬止损后强制冷却 24 小时，躲避连环暴动
        daily_max_stops=2,
        daily_loss_limit_usd=160.0,    # 100U 单份等比缩放：单日亏 160U 熔断至次日 UTC 00:00
        maker_fee=MAKER_FEE,
        taker_fee=TAKER_FEE,
        stop_slippage=STOP_SLIPPAGE,
    )


def build_book_ws_url(symbols: tuple[str, ...] = DEFAULT_SYMBOLS) -> str:
    """盘口组合流（public/stream）：所有币种共用 1 条 bookTicker 连接。"""
    return WS_PUBLIC_BASE + "/".join(f"{sym.lower()}@bookTicker" for sym in symbols)


def build_kline_ws_url(symbols: tuple[str, ...] = DEFAULT_SYMBOLS) -> str:
    """1m K 线组合流（market/stream）：所有币种共用 1 条 kline_1m 连接（内置实时 taker_buy_quote）。"""
    return WS_MARKET_BASE + "/".join(f"{sym.lower()}@kline_1m" for sym in symbols)
