# MiniClaude

MiniClaude 是一个在终端中使用的 AI 助手，支持 Anthropic 和 OpenAI 兼容的 Chat Completions 接口。你可以在 `mini-tui` 中连续对话、查看工具调用，并处理权限请求。本地守护进程 `mini-core` 负责任务执行，终端界面和命令行客户端 `mini` 通过 TCP 与它通信。

## 环境要求

| 环境                            | 要求或用途                 |
| ------------------------------- | -------------------------- |
| 操作系统                        | macOS / Linux              |
| Python                          | 3.12.x                     |
| [uv](https://docs.astral.sh/uv/) | 用于安装 Python 和项目依赖 |

首次使用可运行以下命令安装 uv。

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Python 3.12 由 uv 自动管理，无需手动安装。

## 快速开始

```bash
git clone https://github.com/zmylol/MiniClaude.git
cd MiniClaude
uv sync
cp .env.example .env
```

打开 `.env`，默认使用 Anthropic，取消 `ANTHROPIC_API_KEY` 所在行的注释并填入密钥即可。

使用 OpenAI 或兼容服务时，改用以下配置，无需 Anthropic 密钥。

```dotenv
MINI_LLM_PROVIDER=openai
OPENAI_API_KEY=你的密钥
MINI_LLM_DEFAULT_MODEL=gpt-4.1-mini
OPENAI_BASE_URL=https://api.openai.com/v1
```

接入第三方服务时，将模型名和 `OPENAI_BASE_URL` 换成服务商提供的值。地址应包含服务要求的版本路径，例如 `https://example.com/v1`，程序会追加 `/chat/completions`。修改配置后重启 `mini-core`。

在当前终端启动守护进程。

```bash
uv run mini-core
```

看到日志中的 `listening` 后，在第二个终端进入同一项目目录，验证连接并打开交互界面。

```bash
uv run mini ping    # 正常响应以 pong 开头
uv run mini-tui
```

也可以运行 `uv run mini chat` 在命令行对话。使用完毕后，在运行 `mini-core` 的终端按 `Ctrl+C` 停止服务。

## 文档

- 配置、开发命令和故障排查见[运维手册](./RUNBOOK.md)。
- 客户端与守护进程的消息格式见自动生成的 [IPC 协议文档](./WIRE_PROTOCOL.md)。
