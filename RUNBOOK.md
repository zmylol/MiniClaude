# 运维手册（RUNBOOK）

## 日常操作

### 启动守护进程

```bash
uv run mini-core
```

默认监听 `127.0.0.1:7437`，按 `Ctrl+C` 优雅退出。

### 读取指定的 macOS 窗口

安装 Peekaboo CLI，使启动 `mini-core` 的终端可以找到 `peekaboo`。使用 Homebrew 时运行
`brew install openclaw/tap/peekaboo`。用 `peekaboo permissions status` 检查截图进程的
屏幕录制和辅助功能权限。安装方法和系统设置见 [Peekaboo 快速开始](https://github.com/openclaw/Peekaboo/blob/main/docs/quickstart.md)。

在项目的 `.env` 中选择支持图片的模型。启动 `mini-core` 和 `mini-tui` 后，
可以试试“用 read_window 读取 TextEdit 中标题为 MiniClaude Readback 的窗口，告诉我里面的数字”。
用 `peekaboo window list --app TextEdit` 可核对完整标题。截图面向当前配置的模型，
工具默认请求授权。“Allow once”仅授权当前调用；“Always allow”会记住整个
`read_window` 工具的权限，后续也适用于其他窗口。每次调用都会重新截图。
MiniClaude 会把截图发给模型，会话和日志只保存截图摘要、窗口标题及模型的文字回答。

运行 `uv run pytest tests/integration/test_window_read_flow.py` 可离线验证同一会话中的允许、
拒绝和刷新。要运行 DeepSeek 实机测试，在 `.env` 中设置 `ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic`、
`MINI_LLM_DEFAULT_MODEL=deepseek-flash` 和对应的 `ANTHROPIC_API_KEY`，然后运行
`MINI_TEST_LIVE_WINDOW=1 uv run pytest tests/integration/test_window_read_live.py`。
该测试会打开一个只显示随机四位数的临时窗口，由模型请求读取并核对答案。截图期间需要保持 Mac 已解锁。

### 验证连通

```bash
uv run mini ping
# → pong server=0.0.1 uptime=12ms latency=2ms
```

### 停止守护进程

```bash
kill $(pgrep -f mini-core)
```

---

## 配置

优先级（低 → 高）：**内建默认值 → `~/.mini/config.toml` → `.env` → 系统环境变量**。

### `~/.mini/config.toml`

```toml
[core]
host = "127.0.0.1"
port = 7437

[logging]
level  = "INFO"
file   = "~/.mini/logs/core.log"
format = "text"    # "text" | "json"
```

### `.env`

从 `.env.example` 复制后修改，存放本机配置与密钥（不提交 git）：

```bash
cp .env.example .env
```

### 系统环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `MINI_CONFIG` | `~/.mini/config.toml` | 覆盖配置文件路径 |
| `MINI_HOST` | `127.0.0.1` | TCP 监听地址 |
| `MINI_PORT` | `7437` | TCP 监听端口 |
| `MINI_LOG_LEVEL` | `INFO` | 日志级别（DEBUG / INFO / WARNING / ERROR） |
| `MINI_LOG_FILE` | `~/.mini/logs/core.log` | 日志文件路径（留空则仅输出 stderr） |
| `MINI_LOG_FORMAT` | `text` | 日志格式（`text` 或 `json`） |

---

## 开发

```bash
uv run ruff check src tests scripts   # lint
uv run mypy src                       # 类型检查
uv run pytest tests/ -v               # 全量测试
uv run pytest tests/unit/ -v         # 仅单元测试（无需启动 daemon）

make docs                             # 重新生成 WIRE_PROTOCOL.md
make verify-s0                        # 完整验证（lint + 类型 + 测试 + 协议同源检查）
```

---

## 日志

```bash
tail -f ~/.mini/logs/core.log
```

---

## 常见错误

| 报错 | 原因 | 处理 |
|------|------|------|
| `core already running at 127.0.0.1:7437` | 已有守护进程在运行 | `kill $(pgrep -f mini-core)` |
| `core not running` | 未启动守护进程 | `uv run mini-core` |
| `Address already in use` | 端口被其他进程占用 | `MINI_PORT=8000 uv run mini-core` |
| `Config error: MINI_PORT must be an integer` | `.env` 或环境变量中端口值非整数 | 检查 `MINI_PORT` 的值 |
