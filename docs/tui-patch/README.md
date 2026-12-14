# TUI 渲染补丁：把 bash 语义化成 web-search / web-fetch

`AssistantToolUseMessage.js` 是 dsh-tui 渲染工具调用卡片的组件。原版对
`web_search` / `web_fetch` / `bash` 一视同仁，界面上只显示「搜索」「Bash(python3 …)」，
看不出具体调用了什么能力。

本补丁在组件内加了 `semanticToolOf()` 与 `SEMANTIC_TOOL_RULES`：

| 命中条件 | 渲染结果 | 颜色 |
| --- | --- | --- |
| 工具名 `web_search` / `web-search` | `⚡ web-search(查询词)` | 青（toolNameExec） |
| 工具名 `web_fetch` / `web-fetch` | `⛁ web-fetch(URL)` | 金（toolNameMutate） |
| bash 命令含 `dsh_search.py` | `⚡ web-search(查询词)` | 青 |
| bash 命令含 `dsh_fetch.py` / `curl` / `wget` | `⛁ web-fetch(URL)` | 金 |

另外两处默认行为调整：

1. **默认展开**：`SEMANTIC_BODY_MAX_LINES = 12`，语义化卡片不再压到 3 行，
   搜索结果/抓取正文直接铺开，不必按 `Ctrl+O`；
2. **参数语义化**：括号里显示真正的查询词或 URL，而不是整条 `python3 …` 命令；
   原生 `web_search` 的 `{"queries": ["…"]}` 数组参数会被拼接展示。

## 安装

```bash
TUI=$(dirname $(node -e "console.log(require.resolve('@deepseek-harness-tui/dsh-tui/package.json'))"))
cp AssistantToolUseMessage.js \
   "$TUI/lib/types/components/messages/AssistantToolUseMessage.js"
```

覆盖前建议先备份原文件。补丁只改渲染层，不影响 Agent 行为与评测输出。
