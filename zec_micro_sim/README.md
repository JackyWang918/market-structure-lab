# zec_micro_sim

`ZECUSDT` 实时微观结构双策略模拟盘（单进程并行跑两个独立 `1000 USDT` 虚拟账户，仅订阅币安公开 WebSocket，零下单权限需求）：

* **玩法 1 (`play1_cvd_mm`)**：60s 主动买卖净流入比（`|Flow60s| > 0.35` CVD 避雷针）+ 动态 `1.2x 60m ATR` 半价差（`0.15%~0.60%`，`30s` 重挂）+ 前 5 份轻仓成本保护（`±0.12%`）+ 5% 硬止损 + 止损后 2h 冷却 + 单日熔断（UTC 单日 2 次硬止损或回撤达 `60 U` 停机至次日 UTC 00:00）
* **玩法 2 (`play2_spike_sniper`)**：1m 爆量插针（`≥ 3.5x` 30m 均量且振幅 `≥ max(1.2%, 3.5x ATR)`）+ 60m 单边趋势过滤（`±1.5%` 内禁逆势）+ 20s 订单流拐头确认（`±0.20`）+ Maker 狙击进场（15s 超时 / 订单流反扑即撤单，`+1.0%` 止盈 / `-0.5%` 止损 / 15 分钟超时强平）

## 常用命令

```bash
# 本地或服务器前台运行
uv run python -m zec_micro_sim run --log-interval 60

# 查看双账户净值与近期虚拟成交
uv run python -m zec_micro_sim status --recent 20

# 单元测试
uv run pytest -q tests/test_zec_micro_sim.py

# Play1 实盘（ISOLATED 10x，单份 50U，默认读取 .env 中 ZEC_MICRO_MODE）
uv run python -m zec_micro_sim live --mode DRY_RUN --log-interval 30
uv run python -m zec_micro_sim live --mode LIVE --log-interval 60

# 查看 Play1 实盘状态与微观结构诊断（GTX 拒单率、成交率、撤单/成交比等）
uv run python -m zec_micro_sim live-status --recent 20
```

## 服务器部署（systemd）

```bash
# 模拟盘服务
cp /srv/market-structure-lab/zec_micro_sim/zec-micro-sim.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now zec-micro-sim.service
journalctl -u zec-micro-sim.service -n 30 --no-pager

# Play1 实盘服务（需先在 .env 中设置 ZEC_MICRO_MODE=LIVE）
cp /srv/market-structure-lab/zec_micro_sim/zec-micro-live.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now zec-micro-live.service
journalctl -u zec-micro-live.service -n 30 --no-pager
```
