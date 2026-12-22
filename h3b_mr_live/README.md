# h3b_mr_live — H3b 4h 顺势回调均值回归实盘/模拟系统

> **策略定位**：与新加坡服务器主线 `eth_pulse_live`（ETH 1m 脉冲趋势）近乎完全正交（日收益相关性 `r = +0.054`）的低频高胜率互补策略，纯规则、极轻量（内存 `< 25 MB`）。

## 策略与账户参数（400 U 实盘默认）
- **标的池（按优先级）**：`BTCUSDT > SOLUSDT > ZECUSDT`（已剔除 `ETH` 避免与脉冲主线撞仓、剔除收益偏薄的 `BNB`）
- **判定周期**：4h K 线收盘（UTC `00/04/08/12/16/20` 点后延迟 15 秒评估）
- **入场规则**：
  - `close > EMA60` 且 `Z-Score <= -1.8` → **做多**
  - `close < EMA60` 且 `Z-Score >= +1.8` → **做空**
- **出场闭环（交易所原生双单）**：
  - 限价止盈单（`LIMIT GTC reduceOnly`）：锁定开仓时刻的 `MA20`
  - 原生硬止损单（`/fapi/v1/algoOrder` `STOP_MARKET` 按 `MARK_PRICE` 触发）：`2.0 × ATR14`（限幅 `2% ~ 8%`）
  - 72h 超时自动撤单并市价平仓；后台每 60s 对账清理残留挂单
- **反波动率定仓**：全仓 `10x` 杠杆，单笔固定风险 **`R = 10 U`**（`H3B_RISK_USD=10`），单笔名义上限 `400 U`，最多同时持有 **`2` 个币**（`H3B_MAX_SLOTS=2`）。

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
H3B_SYMBOLS=BTCUSDT,SOLUSDT,ZECUSDT
H3B_RISK_USD=10
H3B_MAX_NOTIONAL_USD=400
H3B_MAX_SLOTS=2
H3B_LEVERAGE=10
H3B_MARGIN_TYPE=CROSSED
```
