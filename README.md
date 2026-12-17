# DSH WebSearch Agent

> 一个真正“会自己搜”的联网答题 Agent：模型在 ReAct 循环里自行决定 `web_search` / `web_fetch`，
> 查不到就换关键词再搜、打开原文细读，最后用尽可能少的 Token 和时间给出答案。纯 Python 标准库实现。

## 1. 它怎么工作

```
题目（可带图片附件）
   │
   ├─ 附件处理：下载 → OCR + 多模态读图（提取物体数量/文字/数字，合并后交给主模型）
   │
   └─ ReAct 循环（最多 16 轮 / 18 次实际工具调用 / 168 s 预算）
        ├─ 模型决策：直接作答，或调用工具
        ├─ plan_next_searches            ← 模型写信息缺口与下一轮候选查询
        ├─ web_search(query)             ← Firecrawl 主力 + 多通道并发检索
        ├─ web_fetch(url, focus?)        ← 读取网页 / PDF / 图片原文；长文 focus 定位段落
        ├─ web_paginate / web_weibo_search
        ├─ browser_open                  ← 可选 Playwright 无头浏览器渲染动态页面
        ├─ evidence_note                 ← 记录已核实事实与来源 URL
        ├─ analyze_progress              ← 判断 sufficient / insufficient / mismatched
        └─ 预算用尽 → 强制纯文本作答（即使模型想继续调工具）
   │
   └─ 输出 answer.txt + trace.jsonl，并在 stdout 打印 <hb_result>{...}</hb_result>
```

关键设计：

- **模型自主决策**：没有题目标题/答案的硬编码，换一套题同样工作；
- **显式规划与检索反思**：模型可用 `plan_next_searches` 拆解信息缺口，用 `analyze_progress` 判断“证据足够 / 不足 / 方向不匹配”，不匹配时换关键词、语言或来源，避免重复搜同一查询；
- **证据工作区**：模型用 `evidence_note` 把原文核实的事实与来源记成证据表，最后按证据作答，不机械拼接网页片段；
- **不只停留在搜索摘要**：搜索只给线索，涉及事实时用 `web_fetch` 打开原文；若模型仍想凭摘要作答，先提醒一次，必要时自动抓取搜索结果原文回填；
- **Firecrawl 主力**：`web_search` 优先用 Firecrawl Search，`web_fetch` 优先用 Firecrawl Scrape 提取主内容，失败再回退本地抓取 / pdftotext / Jina Reader；Key 从 `FIRECRAWL_API_KEY` 或 `~/.firecrawl_key`、`/root/.firecrawl_key` 读取，绝不进仓库；
- **省 Token**：每次搜索只回填前 5 条结果的标题 + 150 字摘要 + 链接，页面正文默认抓 1800 字并用 `focus` 做段内检索；
- **省时间**：搜索通道并发（总闸门 7s），整题默认预算 168s（平台单题限时 180s）；
- **稳定性**：模型网关偶发 502/503 或超时时自动退避重试；工具调用标记原样写进正文会被识别并重试；trace 的 `end_time` 保证不早于 `time`；输出前对 key 做脱敏；`--model` 参数会覆盖默认模型名；
- **多模态**：图片先用 OCR，再用多模态模型先输出“结论”再列依据；折线图/柱状图用两次独立读图 + 模型核对减少偶发误读；`web_fetch` 可直接读取图片 URL，图片抓取失败会尝试常见尺寸与 Referer 变体；
- **动态网页**：`browser_open` 使用 Playwright 无头 Chromium 渲染页面并滚动加载；未安装 playwright 时返回明确提示，不影响其他工具；
- **PDF / 财报**：支持直接抓 PDF（最大 12MB）并用 `pdftotext -layout` 解析，`focus` 会优先返回数字列最多的表格行；代理 SSL 或 403/451 被拦截时自动改直连重试；
- **面向未知题**：提示词只给通用检索策略（规划、原文核对、证据记录、进度反思、交叉验证、严格输出格式），不含任何题目答案。

真实评测 `websearch-bench@v1`（5 题）当前最好成绩：**80 分（4/5）**，总约 5.4 万 Token / 112.8 s。

本地加难自测 `selftest.py`（13 题：2026 年诺奖生理学/化学、普利兹克奖、世界杯决赛、NBA 总决赛、WIPO 全球创新指数、教育部统计公报、RFC 原文查节标题、图片数骰子+RFC 原文查日期、财经新闻约数、直接读 PDF 财报精确值、2024 诺贝尔文学奖多跳、政府统计公报）：**13/13 通过**，平均约 **9.7 s/题**（单题 5–24 s）。

## 2. 文件说明

