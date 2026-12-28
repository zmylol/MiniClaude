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

## 多智能体协作

在已有提交的 Git 仓库根目录启动 `mini-core`，在 `mini-tui` 中直接描述任务，例如

```text
为命令行增加版本信息，并为该命令编写测试、更新使用文档
```

主模型判断复杂编码任务可按文件独立拆分时，会委派给 coordinator。coordinator 只读取项目、拆分任务和汇总结果。审批卡会列出每个 worker 的任务和独占文件。一批最多并行执行 8 项，写文件仍按现有权限策略审批。

每个 worker 从同一个 `HEAD` 创建独立的 Git worktree，只能读取文件、列目录和写分配的文本文件，不能运行 Shell 或测试命令。未提交的本地改动对 worker 不可见。

整批成功且目标文件无冲突时，系统将变更写回当前工作区，保持未暂存、未提交。若目标已有本地修改、执行中 `HEAD` 变化或任一 worker 失败，整批不写回。临时工作树在退出时清理。

## 文档

- 配置、开发命令和故障排查见[运维手册](./RUNBOOK.md)。
- 客户端与守护进程的消息格式见自动生成的 [IPC 协议文档](./WIRE_PROTOCOL.md)。
