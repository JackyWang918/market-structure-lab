# 黄金 ETF（518880）价格位置监测与 AI 新闻简报

完全独立于 `eth_pulse_live` 的轻量工具，面向个人现货定投/波段决策：
- **每天两次定时简报**：默认工作日 **11:15**（午盘前 15 分钟）和 **14:45**（尾盘前 15 分钟）推送企业微信；法定节假日通过行情日期自动识别休市，不误发。
- **价格位置定位**：实时价 + 近 20 个交易日区间分位 + 距 20 日高点回撤 + MA5/MA20 均线乖离 + 国际金价（伦敦金 `hf_XAU` / 纽约金 `hf_GC`）。
- **择时信号（MA60 + 隔夜 GVZ 双排雷）**：自动拉取隔夜美股 `^GVZ`（60 交易日分位）与 `GLD` 7 日已实现波动率 `RV7`，结合 `518880` 实时价与 `MA60` 季线，给出 **0% 空仓 / 50% 半仓 / 100% 满仓** 目标仓位建议（外盘拉取异常时优雅降级，不阻断简报推送）。
- **AI 新闻解读**：自动抓取新浪 7x24 与金十公开快讯，交给 DeepSeek 过滤噪音并输出「偏多/偏空/中性/暂无重大消息」情绪判断与要点。
- **全量数据落盘可回溯**：日 K 历史与每次简报快照（含原始新闻与 AI 分析）全部持久化到本地 `gold_etf_monitor/data/`。

## 快速测试

```powershell
# 1. 试跑一次（含实时行情、日K落盘、AI新闻解读，仅在终端打印，不发企业微信）
uv run python -m gold_etf_monitor --once --dry-run

# 2. 发送一条企业微信连通性测试
uv run python -m gold_etf_monitor --test-notify

# 3. 正式执行一次并推送企业微信（周末/节假日调试可加 --force）
uv run python -m gold_etf_monitor --once
```

## Windows 本机自动运行（推荐：任务计划程序）

一键注册工作日 `11:15` 与 `14:45` 定时任务（跑完即退，零常驻内存占用）：

```powershell
.\gold_etf_monitor\register_windows_tasks.ps1
```

需要取消时执行：

```powershell
.\gold_etf_monitor\register_windows_tasks.ps1 -Unregister
```

如果更习惯开着终端常驻运行，也可以直接执行：

```powershell
.\gold_etf_monitor\start_gold_monitor.ps1
```

## 环境变量（`.env` 可选配置）

- `GOLD_WECOM_WEBHOOK_URL`：独立企业微信机器人地址（留空默认回退到 `WECOM_WEBHOOK_URL`）
- `GOLD_SYMBOL`：默认 `sh518880`
- `GOLD_AI_ENABLED`：默认 `1`（设为 `0` 关闭 AI 解读）
- `GOLD_AI_MODEL`：默认回退 `DEEPSEEK_MODEL`（再回退 `deepseek-chat`）
- `GOLD_SCHEDULE_TIMES`：常驻模式触发时刻，默认 `11:15,14:45`

## 数据落盘与回溯文件

位于 `gold_etf_monitor/data/`（已加入 `.gitignore`）：
- `kline_daily.csv`：按日期去重合并的 `518880` 日 K（OHLCV），当日采用 3 位小数实时精度。
- `briefings.jsonl`：每次运行的完整 JSON 快照，包含 `quote`、`position`、`intl_gold`、`raw_news`、`ai_analysis`、`message`、`status`，可直接用于后续复盘。
- `state.json`：当日槽位去重记录（防止同日同一时段重复推送）。
