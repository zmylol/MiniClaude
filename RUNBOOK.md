# 运维手册（RUNBOOK）

## 日常操作

### 启动守护进程

```bash
uv run mini-core
```

默认监听 `127.0.0.1:7437`，按 `Ctrl+C` 优雅退出。

### 跨会话自动记忆

`mini-tui`、`mini chat` 和 `mini run` 共用自动记忆。每轮答复结束后，`mini-core` 会在后台
额外调用一次当前模型回顾对话。已明确答复但任务受阻的回合也会回顾，失败或取消的回合会跳过。
回顾使用本轮用户消息、助手最终答复和相关记忆。超过 8000 字符的消息保留开头和结尾。
回顾请求不附带工具记录、截图或内部推理。
回顾会产生额外用量，不计入主任务统计。回顾失败不影响本轮答复。

记忆按启动 `mini-core` 的工作目录隔离，保存在 `~/.mini/memory/<目录名>-<路径摘要>/`。
首次提取到对应内容时创建文件，同一类别的同一主题以新内容为准。

| 文件 | 内容 |
| --- | --- |
| `preferences.json` | 用户偏好，如默认用中文回答 |
| `corrections.json` | 用户纠正过的错误、适用场景和正确做法 |
| `project.json` | 项目约定、已确认的决策和需要延续的工作 |
| `references.json` | 文档、链接和文件路径 |

每轮会从各类记忆中选取最多 20 条，优先选与问题相关、近期更新的内容。
系统提示会提醒模型在行动前检查适用的纠正。当前要求优先，记忆不能授权工具操作。
新会话首条消息最多等 2 秒让之前的回顾写完，超时后先使用已保存的记忆。
聊天记录和 `note_save` 笔记仍限于原会话，手写的全局和项目 `context.md` 保持不变。

记忆以明文保存。请避免在对话中提供凭据。默认的主请求追踪会包含注入的记忆，
可设置 `MINI_TRACE_INCLUDE_LLM_PAYLOAD=0` 关闭模型请求和回复正文记录。
要清理记忆，可停止守护进程后编辑或删除对应的 JSON 文件。

### 控制任务步数

每轮模型决策计一步。同一轮请求多个工具仍计一步，审批不额外计步。
默认上限为 20 步。模型每轮收到剩余步数，剩 5 步时开始聚焦核心目标，
倒数第二步是最后一次工具调用机会，最后一步只回答。因此只读一次窗口再回答至少需要 2 步。
模型提前结束时，回答以 `[未完成]` 开头会显示 `blocked`，空回答会报告 `empty_response`。
最后一步仍未完成时，系统保留已有回答并报告 `exceeded_max_steps`。单次工具失败后仍可继续尝试其他方法。

连续两轮出现相同失败、两种失败交替重复两遍，或连续三轮读取相同内容时，
系统会提醒模型调整做法或说明阻塞原因。提醒不额外占用步数，也不会强制停止任务。
等待和任务状态查询不参与判断。

### 工具审批与重试

在本机 `.env` 中设置 `MINI_PERMISSION_REVIEWER=auto_review` 并重启 `mini-core`，
即可让模型代审。改为 `user` 可恢复默认的人工审批。重新打开 `mini-tui` 后，
代审通过的工具行会显示“模型已批准”。在 `events.jsonl` 中可查找
`permission.granted` 的 `model_allow` 决策。

自动模式保留明确拒绝和已有范围授权。其余请求按以下方式处理。

- 使用当前模型单独审核本轮用户原话和完整工具参数，审核请求不带历史消息和工具。
  模型可批准单次读取、启动子智能体、新建普通文件、访问公开网页、列出浏览器标签页、读取页面或短暂等待。
  批准启动只对这次派生有效。子智能体调用工具时仍按原用户请求独立检查。
  审核不会自动保存授权。每次审核可能产生额外费用，用量不计入主任务统计。
