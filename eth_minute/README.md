# ETHUSDT 分钟行情

币安 USDⓈ-M ETHUSDT 永续合约。后台连接公开 WebSocket，持续保存 1 分钟 K 线、主动成交和买卖各 20 档盘口。运行期间遇到断线会自动重连，断档在回放中保留。本系统从采集启动时开始积累数据。

## 用 Docker 启动

在项目根目录运行，Docker Desktop 需要处于运行状态。

```sh
docker compose -f eth_minute/compose.yml up -d --build
```

打开 [ETHUSDT 分钟行情](http://127.0.0.1:8502)。采集器独立运行，关闭页面后继续写入。Docker 服务使用 `unless-stopped` 重启策略。电脑休眠、关机或 Docker 停止期间，采集会中断。

```sh
docker compose -f eth_minute/compose.yml ps
docker compose -f eth_minute/compose.yml logs -f collector
docker compose -f eth_minute/compose.yml stop
```

### macOS 采集期间保持唤醒

在 Mac 宿主机安装一次用户级服务，无需管理员权限。

```sh
sh eth_minute/macos-keep-awake.sh install
```

服务在登录后自动运行，约每 5 秒检测当前 Docker context 中本项目的 `collector`。采集容器运行时阻止空闲睡眠，停止后释放。锁屏和显示器熄灭可以照常进行。采集时保持开盖。用 `sh eth_minute/macos-keep-awake.sh status` 查看服务，使用 `sh eth_minute/macos-keep-awake.sh uninstall` 可移除服务。移动项目目录或更换 Docker context 后重新安装即可。 [Apple 启动代理说明](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)

### Windows 采集期间保持唤醒

在运行 Docker Desktop 的 Windows 宿主机上，从项目根目录用 PowerShell 安装一次。脚本注册当前用户登录时启动的计划任务，并立即启动。

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\eth_minute\windows-keep-awake.ps1 -Action Install
```

计划任务约每 5 秒检查一次安装时选中的 Docker context。只有项目的 `collector` 容器运行时才会阻止空闲睡眠，容器停止后释放请求。可以用 `Win + L` 锁屏，显示器也可以按原设置熄灭。笔记本采集时保持开盖。移动项目目录或更换 Docker context 后重新运行安装命令。 [Windows 防空闲睡眠 API](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-setthreadexecutionstate)

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\eth_minute\windows-keep-awake.ps1 -Action Status
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\eth_minute\windows-keep-awake.ps1 -Action Uninstall
```

## 界面操作

- **实时**每 2 秒刷新，显示当前未收盘 K 线、主动买卖的 ETH 数量及 USDT 成交额、分钟内盘口变化和最新 20 档快照。
- **回放**按北京时间选日期和分钟。**分钟联动**把 1 分钟 K 线、主动买卖成交额、时间加权盘口深度和价差放到同一时间轴，悬停可比较同一分钟，缩放会同步应用到所有图。阴影对应当前回放分钟。**秒级细看**把该分钟内按秒统计的主动成交额与 20 档盘口深度、价差对齐。盘口快照滑块同步移动图中的标线并切换下方 20 档明细。自动播放可选每秒推进 1 或 2 根 K 线。

## 数据库

单个行情品种、每秒一份盘口和一份当前 K 线预览，使用 **SQLite WAL** 即可支持采集进程写入和界面并行读取。Docker 内两个服务共用命名卷 `market-structure-eth-minute_minute-data` 中的 `/data/live.sqlite3`。停止和重建容器会继续使用该卷。无 Docker 运行时，默认数据库为 `eth_minute/data/live.sqlite3`，可用 `ETH_MINUTE_DB` 指定另一个位置。 [SQLite WAL](https://sqlite.org/wal.html) · [Docker 卷](https://docs.docker.com/engine/storage/volumes/)

| 表 | 内容 |
| --- | --- |
| `candles` | 已收盘 1 分钟 OHLC、总成交量和成交额、笔数、主动买卖量及额，按 UTC 开盘毫秒索引 |
| `current_candle` | 一行当前分钟预览，收盘后在同一事务中写入 `candles` 并清除预览 |
| `book_samples` | 每个 UTC 秒的首份有效盘口样本，包括交易所时间、更新编号、20 档价量、深度和价差 |
| `trade_seconds` | 按交易所成交时间分秒汇总的主动买入和卖出 USDT 成交额，从启用聚合成交流后开始积累 |

采集端直接使用 K 线流的主动买入字段，用总成交值减去主动买入值分别得到主动卖出 ETH 数量和 USDT 成交额。盘口按 `[开盘, 下一分钟开盘)` 对齐。相邻样本来自同一连续采集段且相隔最多两秒时，前一状态按持续时间加权。界面同时显示覆盖率、分钟内极值和原始快照。 [币安 K 线流](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market#klinecandlestick-streams) · [币安 20 档盘口流](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/public#partial-book-depth-streams)

秒级成交额用 `aggTrade` 的成交价乘成交量，按该笔成交的主动方和交易所成交秒汇总，断线附近的未完整采集秒及升级前的秒级成交留空。秒图中的盘口是该秒留存的首份快照，悬停会显示快照的原始毫秒时间。 [币安聚合成交流](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market#aggregate-trade-streams)

如需 CSV，可从正在运行的容器导出数据库中的已收盘记录。

```sh
docker compose -f eth_minute/compose.yml exec -T collector python -m eth_minute export --output /data/live.csv
mkdir -p eth_minute/data
docker compose -f eth_minute/compose.yml cp collector:/data/live.csv eth_minute/data/live.csv
```

也可在 macOS 或 Linux 上用两个终端直接运行。macOS 上直接启动采集命令会自动防空闲睡眠，退出采集时释放。直接运行与 Docker 部署各自使用自己的数据库位置。

```sh
uv sync --locked
uv run --locked -m eth_minute collect
uv run --locked streamlit run eth_minute/dashboard.py --server.port 8502

# 停止采集并自动释放防空闲睡眠
docker compose -f eth_minute/compose.yml stop collector

# 恢复采集
docker compose -f eth_minute/compose.yml start collector
```
