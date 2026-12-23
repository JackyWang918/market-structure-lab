# eth_pulse_live — 「脉冲主线」ETH 1m 脉冲质检实盘/模拟系统

> **策略简称**：**脉冲主线**（新加坡服务器实盘运行的 `COMBO_B2` 主策略）。

独立运行于 `market-structure-lab/eth_pulse_live/`，与旧 `zec_replay` 数据与进程完全隔离。

## 策略与账户参数
- **标的**：币安 USDⓈ-M 永续 `ETHUSDT`
- **账户设置**：全仓（`CROSSED`）、`10x` 杠杆、单向持仓（One-way Mode）
- **仓位**：普通仓 `1.0 ETH`、轻仓 `0.5 ETH`
- **入场白名单（COMBO_B2：1h 结构 + 1m 脉冲 `≥ 0.5%` 质检）**：
  1. `横盘收破下沿`（空）+ **当小时有 1m 脉冲 + 日线非向上** → `1.0 ETH`（日线整体向上时屏蔽逆势空）
  2. `两根强反弹`（多）+ **当小时有 1m 脉冲** → F2 动态定仓（失效位距离 `≤ 2.5%` 开 `1.0 ETH`，`> 2.5%` 降轻仓 `0.5 ETH`）
  3. `脉冲回踩确认`（多）+ **上小时收阳且有向上 1m 脉冲 + 本小时回踩不破上小时中位且收盘守位 + 日线非跌** → `1.0 ETH`
- **新闻模块**：整点自动拉取美联储 RSS（含 FOMC 会议检测）与币安广场 ETH/加密/宏观新闻，并支持 DeepSeek 中文事件整理（新闻异常不阻塞交易）。
- **灾难硬止损**：默认启用 `ETH_PULSE_DISASTER_STOP_PCT=0.03`（开仓后自动挂 `-3%` 盘中 `STOP_MARKET` 兜底单，按标记价格 `MARK_PRICE` 触发，平仓自动撤单；在 `.env` 设为 `0` 可关闭）。
- **分批止盈 + 余半保本（可选开关）**：默认关闭（两年样本外验证 `2%` 平半在急跌行情会砍胖尾）；如需启用可在 `.env` 设置 `ETH_PULSE_PARTIAL_TP_PCT=0.03`，仅对 `1.0 ETH` 普通仓生效。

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
