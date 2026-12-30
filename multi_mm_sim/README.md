# multi_mm_sim

单进程 6 币种轻量级 CVD 做市模拟盘（基于五维统计体检 + 低相关性筛选的黄金标的池：`HYPEUSDT` / `SOLUSDT` / `APTUSDT` / `ONDOUSDT` / `TAOUSDT` / `LTCUSDT`）。

## 核心设计

* **超低资源占用**：单条 Binance Combined Stream 仅订阅 `bookTicker` + `kline_1m`（直接利用 1m K 线内置的 `taker_buy_quote` 计算 60s CVD 净流入比，完全避开高流量 `aggTrade` 洪流），配合 1 秒节流与 O(1) 挂单/止损穿透即时触发，适配 1 vCPU / 小内存服务器。
* **方案 B 风控参数**：每币独立 `500 U` 虚拟账户（6 币共 `3000 U`），`100 U/份`（最大 10 份 = 满仓 `1000 U`），动态 `2.5x 60m ATR` 半价差（`0.50%~1.50%`，`60s` 重挂），前 5 份轻仓成本保护（`±0.12%`），`12%` 宽止损 + 止损后 `24h` 强制冷却 + 单日熔断（2 次止损或亏 `160 U`）。

## 常用命令

```bash
# 前台运行
uv run python -m multi_mm_sim run --log-interval 60

# 查看 6 币种模拟净值与近期成交
uv run python -m multi_mm_sim status --recent 20

# 单元测试
uv run pytest -q tests/test_multi_mm_sim.py
```

## 服务器部署（systemd）

```bash
cp /srv/market-structure-lab/multi_mm_sim/multi-mm-sim.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now multi-mm-sim.service
journalctl -u multi-mm-sim.service -n 30 --no-pager
```
