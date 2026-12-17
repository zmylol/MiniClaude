# MiniClaude 路线图

## 增加上下文组成分析

我觉得这对于你这种自己开发 Agent 框架的项目非常有价值。

可以在 TUI 中提供一个 `/context` 命令，展示类似下面的信息。

```
 Context Usage

 Model           deepseek-flash
 Window          1,000,000 tokens
 Used            126,400 tokens
 Available       873,600 tokens

 ███░░░░░░░░░░░░░░░░░  12.6%

 Estimated breakdown
 ├─ System Prompt          2,100
 ├─ Tool Definitions       8,300
 ├─ Memory                 3,200
 ├─ Conversation          24,800
 ├─ Browser Snapshots     68,000
 └─ Other Tool Results    20,000

 Cache
 ├─ Cache Read            96,000
 └─ Uncached Input        30,400
```

## Compaction 优化

```
压缩前

[历史消息 1~90]
[最近消息 91~100]
[最新工具结果]

             ↓

压缩后

[历史消息 1~90 的摘要]
[最近消息 91~100 原文]
[最新工具结果原文]
```

同时检查摘要是否被 `max_tokens` 截断，再决定是否替换历史。

这样更适合长时间运行的 Agent。

## 工具按需加载 defer loading

我建议采用混合加载策略。

ToolRegistry
│
├── 常驻工具
│   ├── read_file
│   ├── write_file
│   ├── bash
│   ├── list_dir
│   └── search_tools
│
└── 延迟加载工具
    ├── Playwright MCP
    ├── read_window
    ├── Task Tools
    ├── Subagent Tools
    └── 其他 MCP Servers

根据任务加载相关工具组，任务期间保持稳定，需要时再扩展。

DeepSeek Flash 本身也已经支持 [defer_loading 延迟加载工具](https://api-docs.deepseek.com/zh-cn/guides/anthropic_api/)，值得考虑利用。
