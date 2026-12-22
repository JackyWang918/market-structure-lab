# AI 工作规则（market-structure-lab）

## 1. 代码同步与部署必须通过 Git（硬性约束）

- **唯一代码同步通道**：本地与远端服务器（如新加坡服务器 `/srv/market-structure-lab`）之间的项目代码同步，**必须且只能通过 Git** 完成：
  1. 在本地完成开发、验证与必要测试；
  2. 在本地 `git commit` 并 `git push` 到远端仓库（`origin/main`）；
  3. 在远端服务器上通过 Git 拉取更新（优先 `git pull --ff-only origin main`），按需执行 `uv sync --locked` 并重启对应 `systemd` 服务。
- **严禁绕过 Git 同步代码**：禁止使用 `scp`、`rsync`、`sftp`、SSH 直接改写或覆盖源码文件等任何非 Git 方式向服务器同步或热修代码，以防止本地、GitHub 与生产服务器三端代码不一致。
- **冲突处理原则**：如果远端服务器执行 `git pull` 时因本地脏改动或未跟踪文件失败，必须先排查差异并向用户说明，严禁绕开 Git 强行传文件覆盖。

- **Git 推送网络受阻处理**：在本地执行 `git push`（或 `git pull` / `git fetch`）直连 GitHub 超时或连接重置时，先读取本机系统代理配置（Windows 注册表 `HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings` 中的 `ProxyServer`，当前常用 `127.0.0.1:7897`），并通过临时参数走本地代理执行，例如：
  ```powershell
  git -c http.proxy=http://127.0.0.1:7897 -c https.proxy=http://127.0.0.1:7897 push origin main
  ```

- **新加坡服务器连接配置**：服务器（`/srv/market-structure-lab`）的 SSH 连接参数保存在本地根目录 `.env` 中，对应键名为：
  - `VULYR_IP`（主机地址）
  - `VULYR_P`（SSH 端口，默认 `22`）
  - `VULYR_UN`（用户名）
  - `VULYR_PW`（密码）
  - 读取时严禁在日志、终端输出或提交内容中打印任何密钥/密码/IP 明文。

## 2. 非代码文件的边界（不入 Git）

- 以下运行期/敏感文件**不得提交到 Git**，也不得在代码同步时被覆盖或误删：
  - 密钥与环境配置：`.env`、`.env.*`（仅 `.env.example` 入库）
  - 实盘与本地运行数据库：`*.sqlite3*`、各模块的 `data/` 目录、日志目录
- 新增实盘或监控模块时，需同步将其运行期数据目录（如 `/<module>/data/`）加入 `.gitignore`。

## 3. 提交前基本检查

- 提交代码前，运行受影响模块的单元测试（例如 `uv run pytest -q tests/test_<module>.py`），确认测试通过。
- 提交前检查 `git status`，确保未混入密钥、数据库或临时调试文件。
