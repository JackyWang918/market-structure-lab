# h3b_mr_live — H3b 4h 顺势回调均值回归实盘/模拟系统

> **策略定位**：与新加坡服务器主线 `eth_pulse_live`（ETH 1m 脉冲趋势）近乎完全正交（日收益相关性 `r = +0.054`）的低频高胜率互补策略，纯规则、极轻量（内存 `< 25 MB`）。

## 策略与账户参数（动态 Top 12 扩容甜点档）
- **标的池**：每日自动刷新**过去 30 天日均成交额 Top 12** 高流动性 USDT 永续合约（要求上市满 30 天、30d 日均成交额 `≥ 1 亿 U`，强制排除 `ETHUSDT` 留给脉冲主线及稳定币/商品合约）；网络异常时自动回退至上次缓存或 `H3B_SYMBOLS` 兜底列表
- **判定周期**：4h K 线收盘（UTC `00/04/08/12/16/20` 点后延迟 25 秒评估）
- **入场规则**：
  - `close > EMA60` 且 `Z-Score <= -1.8` → **做多**
  - `close < EMA60` 且 `Z-Score >= +1.8` → **做空**
  - 同一根 4h K 线多币同时触发时，**按 `|Z-Score|` 降序择优开仓**
- **出场闭环（交易所原生双单）**：
  - 限价止盈单（`LIMIT GTC reduceOnly`）：锁定开仓时刻的 `MA20`
  - 原生硬止损单（`/fapi/v1/algoOrder` `STOP_MARKET` 按 `MARK_PRICE` 触发）：`2.0 × ATR14`（限幅 `2% ~ 8%`）
  - 72h 超时自动撤单并市价平仓；后台每 60s 对账清理残留挂单
- **反波动率定仓与并发风控**：全仓 `10x` 杠杆，单笔固定风险 **`R = 15 U`**（`H3B_RISK_USD=15`），单笔名义上限 `600 U`，总槽位 **`max_slots = 6`**，单边槽位上限 **`max_per_side = 3`**（封死大盘同向急跌/急拉扎堆亏损）。

## 常用命令
```powershell
# 1. 本地干跑一次（只拉公开 4h K 线，不发真实订单）
uv run python -m h3b_mr_live once --dry-run

# 2. 常驻模拟运行
uv run python -m h3b_mr_live run --dry-run

# 3. 常驻实盘运行
uv run python -m h3b_mr_live run --live

# 4. 查看当前持仓、历史成交与最近评估快照
uv run python -m h3b_mr_live status
```

## 可选 `.env` 环境变量覆盖
```ini
H3B_MODE=DRY_RUN
H3B_DYNAMIC_TOP_N=12
H3B_MIN_DAILY_VOL_USD=100000000
H3B_SYMBOLS=BTCUSDT,SOLUSDT,ZECUSDT
H3B_RISK_USD=15
H3B_MAX_NOTIONAL_USD=600
H3B_MAX_SLOTS=6
H3B_MAX_PER_SIDE=3
H3B_LEVERAGE=10
H3B_MARGIN_TYPE=CROSSED
```