- Bash 的简单只读命令可以指定工作区外的普通文件或目录，例如 `cat ../notes.txt`。
  审核按解析后的真实路径逐次进行，执行时直接调用系统程序，不复用目录或历史 Bash 授权。
  敏感路径仍需人工确认。`cwd` 参数仍须指向工作区内的目录。
- 网页导航在提交模型审核前和模型批准后各检查一次域名。遇到本地域名、解析失败或任一非公网地址，
  会转交人工确认。检查只覆盖请求中的目标，浏览器可能自行解析地址或跟随重定向。
- macOS 上模型批准的复杂 Bash 在 `sandbox-exec` 中用 `/bin/dash` 执行。
  可以读取工作区非隐藏文件和系统工具，不能写入工作区或联网。优先用 `write_file`
  新建文件，用 Playwright 调研网页。系统缺少沙箱或 dash 时，复杂命令直接交给用户。
- 识别到删除、联网脚本、敏感文件、访问沙箱外路径的复合命令、覆盖已有文件、窗口截图、点击或填表时，
  仍会提示人工审批。手动批准的复杂 Bash 可在沙箱外运行，请核对完整命令。
  模型有疑问、审核超过 15 秒、回复不完整或请求失败时也会显示审批卡。

审批卡会显示原因和范围。工作区是启动 `mini-core` 时所在的目录。输入框可编辑或请求来自其他会话时，
按 `Ctrl+G` 进入审批，原有草稿会保留。核对会话和操作目标后，从卡片提供的选项中选择。
`y / 1` 允许本次，`n / 3` 拒绝本次。提交后，卡片会等待核心返回最终决定。

- `s / 5` 在当前会话允许相同范围的操作，关闭会话或重启守护进程后失效。
- `a / 2` 在当前工作区记住相同范围的授权。新建文件按所在目录授权，覆盖已有普通文件按单个文件授权。
- `d / 4` 在所有工作区拒绝整个工具。拒绝优先于已有授权。

简单只读命令可通过 Bash 的 `cwd` 指定工作区内已有的目录。例如
`{"command":"ls -la","cwd":"workspace"}`。目录授权不覆盖任意脚本、删除操作或越界访问。
复杂命令逐次审批，`cwd` 仅设定初始目录，无法限制已获准脚本的所有行为。
Playwright 导航按目标地址的协议、域名和端口授权，页面快照的范围是整个 MiniClaude 标签页组。
点击和表单操作逐次审批。浏览器调研连续转向脚本时，模型会收到复用浏览器工具的提醒。

授权保存在 `~/.mini/policy.toml`。旧版 `[always]` 的拒绝继续生效，旧允许仅沿用到
可判定的简单只读 Bash 命令。新工作区授权保存在 `[[grant]]` 中。撤销时退出守护进程，
移除相应的授权条目再重启。旧客户端对仅限本次的请求发送“始终允许”时，只放行本次。

Bash 退出码非零时，工具返回 `command_failed` 和退出码。超时、脚本出错或操作结果不明确时，
核心直接把错误交给模型。只有工具明确报告可安全重试的临时错误，才会在 2 秒、4 秒后各重试一次。

### 查看任务进度和用量

`mini-tui` 为每个子智能体显示一行状态，例如“检查依赖 智能体运行中”，结束后在原行更新结果。
子任务的正文、工具调用和内部日志不在聊天区展开。需要人工决定时，审批卡仍会显示完整操作。
后台子任务完成后会通知主任务取回结果。主任务只剩等待时暂停进度汇报。
如果本轮任务取消或失败，核心会先回收仍在运行的子任务。

主任务长时间没有输出正文时，`mini-core` 会额外请求模型生成一句进度说明，显示在 `mini-tui` 中。
等待审批时暂停汇报。汇报请求可能产生额外费用，其用量不计入输入框上方的主任务统计。

`in` 和 `out` 分别累计主任务的输入和输出 token。`≈` 表示流式估算，单次请求结束后会用实际用量替换。
`ctx` 显示最近一次请求占用的上下文比例，计入普通输入、缓存读取、缓存写入和输出。
自动压缩只依据含缓存的输入占比触发，所以 `ctx` 达到阈值时可能还不会压缩。

