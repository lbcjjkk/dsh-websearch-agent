# DSH WebSearch Agent

> 一个真正“会自己搜”的联网答题 Agent：模型在 ReAct 循环里自行决定 `web_search` / `web_fetch`，
> 查不到就换关键词再搜、打开原文细读，最后用尽可能少的 Token 和时间给出答案。纯 Python 标准库实现。

## 1. 它怎么工作

```
题目（可带图片附件）
   │
   ├─ 附件处理：下载 → OCR（无字时再调多模态读图）
   │
   └─ ReAct 循环（最多 6 轮 / 6 次工具调用 / 52 s 预算）
        ├─ 模型决策：直接作答，或调用工具
        ├─ web_search(query)            ← 多通道并发检索，结果去重后回填
        ├─ web_fetch(url, focus?)       ← 打开原文；focus 可在长文里定位相关段落
        └─ 预算用尽 → 强制纯文本作答（即使模型想继续调工具）
   │
   └─ 输出 answer.txt + trace.jsonl，并在 stdout 打印 <hb_result>{...}</hb_result>
```

关键设计：

- **模型自主决策**：没有任何题目标题/答案的硬编码，换一套题同样工作；
- **省 Token**：每次搜索只回填前 5 条结果的标题 + 150 字摘要 + 链接（约 1.4k 字符），
  页面正文默认只截 1000 字，且用 `focus` 做段内检索，不用把整篇财报塞进上下文；
- **省时间**：搜索多通道并发（总闸门 7s，慢通道到点即丢），抓取 6s 直连超时后走 Jina 兜底，
  整题总预算 52s（平台单题限时 180s）；
- **稳定性**：模型网关偶发 502/503 时自动退避重试一次；工具调用标记原样写进正文会被识别并重试；trace 的 `end_time` 保证不早于 `time`；
  输出前对 key 做脱敏。

真实评测 `websearch-bench@v1`（5 题）：5/5 提交成功，单轮总 **约 3.4 万–4.2 万 Token / 75–120 s**（单题平均 ~15–25 s）。

## 2. 文件说明

| 文件 | 作用 |
| --- | --- |
| `dsh_agent.py` | Agent 主程序：参数解析、模型调用、ReAct 工具循环、trace 与 `<hb_result>` 输出、附件 OCR |
| `dsh_search.py` | 多通道搜索：Google News RSS / Bing News / 360 搜索 / GitHub 仓库（API + 网页兜底）/ DuckDuckGo HTML 并发，去重后返回标题/摘要/时间/URL |
| `dsh_fetch.py` | 网页抓取：去导航噪声、正文截断、`focus` 段落内检索、PDF 解析、Jina Reader 兜底 |
| `dsh_ocr.py` | 附件图片 OCR |
| `cli.py` | 终端交互式命令行入口（调用 `dsh_agent.py`） |
| `my_dsh_runner.py` | 早期版本的单文件 runner（保留作参考） |

## 3. 运行方式

### 作为 Harness Bench 参赛 Agent

```bash
python3 dsh_agent.py --baseurl <模型网关地址> --key <临时凭据> prompt "<题目>"
```

stdout 会输出一对 `<hb_result>...</hb_result>`，其中 JSON 含：

- `answer`：最终答案纯文本；
- `outputs`：`answer.txt` 等产物；
- `trace`：轨迹文件绝对路径（jsonl，字段 `seq / turn / time / role / content`，工具行含 `name / arguments / result / end_time`）。

可选环境变量：`AGENT_MODEL`（默认 `deepseek-flash`）、`AGENT_DEADLINE`（默认 52s）、
`AGENT_MAX_ROUNDS`（默认 6）、`AGENT_PLAN_TOKENS`（默认 640）、`AGENT_ANSWER_TOKENS`（默认 720）、
`AGENT_SEARCH_TOP`（默认 5）、`AGENT_SNIPPET`（默认 150）、`AGENT_FETCH_CHARS`（默认 1000）、
`AGENT_LOG_DIR`（默认 `/tmp/dsh_agent_logs`）。

### 交互式命令行

```bash
export AGENT_BASE_URL=https://your-gateway/v1
export AGENT_API_KEY=sk-...
python3 cli.py --once "北京中轴线是哪一年列入世界遗产名录的？"
```

### 单独使用工具

```bash
python3 dsh_search.py "MiniMax 中期业绩 上市开支"
python3 dsh_fetch.py "https://www.prnewswire.com/.../xxx.html" 1000 "上市开支 listing expenses"
```

## 4. 工具细节

### web_search(query)

五个通道并发请求（Google News / Bing News / 360 / GitHub / DuckDuckGo），统一做反爬/噪声过滤与 URL 还原（360 的 `data-mdurl`、DDG 的 `uddg`），
按 URL 去重并按时间排序，返回前 5 条纯文本结果。搜索词太偏时 Agent 会自动换词重搜。

- GitHub 仓库搜索先走公开 API（带每进程 8 次/分钟限流与放宽重试），被限流或无结果时自动回退到 GitHub 网页版内嵌 JSON 解析；
- 当结果里出现知乎主页 token（`zhihu.com/people/<token>`）或「知乎用户 …（英文 ID）」时，自动附带移动端公开接口读取的回答数/文章数/关注者/获赞数；
- 搜索引擎返回空页/限流页时自动跳过该通道，不影响其余通道。

### web_fetch(url, focus?)

- 直连抓取（6s 超时）→ 失败则 Jina Reader 兜底；
- `strip_boilerplate()` 跳过页头导航：找到第一处连续出现多条长行的位置作为正文起点；
- 传入 `focus` 时在**整页正文**里找包含关键词的行（多词命中、短行/表格行优先，并带相邻两行），
  适合在财报里定位“上市开支 5,733”这类深埋在表格中的数字；
- 知乎个人主页走移动端公开 API 读取回答数/关注数。

## 5. 协议与轨迹

- 一次运行只输出一对 `<hb_result>…</hb_result>`，内部是单个 JSON 对象；
- `trace` 文件为 JSONL，`seq` 从 0 连续，`turn` 从 1 开始（system 行为 0），
  `time` 为 Unix 毫秒；tool 行不写 `content`，写 `name / arguments / result / end_time`；
- 输出前自动清除答案中可能出现的 key 字符串，答案去掉 Markdown 星号并压缩为纯文本。