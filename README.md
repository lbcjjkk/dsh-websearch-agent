# DSH WebSearch Agent

> 一个真正“会自己搜”的联网答题 Agent：模型在 ReAct 循环里自行决定 `web_search` / `web_fetch`，
> 查不到就换关键词再搜、打开原文细读，最后用尽可能少的 Token 和时间给出答案。纯 Python 标准库实现。

## 1. 它怎么工作

```
题目（可带图片附件）
   │
   ├─ 附件处理：下载 → OCR + 多模态读图（提取物体数量/文字/数字，合并后交给主模型）
   │
   └─ ReAct 循环（最多 8 轮 / 8 次工具调用 / 52 s 预算）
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
- **稳定性**：模型网关偶发 502/503 或超时时自动退避重试一次；工具调用标记原样写进正文会被识别并重试；trace 的 `end_time` 保证不早于 `time`；
  输出前对 key 做脱敏；`--model` 参数会覆盖默认模型名；
- **多模态**：图片先用 OCR，再调用多模态模型提取「物体/数量/文字/搜索词」，避免纯文本模型漏掉数数类题目；
- **PDF / 财报**：支持直接抓 PDF 并用 `pdftotext -layout` 解析，`focus` 会优先返回数字列最多的表格行；代理 SSL 失败时自动改直连重试；
- **面向未知题**：提示词只给通用检索策略（中英文换词、官网原文、表格精确定位、人名中英双写、不自行用错期间数据加减），不含任何题目答案。

真实评测 `websearch-bench@v1`（5 题）：5/5 提交成功，单轮总 **约 3.4 万–4.2 万 Token / 75–120 s**（单题平均 ~15–25 s）。

本地加难自测 `selftest.py`（11 题：2026 年诺奖生理学/化学、普利兹克奖、世界杯决赛、NBA 总决赛、WIPO 全球创新指数、教育部统计公报、RFC 原文查节标题、图片数骰子+RFC 原文查日期、财经新闻约数、直接读 PDF 财报精确值）：**11/11 通过**，平均约 **18 s/题**（单题 6–35 s）。

## 2. 文件说明

| 文件 | 作用 |
| --- | --- |
| `dsh_agent.py` | Agent 主程序：参数解析、模型调用、ReAct 工具循环、trace 与 `<hb_result>` 输出、附件 OCR |
| `dsh_search.py` | 多通道搜索：Google News RSS / Bing News / 360 搜索 / GitHub 仓库（API + 网页兜底）/ DuckDuckGo HTML 并发，去重后返回标题/摘要/时间/URL |
| `dsh_fetch.py` | 网页抓取：去导航噪声、正文截断、`focus` 段落内检索、PDF 解析、Jina Reader 兜底 |
| `dsh_ocr.py` | 附件图片 OCR |
| `selftest.py` | 离线自测脚本：逐题调用 Agent、校验关键词、统计每题耗时（支持图片附件） |
| `selftest_questions.jsonl` | 11 道加难自测题（时政/体育/学术/统计/协议/图片/PDF 财报），也可换成自己的题库 |
| `test_assets/` | 自测用图片素材 |
| `cli.py` | 终端聊天界面（聊天气泡框、加载动画、工具调用统计；支持 `--once` 单次提问） |
| `web_chat.py` / `web_chat.html` | 本地网页聊天框界面（纯标准库 HTTP 服务 + 单页聊天 UI） |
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
`AGENT_MAX_ROUNDS`（默认 8）、`AGENT_PLAN_TOKENS`（默认 640）、`AGENT_ANSWER_TOKENS`（默认 720）、
`AGENT_SEARCH_TOP`（默认 5）、`AGENT_SNIPPET`（默认 150）、`AGENT_FETCH_CHARS`（默认 1000）、
`AGENT_LOG_DIR`（默认 `/tmp/dsh_agent_logs`）。

### 本地加难自测

```bash
python3 selftest.py                      # 跑内置 11 题
python3 selftest.py --id dice_rfc4       # 只跑某一题
python3 selftest.py my_questions.jsonl   # 自定义题库（JSONL：question / must / any / image）
```

脚本会自动启动本地临时 HTTP 服务托管 `test_assets/` 里的图片，逐题调用 `dsh_agent.py`
并打印 PASS/FAIL、耗时和答案；默认读取 `/root/.ds_key`（或用 `DSH_API_KEY` / `--key-file` 指定）。
系统依赖：PDF 解析需要 `poppler-utils`（`pdftotext`）。

### 终端聊天界面

```bash
python3 cli.py
```

也可以装一个 `ai` 快捷命令，之后在任意目录输入 `ai` 直接打开聊天界面：

```bash
printf '#!/bin/sh\nexec python3 "%s/cli.py" "$@"\n' "$(pwd)" > /usr/local/bin/ai
chmod +x /usr/local/bin/ai
ai
```

直接在终端进入聊天式界面：`YOU` / `DSH AGENT` 气泡框、联网搜索加载动画、回答后显示
`web_search × N · web_fetch × M · 用时` 统计。支持 `/help`、`/clear`、`/status`、`/exit`。

默认网关为 `https://api.deepseek.com/v1`、模型 `deepseek-flash`；密钥自动读取
`AGENT_API_KEY`、`~/.ds_key` 或 `/root/.ds_key`，也可以在终端里设置：

```bash
export AGENT_BASE_URL=https://your-gateway/v1
export AGENT_API_KEY=sk-...
python3 cli.py
```

单次提问（输出纯文本，适合脚本调用）：

```bash
python3 cli.py --once "北京中轴线是哪一年列入世界遗产名录的？"
```

### 网页聊天界面

```bash
python3 web_chat.py
```

默认监听 `127.0.0.1:7860`，在 VSCode Remote-SSH 中运行后转发 7860 端口，
浏览器打开 `http://localhost:7860` 即可像聊天软件一样提问。
可用 `--port` / `--host` / `--baseurl` / `--model` 调整，密钥可放 `AGENT_API_KEY` 或 `/root/.ds_key`。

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

- 代理抓取（6s 超时）；网络层失败自动改直连重试，仍失败则 Jina Reader 兜底；
- `strip_boilerplate()` 跳过页头导航：找到第一处连续出现多条长行的位置作为正文起点；
- 传入 `focus` 时在**整页正文**里找包含关键词的行（多词命中、数字/表格行优先，并带相邻两行），
  适合在长文或财报 PDF 里定位深埋在表格中的精确数字；
- PDF 用 `pdftotext -layout` 解析并保留表格列，同样支持 `focus`；
- 知乎个人主页走移动端公开 API 读取回答数/关注数。

## 5. 协议与轨迹

- 一次运行只输出一对 `<hb_result>…</hb_result>`，内部是单个 JSON 对象；
- `trace` 文件为 JSONL，`seq` 从 0 连续，`turn` 从 1 开始（system 行为 0），
  `time` 为 Unix 毫秒；tool 行不写 `content`，写 `name / arguments / result / end_time`；
- 输出前自动清除答案中可能出现的 key 字符串，答案去掉 Markdown 星号并压缩为纯文本。