# 参与 MiniClaude

可以从复现问题、补充测试、改进文档或提交代码开始。[README](./README.md) 介绍如何运行项目，[路线图](./ROADMAP.md) 列出了候选方向。

## 报告问题

请说明操作系统、Python 版本、使用入口（TUI 或 CLI）、复现步骤、预期结果和实际结果。用 `git rev-parse --short HEAD` 标明测试的提交。模型或浏览器相关问题，请同时注明模型名称、浏览器模式和失败的工具名。

提交前删去密钥、Cookie、私人路径和页面内容。事件日志可能包含工具参数和模型回答，优先提供能复现问题的最小示例和脱敏片段。

## 搭建开发环境

使用 macOS 或 Linux、Python 3.12 和 uv。在仓库根目录执行以下命令，分支名可按改动替换。

```bash
uv sync
git switch -c fix/window-title-check
uv run pytest tests/unit -q
```

单元测试无需启动 `mini-core`。需要手动对话时，按[快速开始](./README.md#快速开始)配置本机 `.env`，分别启动 `mini-core` 和 `mini-tui`。浏览器和 macOS 窗口读取的准备步骤见[运维手册](./RUNBOOK.md)。

## 修改与验证

- 每次改动聚焦一个问题。修复缺陷时，先写能复现问题的测试，再验证修复结果。
- 用户交互优先在 `mini-tui` 中验证。涉及审批或流式输出时，检查键盘焦点、拒绝路径和最终显示内容。
- 遵循现有 Python 类型标注和[代码约定](./AGENT.md#code-style)。函数定义上方用一行中文说明用途，测试函数上方用两行中文分别写明功能和设计理由。

日常检查可以单独运行。

```bash
uv run ruff check src tests scripts
uv run mypy src
uv run pytest tests/unit -q
uv run python scripts/gen_protocol_doc.py --check
```

修改 [IPC 命令或事件模型](./src/mini_claude/core/bus/) 后，运行 `make docs` 重新生成 [WIRE_PROTOCOL.md](./WIRE_PROTOCOL.md)，检查差异并随代码一起提交。生成文件请勿手工编辑。

### 选择集成测试

下面两组测试使用模拟模型，覆盖权限审批、拒绝、重新截图和会话历史。窗口流程会监听本机临时端口。

```bash
uv run pytest -q tests/integration/test_s5_permission_flow.py tests/integration/test_window_read_flow.py
```

完整测试集 `uv run pytest tests/` 可能读取 `.env`、启动守护进程、写入 `~/.mini` 并调用真实模型。运行前请确认本机配置和费用。Playwright 与真实窗口测试的开关见[运维手册](./RUNBOOK.md)。实机读窗测试会向模型发送临时测试窗口的截图。

## 提交改动

提交信息沿用 `类型(范围): 简述`，例如 `fix(sight): 截图后复核窗口标题`。常用类型有 `feat`、`fix`、`perf`、`docs` 和 `test`。

向 `main` 提交 PR 时，可以使用下面的清单。

- [ ] 说明用户遇到的问题、改动后的行为和兼容性影响。
- [ ] 列出实际运行的检查及结果，注明未验证的场景。界面改动可附脱敏截图或操作步骤。
- [ ] 有用户可见的变化时，更新 [CHANGELOG.md](./CHANGELOG.md) 的「未发布」部分。涉及路线图条目时同步更新其状态。
- [ ] 用 `git diff --cached` 检查提交内容，排除本地配置、密钥、日志、截图和无关修改。

## 发布新版本

日常提交无需逐次改版本。发布时使用 `主版本.次版本.修订号`。不兼容改动升主版本，兼容的新功能升次版本，兼容的错误修复升修订号。S0、S1 等阶段编号单独保留。

1. 核对上个版本以来的变化。把「未发布」下的条目移到新版本标题下，填写发布日期和升级提示，保留空的「未发布」标题。
2. 只在 [pyproject.toml](./pyproject.toml) 中修改 `project.version`。运行 `uv sync` 更新本地包元数据，命令行和守护进程都会从中读取版本号。
3. 运行 `make docs` 更新协议示例，用 `uv run mini --version` 和 `uv run pytest tests/integration/test_ping_roundtrip.py` 核对客户端和守护进程的版本。完成相关检查后提交发布改动。
4. 在已验证的发布提交上创建附注标签，格式为 `v主版本.次版本.修订号`。用 `git describe --tags --exact-match HEAD` 核对标签。发布说明可直接取自对应的更新日志条目。
