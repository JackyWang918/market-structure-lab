# eth_pulse_live — ETH 1m 脉冲质检实盘/模拟系统

独立运行于 `market-structure-lab/eth_pulse_live/`，与旧 `zec_replay` 数据与进程完全隔离。

## 策略与账户参数
- **标的**：币安 USDⓈ-M 永续 `ETHUSDT`
- **账户设置**：全仓（`CROSSED`）、`10x` 杠杆、单向持仓（One-way Mode）
- **仓位**：普通仓 `0.3 ETH`、轻仓 `0.1 ETH`
- **入场白名单（1h 形态 + 信号当小时 1m 脉冲 `|实体| ≥ 0.5%` 质检）**：
  1. `横盘收破下沿`（空）+ **有 1m 脉冲** → 顺日线/震荡 `0.3 ETH`，逆日线 `0.1 ETH`
  2. `两根强反弹`（多）+ **有 1m 脉冲** → `0.1 ETH`
  3. `急跌后急反抽`（多）+ **无 1m 脉冲** → `0.1 ETH`
- **新闻模块**：整点自动拉取美联储 RSS（含 FOMC 会议检测）与币安广场 ETH/加密/宏观新闻，并支持 DeepSeek 中文事件整理（新闻异常不阻塞交易）。
- **灾难硬止损**：默认启用 `ETH_PULSE_DISASTER_STOP_PCT=0.03`（开仓后自动挂 `-3%` 盘中 `STOP_MARKET` 兜底单，按标记价格 `MARK_PRICE` 触发，平仓自动撤单；在 `.env` 设为 `0` 可关闭）。
- **分批止盈 + 余半保本（方案 5 稳健均衡版）**：默认启用 `ETH_PULSE_PARTIAL_TP_PCT=0.02`，仅对 `0.3 ETH` 普通仓开仓后自动挂 `+2.0%` 限价平半单（`0.15 ETH`，`LIMIT GTC`）；整点对账检测到限价平半成交后，自动撤销旧 `-3%` 止损并为剩余 `0.15 ETH` 挂入场价保本止损单（在 `.env` 设为 `0` 可关闭）。

## 常用命令
```powershell
# 1. 立即执行一次 DRY_RUN 模拟评估（默认不发真实订单）
uv run python -m eth_pulse_live once --dry-run

# 2. 启动常驻 DRY_RUN 守护进程
uv run python -m eth_pulse_live run --dry-run

# 3. 启动监控看板（默认 http://127.0.0.1:8510）
uv run python -m eth_pulse_live dashboard

# 4. 一键后台启动（默认 DRY_RUN；确认无误后加 -Live 切实盘）
.\eth_pulse_live\start_eth_pulse.ps1
.\eth_pulse_live\start_eth_pulse.ps1 -Live

# 5. 查看当前状态
uv run python -m eth_pulse_live status
```
