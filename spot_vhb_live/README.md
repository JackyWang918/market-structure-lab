# spot_vhb_live — 现货 1D 水位分档价值维持实盘系统

> **策略来源**：由旧仓库 `bicoin` 中 `crontab` 调度的 `volatility_harvesting_asymmetric_1d`（`waterline_staged` 模式）完整迁移并适配为当前项目统一的轻量常驻 `systemd` 架构。

## 核心规则与会计机制
- **托管标的**：币安现货 `ETH`、`SOL`（初始目标市值默认 `1500U / 1500U`，建账后以 SQLite 永久目标为准，绝不回降；原 `BNB` 已于 2026-12-30 清仓退役并将亏损并入 `SOL` 账本）。
- **判定周期**：日线收盘后执行（每日北京时间 `08:03` = UTC `00:03`，与原 `03 08 * * *` 保持一致）。
- **水位分档利润再投入**：
  - 以近 `365` 根连续已收盘日 K 收盘价中位数作为水位线。
  - 当价格跌破水位线 `95%` 且存在可再投入的已实现利润与策略现金时，开启分档周期（`95% / 85% / 75% / 65% / 55%` 对应 `10% / 15% / 20% / 25% / 30%` 预算）。
  - 仅在日线反转确认（前阴后阳）且买单完全成交后，才永久提高维持目标；部分成交或资金不足缩减买单记账但不提高目标。
- **不对称卖出**：超目标市值且出现卖出反转（前阳后阴）时，按涨幅阶梯递减卖出比例（`0%→100%`、`10%→70%`、`20%→40%`、`35%→20%`）。
- **强幂等与事务账本**：
  - 下单前先写入 `pending` 意图并生成唯一 `clientOrderId`，下单与资金划转 POST 均禁用自动重试。
  - 订单终态核对、成交明细手续费折算、`executions` 订单去重与持仓记账在同一 SQLite 事务内原子提交。
  - SQLite 表结构（`positions` / `pending` / `events` / `executions`）与旧 `spot_VHB.state.sqlite3` **100% 兼容**，线上切换时可直接拷贝复用历史账本。

## 常用命令
```bash
# 1. 本地干跑一次（不下单、不写实盘状态）
uv run python -m spot_vhb_live --mode DRY_RUN once

# 2. 查看当前账本持仓、待核对订单与最近事件
uv run python -m spot_vhb_live --mode LIVE status

# 3. 轻量常驻运行（每日北京时间 08:03 触发）
uv run python -m spot_vhb_live --mode LIVE run
```

## `.env` 配置项（与合约主账户密钥物理隔离）
```ini
SPOT_VHB_MODE=DRY_RUN
SPOT_VHB_ACCOUNT=honey
SPOT_VHB_COINS=ETH:1500,SOL:1500
SPOT_VHB_SCHEDULE_TIME=08:03
SPOT_VHB_BINANCE_API_KEY=
SPOT_VHB_BINANCE_API_SECRET=
SPOT_VHB_WECOM_WEBHOOK_URL=
```

## 线上平滑迁移步骤（从旧 crontab 切换到 systemd）
1. 在服务器 `/srv/market-structure-lab/.env` 中填入 `SPOT_VHB_BINANCE_API_KEY`、`SPOT_VHB_BINANCE_API_SECRET`、`SPOT_VHB_WECOM_WEBHOOK_URL`（均从旧配置移入，不入 Git）。
2. 复制历史 SQLite 状态库到新数据目录：
   ```bash
   mkdir -p /srv/market-structure-lab/spot_vhb_live/data
   cp -a /root/project/push_k_msg/bicoin/config/spot_VHB.state.sqlite3 \
         /srv/market-structure-lab/spot_vhb_live/data/spot_vhb_live.sqlite3
   ```
3. 先校验账本读取正常：
   ```bash
   cd /srv/market-structure-lab
   .venv/bin/python -X utf8 -m spot_vhb_live --mode LIVE status
   ```
4. 注释旧 `crontab` 中的 `scheduler_1d.py` 行，安装并启动 `systemd` 服务：
   ```bash
   cp /srv/market-structure-lab/spot_vhb_live/spot-vhb-live.service /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now spot-vhb-live.service
   systemctl status spot-vhb-live.service
   ```
