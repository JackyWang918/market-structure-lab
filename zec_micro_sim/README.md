# zec_micro_sim

`ZECUSDT` 实时微观结构双策略模拟盘（单进程并行跑两个独立 `1000 USDT` 虚拟账户，仅订阅币安公开 WebSocket，零下单权限需求）：

* **玩法 1 (`play1_cvd_mm`)**：60s 主动买卖净流入比（CVD 避雷针）+ 动态 60m ATR 半价差 + 前 5 份轻仓成本保护 + 5% 硬止损
* **玩法 2 (`play2_spike_sniper`)**：1m 爆量插针（≥ 30m 均值 3x 且振幅 ≥ 0.8%）+ 20s 订单流拐头确认 + Maker 狙击进场（`+0.6%` 止盈 / `-0.5%` 止损 / 15 分钟超时强平）

## 常用命令

```bash
# 本地或服务器前台运行
uv run python -m zec_micro_sim run --log-interval 60

# 查看双账户净值与近期虚拟成交
uv run python -m zec_micro_sim status --recent 20

# 单元测试
uv run pytest -q tests/test_zec_micro_sim.py
```

## 服务器部署（systemd）

```bash
cp /srv/market-structure-lab/zec_micro_sim/zec-micro-sim.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now zec-micro-sim.service
journalctl -u zec-micro-sim.service -n 30 --no-pager
```
