# pairs_micro_sim

22 对全池（27 标的）实时盘口 Maker 配对模拟盘，**仅订阅币安公开 WebSocket / REST，零 API Key、零真钱投入**，单进程并行跑 A/B 两个 `2,000 U` 虚拟账本验证核心科学问题：**实时盘口单腿 Maker 挂单能否把全池配对从 K 线双吃单负期望抬升至真实正期望？**

## A/B 双账本对照

* **账本 A（`ledger_a_maker_hedge`）**：高波腿挂 Post-Only Maker（严格要求对手价穿透才算成交；`30s` 超时或 Z 值衰减即撤单）→ 成交后模拟 `400ms` 延迟在另一腿 Taker 对冲并记录真实**腿险滑点（`leg_risk_bps`）**；止盈优先 Maker 退出（`30s` 超时回退 Taker），硬止损（`-1.2%`）与 `8h` 超时强平走双 Taker + 滑点。
* **账本 B（`ledger_b_kline_taker`）**：同 22 对、同 `12h vol_parity` 信号与门槛，严格在 5m K 线收盘以双边 Taker 对手价成交，作为无美化基准。

## 核心规则

* **22 对全池**：基准 12 对（`XRP/XLM`、`ARB/OP`、`SUI/APT`、`DOGE/1000SHIB`、`DOGE/1000PEPE`、`ETH/LDO`、`AAVE/UNI`、`ETH/SOL`、`BTC/ETH`、`SOL/SUI`、`AVAX/NEAR`、`WIF/1000BONK`）+ 扩展 10 对（`BNB/ETH`、`LINK/AAVE`、`LINK/AVAX`、`AVAX/DOT`、`ADA/DOT`、`ADA/XRP`、`INJ/SEI`、`SEI/SUI`、`SOL/AVAX`、`LTC/BCH`）
* **对冲与门槛**：`5m 12h`（144 根）滚动 `vol_parity`（`β = σ_A / σ_B` 限幅 `[0.3, 3.0]`），`Z >= 3.5`（默认）、`MinExpectedMove >= 0.60%`、无 `Z_STOP`、硬止损 `-1.2%`、最长持仓 `8h`
* **虚拟资金**：每账本 `2,000 U` 本金，单笔双腿总名义 `1,000 U`，最多 `6` 对并发

## 常用命令

```powershell
# 启动实时模拟盘（Ctrl+C 停止）
uv run python -m pairs_micro_sim run

# 短时冒烟测试（跑 20 秒）
uv run python -m pairs_micro_sim run --seconds 20 --log-interval 10

# 查看 A/B 双账本净值、Maker 成交率、腿险滑点与近期成交
uv run python -m pairs_micro_sim status
```
