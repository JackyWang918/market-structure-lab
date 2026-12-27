# donchian_short_live — 1h 山寨破位纯空 + ETH DVOL 双排雷模拟观察模块

> **策略定位**：基于 [donchian_1h_phase2_5y_audit_2026-12-25.md](../research/dir2_high_freq_rotation/donchian_1h_phase2_5y_audit_2026-12-25.md) 5 年 95 币纯样本外审计结论，纯公开行情零 API Key 需求，作为全账户的「山寨破位空头保险 + 右尾补充腿」模拟观察。

## 核心规则
- **币种隔离**：滚动 30d 成交额 Top 30 USDT 永续合约（上市满 30 天，每 4 小时刷新币池缓存），硬性剔除实盘主线 4 币（`ETHUSDT / BTCUSDT / SOLUSDT / ZECUSDT`）及稳定币/商品/指数合约。
- **ETH 宏观双排雷门控**：复用 `eth_pulse_live.dvol_gate`，要求 `ETH DVOL < 60d P75` 且 `DVOL >= RV7`；Deribit API 不可达时自动降级为纯本地 `ETH RV7 < 60d P70`。
- **入场（每小时整点 +35s 扫描刚收盘 1h K 线）**：
  1. 4h 顺势空头：最新已收盘 `4h close < 4h EMA60`；
  2. 破位下沿：`1h close < 前 20h 最低价`（`DONCHIAN_LEN=20`）；
  3. 放量确认：`1h 成交额 >= 1.5x 近 24h 均量`；
  4. 主动砸盘：`1h Taker Buy Ratio <= 44%`（主动卖盘占比 ≥ 56%）。
- **仓位与防拥挤**：虚拟本金 `5,000 U`，最多同时持有 `20 槽`空单（单槽 `200 U` / 5x 占 `40 U` 保证金，总敞口上限 `4,000 U` / 保证金 `800 U`），同小时最多新开 `20 币`（按放量倍数降序，直到满 20 槽）。
- **出场（60s 盘中轮询 + 整点 1h K 线校验）**：初始硬止损 `入场价 + 2.0 × ATR14`，随新低自动下移移动止损至 `最低价 + 3.5 × ATR14`（`DONCHIAN_TRAIL_ATR=3.5`，止损单模拟额外 `+0.10%` 滑点，双边 Taker 费 `0.10%`），最长持仓 `72h` 强制平仓；整点 8h 自动按实时费率结算模拟资金费。
- **通知**：复用 `.env` 的 `WECOM_WEBHOOK_URL`（可用 `DONCHIAN_WECOM_WEBHOOK_URL` 覆盖），仅在有开仓/平仓/盘中止损时推送，避免空刷屏。

## 常用命令
```powershell
# 查看当前空单持仓、历史流水、门控状态与净值
uv run python -m donchian_short_live status

# 立即执行一次 1h 门控检查与破位扫描（调试可加 --no-notify）
uv run python -m donchian_short_live once --force --no-notify

# 常驻运行轻量模拟观察循环
uv run python -m donchian_short_live run
```

## 新加坡服务器部署（systemd）
```bash
sudo cp /srv/market-structure-lab/donchian_short_live/donchian-short-dryrun.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now donchian-short-dryrun.service
sudo systemctl status donchian-short-dryrun.service
```