### DeepSeek Flash 按需加载 MCP 工具

使用 Anthropic 接口、`ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic` 和
`MINI_LLM_DEFAULT_MODEL=deepseek-flash` 时，MiniClaude 自动为 MCP 工具启用
[`defer_loading`](https://api-docs.deepseek.com/zh-cn/guides/tool_calls/)。每次请求仍发送完整工具定义，
模型起初只看到内置工具和可搜索的 MCP 工具名。首次使用时，模型调用 `search_tools` 按名称或关键词
加载最多 5 个匹配项。搜索只读本轮目录，实际执行仍需通过原有审批。会话压缩后可能需要重新搜索。

当 `MINI_MAX_STEPS` 小于 3 或技能白名单未包含 `search_tools` 时，MiniClaude 直接提供允许的 MCP 工具。
OpenAI 兼容接口直接提供允许的 MCP 工具。

### 使用 Playwright 操作网页

项目通过 `npx` 启动固定版本的 [Playwright MCP](https://github.com/microsoft/playwright-mcp)。
首次启动可能需要联网下载依赖。未配置令牌时，每轮按需启动独立的无头 Chrome，
不会弹出连接授权页，也不会使用个人资料的登录状态或显示标签组。

要使用当前 Chrome 的登录状态并免点 `Allow`，在本机设置一次即可。

1. 在默认个人资料里安装或更新微软的 [Playwright Extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm)。
   自动关组需要高于 0.6.0 的版本。保持 Chrome 运行，158.0.8127.2 及以上版本支持在后台连接。
2. 点击扩展图标，在 **Manage clients** 复制令牌，在项目根目录的本机 `.env` 中填写
   `PLAYWRIGHT_MCP_EXTENSION_TOKEN=实际令牌`。不要发到聊天中或提交到仓库。
3. 重启 `mini-core` 和 `mini-tui`，输入“打开 https://example.com 并告诉我页面主标题”。
   首次获准的浏览器操作会自动创建橙色 `miniclaude` 标签组，从空白页开始，不接管同名旧组。

每条用户消息对应一轮任务。并发任务各有独立的组。任务完成、失败或取消时，扩展会关闭该组的页面。
**手动拖进组的页面也会被关闭**，想保留的页面请提前拖出。详见[扩展的标签组和授权说明](https://github.com/microsoft/playwright/blob/main/packages/extension/README.md#tab-groups)。
令牌失效时，在同一 Chrome 个人资料中重新复制并更新，重启 `mini-core`。
扩展令牌只负责浏览器连接，工具仍按 MiniClaude 的审批策略执行。页面文字和输入参数会进入会话历史与事件日志，避免输入密码或验证码。
`allowed_tools` 列出启用的工具原名，未配置时注册全部，空列表禁用全部。

当前固定版本通过内部选项 `--snapshot-mode explicit` 在操作结果里直接返回页面快照。
同一任务中，若页面地址和标签页信息一致，发送给模型时会省略旧快照与最新完整快照相同的首尾行，
仅在能节省至少 2,048 个字符时生效。最新快照、差异、操作结果和错误仍保留。原始事件记录不受影响。
升级时运行以下测试。它检查标签页组配置，用独立无头浏览器验证本机测试页面的导航和点击，避免影响个人标签页。

```bash
MINI_TEST_PLAYWRIGHT=1 uv run pytest tests/integration/test_playwright_mcp.py
```

### 读取指定的 macOS 窗口

安装 Peekaboo CLI，使启动 `mini-core` 的终端可以找到 `peekaboo`。使用 Homebrew 时运行
`brew install openclaw/tap/peekaboo`。用 `peekaboo permissions status` 检查截图进程的
屏幕录制和辅助功能权限。安装方法和系统设置见 [Peekaboo 快速开始](https://github.com/openclaw/Peekaboo/blob/main/docs/quickstart.md)。

在项目的 `.env` 中选择支持图片的模型。启动 `mini-core` 和 `mini-tui` 后，
可以试试“用 read_window 读取 TextEdit 中标题为 MiniClaude Readback 的窗口，告诉我里面的数字”。
用 `peekaboo window list --app TextEdit` 可核对完整标题。截图面向当前配置的模型，
每次调用 `read_window` 都需要单独批准并重新截图。
MiniClaude 会把截图发给模型，会话和日志只保存截图摘要、窗口标题及模型的文字回答。

运行 `uv run pytest tests/integration/test_window_read_flow.py` 可离线验证同一会话中的允许、
拒绝和刷新。要运行 DeepSeek 实机测试，在 `.env` 中设置 `ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic`、
`MINI_LLM_DEFAULT_MODEL=deepseek-flash` 和对应的 `ANTHROPIC_API_KEY`，然后运行
`MINI_TEST_LIVE_WINDOW=1 uv run pytest tests/integration/test_window_read_live.py`。
该测试会打开一个只显示随机四位数的临时窗口，由模型请求读取并核对答案。截图期间需要保持 Mac 已解锁。

### 验证连通

```bash
uv run mini ping
# → pong server=<守护进程版本> uptime=12ms latency=2ms
```

### 停止守护进程

```bash
kill $(pgrep -f mini-core)
```

---

## 配置

配置按 **内建默认值 → `~/.mini/config.toml` → `.mini/config.toml` → `.env` → 系统环境变量** 的顺序覆盖。
同名 MCP 服务使用最后一份配置。设置 `MINI_CONFIG` 后只加载该路径的 TOML。

### `~/.mini/config.toml`

```toml
[core]
host = "127.0.0.1"
port = 7437

[llm]
provider = "anthropic"  # anthropic 或 openai
# default_model = "claude-sonnet-4-6"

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

| 变量                | 默认值                    | 说明                                       |
| ------------------- | ------------------------- | ------------------------------------------ |
| `MINI_CONFIG`     | `~/.mini/config.toml`   | 覆盖配置文件路径                           |
| `MINI_LLM_PROVIDER` | `anthropic`            | `anthropic` 使用 Messages，`openai` 使用 Chat Completions |
| `MINI_LLM_DEFAULT_MODEL` | 随接口选择 | Anthropic 默认 `claude-sonnet-4-6`，OpenAI 默认 `gpt-4.1-mini`。显式配置的模型优先 |
| `ANTHROPIC_API_KEY` | 无 | 使用 Anthropic 接口时填写 |
| `OPENAI_API_KEY` | 无 | 使用 OpenAI 兼容接口时填写对应服务的密钥 |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | 基础地址，程序会追加 `/chat/completions` |
| `MINI_MAX_STEPS`  | `20`                    | 每次任务的模型决策轮数上限，含最终回答     |
| `MINI_PERMISSION_REVIEWER` | `user`         | `user` 人工审批，`auto_review` 模型代审 |
| `MINI_HOST`       | `127.0.0.1`             | TCP 监听地址                               |
| `MINI_PORT`       | `7437`                  | TCP 监听端口                               |
| `MINI_LOG_LEVEL`  | `INFO`                  | 日志级别（DEBUG / INFO / WARNING / ERROR） |
| `MINI_LOG_FILE`   | `~/.mini/logs/core.log` | 日志文件路径（留空则仅输出 stderr）        |
| `MINI_LOG_FORMAT` | `text`                  | 日志格式（`text` 或 `json`）           |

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

| 报错                                           | 原因                              | 处理                                |
| ---------------------------------------------- | --------------------------------- | ----------------------------------- |
| `core already running at 127.0.0.1:7437`     | 已有守护进程在运行                | `kill $(pgrep -f mini-core)`      |
| `core not running`                           | 未启动守护进程                    | `uv run mini-core`                |
| `Address already in use`                     | 端口被其他进程占用                | `MINI_PORT=8000 uv run mini-core` |
| `Config error: MINI_PORT must be an integer` | `.env` 或环境变量中端口值非整数 | 检查 `MINI_PORT` 的值             |
