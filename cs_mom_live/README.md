# cs_mom_live — 方向 2（8h 截面动量轮动）模拟观察模块

> **策略定位**：基于币安 USDⓈ-M 永续滚动 30d 成交额 **Rank 15~45**（与 `eth-pulse` 的 ETH、`h3b_mr_live` 的 Top 12 物理错开），每 8h 按 14d 涨幅做多前 5、做空后 5 的市场中性轮动策略（满资金利用率，与主线日收益相关性 `r ≈ -0.08`）。

## 核心规则
- **调仓周期**：每 8 小时（UTC `00:00 / 08:00 / 16:00` 收盘后延迟 45 秒，即北京时间 `08:00 / 16:00 / 00:00`）。
- **选币与防换手**：取 `Rank 15~45`（上市满 30 天、剔除 ETH 与稳定币/商品合约），按 14d 涨幅排序，多 Top 5 + 空 Bottom 5；带排名缓冲带 `buf=5`（已在仓只要未跌出 Top 10 / Bottom 10 继续持有）。
- **风控**：空头屏蔽最近 8h 资金费率 `≤ -0.10%` 币种；每腿 `100 U` 名义（共 `1,000 U`），每 60s 监测标记价格并执行 `-20%` 单腿灾备硬止损。
- **通知**：复用 `.env` 的 `WECOM_WEBHOOK_URL`（可用 `CS_MOM_WECOM_WEBHOOK_URL` 覆盖），每次 8h 调仓与盘中 `-20%` 止损自动推送至企业微信。

## 常用命令
```powershell
# 查看当前持仓、历史平仓与净值汇总
uv run python -m cs_mom_live status

# 手动立即执行一次调仓评估
uv run python -m cs_mom_live once --force

# 常驻运行 DRY_RUN 模拟循环
uv run python -m cs_mom_live run
```