| 文件 | 作用 |
| --- | --- |
| `dsh_agent.py` | Agent 主程序：参数解析、模型调用、ReAct 工具循环、原文核对强制机制、trace 与 `<hb_result>` 输出、附件 OCR |
| `dsh_firecrawl.py` | Firecrawl 客户端：Search + Scrape（Markdown 转正文），支持 API Key / 本地密钥文件 / 自建地址 |
| `dsh_search.py` | 多通道搜索：Firecrawl Search 主力 + Google News（中英）/ Bing News / 360 搜索 / Wikipedia API / DuckDuckGo Lite / GitHub 并发，去重混排返回标题/摘要/URL |
| `dsh_fetch.py` | 网页抓取：Firecrawl Scrape 优先、本地直连/Jina 兜底、中文 URL 自动转义、正文截断、`focus` 段落内检索、PDF 解析（12MB） |
| `dsh_douyin.py` | 抖音公开主页抓取：本地签名请求官方 profile 接口，输出主页标注年龄/所在地/IP属地/抖音号；`web_fetch` 识别 douyin.com/user 链接时自动调用 |
| `dsh_youtube.py` | YouTube 频道 `/videos` 全量播放量排行（解析 ytInitialData 与续页） |
| `dsh_weibo.py` | 微博站内搜索（帖子、详情链接、配图数量） |
| `dsh_ocr.py` | 附件图片 OCR |
| `selftest.py` | 离线自测脚本：逐题调用 Agent、校验关键词、统计每题耗时（支持图片附件） |
| `selftest_questions.jsonl` | 13 道加难自测题（时政/体育/学术/统计/协议/图片/PDF 财报/多跳），也可换成自己的题库 |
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

可选环境变量：`AGENT_MODEL`（默认 `deepseek-flash`）、`AGENT_DEADLINE`（默认 168s；带图片附件预检时自动 52s）、
`AGENT_MAX_ROUNDS`（默认 16）、`AGENT_PLAN_TOKENS`（默认 640）、`AGENT_ANSWER_TOKENS`（默认 1100）、
`AGENT_VISION_MODEL`（视觉模型名，默认同 `AGENT_MODEL`）、`AGENT_SEARCH_TOP`（默认 5）、`AGENT_SNIPPET`（默认 150）、`AGENT_FETCH_CHARS`（默认 2000）、
`AGENT_LOG_DIR`（默认 `/tmp/dsh_agent_logs`）。
Firecrawl 凭据：`FIRECRAWL_API_KEY` 环境变量，或写到 `/root/.firecrawl_key` / `~/.firecrawl_key`；
可选 `FIRECRAWL_API_URL` 指向自建实例。
Tavily 搜索凭据：`TAVILY_API_KEY` 环境变量，或写到 `/root/.tavily_key` / `~/.tavily_key`（key 不进仓库）；未配置时自动跳过该通道。

### 本地加难自测

```bash
python3 selftest.py                      # 跑内置 13 题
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

Firecrawl Search 作为主力，和 Google News / Bing News / 360 中文搜索 / Wikipedia API / DuckDuckGo Lite / GitHub 并发，统一做反爬/噪声过滤与 URL 还原（360 的 `data-mdurl`、DDG 的 `uddg`），
按 URL 去重并混排（Firecrawl 前两条优先，其余按通道轮询），返回前 5 条纯文本结果；这样既保留新闻时效，也不会让同一站点刷屏。搜索词太偏时 Agent 会自动换词重搜。

- 中文查询也能走 Google News 中文区；DuckDuckGo Lite 作为中英文通用网页检索补位，补足 360 静默限流时的空缺；
- Wikipedia API 对人物/奖项/历史/地理类事实提供高信噪比线索，并在请求头里单独使用合规 UA 避免 429；
- GitHub 仓库搜索先走公开 API（带每进程 8 次/分钟限流与放宽重试），被限流或无结果时自动回退到 GitHub 网页版内嵌 JSON 解析；
- 当结果里出现知乎主页 token（`zhihu.com/people/<token>`）或「知乎用户 …（英文 ID）」时，自动附带移动端公开接口读取的回答数/文章数/关注者/获赞数；
- 搜索引擎返回空页/限流页时自动跳过该通道，不影响其余通道；DDG 仅在 202/403/429 时熔断，普通 0 结果不会拖累后续题目。

### web_fetch(url, focus?)

- 普通网页优先用 Firecrawl Scrape 提取主内容（`onlyMainContent`，自动处理 JS 页面、反爬与广告噪声），返回正文前 1800 字；失败时回退本地代理直连（6s）和 Jina Reader；
- PDF 直链优先本地下载 + `pdftotext -layout`（保留表格列），失败再用 Firecrawl 解析；
- 网络层失败或遇到 403/429/451/502/503 时本地路径自动改直连短超时重试，仍失败则 Jina Reader 兜底；
- `strip_boilerplate()` 跳过页头导航：找到第一处连续出现多条长行的位置作为正文起点；
- 传入 `focus` 时在**整页正文**里找包含关键词的行（多词命中、数字/表格行优先，并带相邻两行），
  适合在长文或财报 PDF 里定位深埋在表格中的精确数字；
- 工具层强制原文核对：搜索后还没成功读过原文就想作答时，先要求调用 `web_fetch`；仍不读会自动抓取搜索结果第一名原文回填后再作答；
- 知乎个人主页走移动端公开 API 读取回答数/关注数。

## 5. 协议与轨迹

- 一次运行只输出一对 `<hb_result>…</hb_result>`，内部是单个 JSON 对象；
- `trace` 文件为 JSONL，`seq` 从 0 连续，`turn` 从 1 开始（system 行为 0），
  `time` 为 Unix 毫秒；tool 行不写 `content`，写 `name / arguments / result / end_time`；
- 输出前自动清除答案中可能出现的 key 字符串，答案去掉 Markdown 星号并压缩为纯文本。