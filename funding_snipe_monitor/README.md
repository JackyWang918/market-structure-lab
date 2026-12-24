# funding_snipe_monitor — 极端资金费率新加坡实盘执行与本地只读监控系统

基于 [extreme_funding_event_research_2026-12-21.md](../research/extreme_funding_event_research_2026-12-21.md) 结论，在新加坡服务器全市场实时监听 Binance 全部 U 本位永续合约（约 500+ 个）的预测资金费率并执行「资费反空」实盘策略（同时独立记录正费率副策略模拟观察）。

本地不再运行模拟守护进程，仅启动只读监控面板同步查看新加坡「资费反空·实盘」与「截面动量·SG模拟」两份快照。

## 一键启动本地只读监控面板

```powershell
powershell -ExecutionPolicy Bypass -File funding_snipe_monitor\start_funding_monitor.ps1
```

启动后访问：`http://127.0.0.1:8520`

## 常用命令

```powershell
# 启动本地只读监控面板
uv run python -m funding_snipe_monitor dashboard --port 8520

# 新加坡服务器实盘运行
uv run python -m funding_snipe_monitor run --live

# 查看守护状态
uv run python -m funding_snipe_monitor status
```

## 默认规则参数（可通过环境变量覆写）

| 环境变量 | 默认值 | 说明 |
|---|---:|---|
| `FS_WATCH_NEG_FR` | `-0.0030` | 负费率观察池阈值（`-0.30%`） |
| `FS_TRIGGER_NEG_FR` | `-0.0150` | 模拟反空触发阈值（`-1.50%`） |
| `FS_MIN_VOL_30M` | `5000000` | 结前 30m 成交额门槛（`500 万 U`） |
| `FS_HOLD_SEC` | `300` | 结算后持仓时长（`5 分钟`） |
| `FS_STOP_LOSS_PCT` | `0.05` | 盘中硬止损（`+5%`） |
| `FS_INITIAL_EQUITY` | `400` | 模拟盘初始本金（`400 U`） |
| `FS_NOTIONAL_RATIO` | `2.50` | 单笔名义仓位倍数（`2.5x` 净值，起始 `1000 U`） |
| `FS_DASHBOARD_PORT` | `8520` | 本地面板端口 |
