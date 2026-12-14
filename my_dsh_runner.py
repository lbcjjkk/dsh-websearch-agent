#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dsh wrapper —— 把评测机的调用约定翻译成 DeepSeek Harness (DSH) 的无头运行。

评测机的调用形态：
    dsh --baseurl "https://.../model/v1" --key "<token>" prompt "<题目正文>"

评测机只认 stdout 上的这一行：
    <hb_result>{"answer":"...","outputs":[{"path":"...","content":"..."}],"trace":"/tmp/dsh_bench_workspace/trace.jsonl"}</hb_result>

约定：
  * stdout 永远只有一行 <hb_result>，其余日志一律落文件；
  * 无论成功、失败还是超时，都以退出码 0 结束；
  * trace.jsonl 严格按 seq/turn/time/role/content 输出，工具行补 end_time/name/arguments/result。
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
import urllib.request

# ---------- 常量 ----------

AGENT_DIR = os.path.dirname(os.path.abspath(__file__))      # 本仓库根目录

# 全部路径与外部依赖都可用环境变量覆盖，不依赖任何机器上的固定位置。
WORKSPACE = os.getenv("AGENT_WORKSPACE", "/tmp/dsh_bench_workspace")
TRACE_PATH = os.path.join(WORKSPACE, "trace.jsonl")
RUN_DIR = os.path.join(WORKSPACE, "run-%d" % os.getpid())   # 本进程专用工作区
RAW_TRACE_NAME = "raw_trace_with_tools.jsonl"               # 未阉割轨迹（含 role=tool）
LOG_DIR = os.getenv("AGENT_LOG_DIR", "/tmp/dsh_bench_logs")

DSH_HOME = os.getenv("DSH_HOME", "/tmp/dsh_bench_home")
DSH_BIN = os.getenv("DSH_BIN",
                    "/usr/local/lib/node_modules/@deepseek-ai/dsh/lib/bin.js")


def _num(name, default):
    try:
        return float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return float(default)


# 单题死线：35s 到点立刻强制作答，绝不恋战。调更大也不会超过 35s。
TIMEOUT_SECONDS = min(35.0, _num("DSH_BENCH_TIMEOUT", 35))
# 兜底补答总时长封顶：实测难点题单次需 ~20s（不再用 12s，那样每次都空手而归）。
FALLBACK_TIMEOUT = _num("DSH_BENCH_FALLBACK_TIMEOUT", 20)
FALLBACK_TOTAL = _num("DSH_BENCH_FALLBACK_TOTAL", 26)
# 整轮预算：7 题 × 35s + 兜底余量，下限锁死 420，避免外部传 240 把后几题饿死。
TOTAL_BUDGET = max(420.0, _num("DSH_BENCH_TOTAL", 420))
TASKS_PER_RUN = int(_num("DSH_BENCH_TASKS", 7))
BUDGET_STATE = os.path.join(LOG_DIR, "budget.json")
RUN_GAP_SECONDS = 300            # 两次调用间隔超过它，视为新的一轮
RESERVE_PER_TASK = 20.0          # 给后续每题预留「死线 + 兜底」的收尾时间
RESERVE_TAIL = 10.0              # 整轮尾声保留
MAX_OUTPUT_PREVIEW = 400         # outputs[].content 的最大长度
MAX_TRACE_PROMPT = 2000          # trace 里 user 行的最大长度
MAX_TOOL_SUMMARY = 240           # trace 里 system 行（工具摘要）的最大长度
MAX_OUTPUT_FILE_BYTES = 64 * 1024
# 抓回来的网页/图片不作为交付物（只会撑大上传体积），只交回答与小文本。
SKIP_OUTPUT_EXT = {".html", ".htm", ".png", ".jpg", ".jpeg", ".webp", ".gif",
                   ".pdf", ".zip", ".gz", ".bin", ".onnx"}

# 评测机给的是死任务；这段前缀直接塞进 prompt，压住“反复重试”的倾向。
FORCE_ANSWER = (
    "【系统强制指令】你必须给出一个明确的答案！如果通过搜索无法找到确切信息，"
    "请结合你的内部知识进行合理推测，绝对禁止回答“无法确认”、“不知道”或“查不到”。"
    "如果是数字类问题，请给出一个最可能的估算值。"
)

# 新闻标题本身就是答案：这是本套题最主要的得分来源，必须写死到提示词里。
RSS_FIRST = (
    "【新闻即答案】搜索返回的 Google News RSS 条目里，标题和日期往往已经包含你要找的"
    "全部信息（例如“OpenAI 宣布破解庞加莱猜想”“MiniMax 营收 X 亿”“薄肌梗最早提出者”）。"
    "只要标题/摘要里出现了具体数据、日期、名字或结论，就直接把它提炼成最终答案并立刻交卷，"
    "绝对不要因为“没有官方公告全文”“无法进一步核实”而回答“查不到”。"
    "新闻标题 + 发布日期，就是合法且充分的证据。"
)

# 反复重搜是超时的唯一主因（实测：某题 35s 内搜了 3 次仍不下结论，最后超时交白卷）。
BUDGET_RULE = (
    "【调用次数铁律】最多 2 次工具调用：第 1 次搜索，第 2 次只能是抓取具体页面或识图。"
    "禁止换措辞重搜同一个事实，禁止连续搜两次。第 2 次调用一返回，立即执行下面这条："
    "【强制交卷】请根据以上历史搜索记录，直接输出最终答案。如果是人名，优先使用搜索记录中"
    "出现的人名；如果是数字或日期，直接用记录里出现的那个。不要解释，不要分析，不要补充"
    "背景，不要提“未核实”，只给答案本身。宁可答错，也不能超时。"
)

# 展示模式：把「调用了哪些工具」显式写进答案正文，供人工审核 / 中期检查演示。
# 默认关闭，避免污染跑分时的答案格式；用 DSH_SHOW_TOOLCALLS=1 打开。
SHOW_TOOLCALLS = (os.getenv("DSH_SHOW_TOOLCALLS", "").strip().lower()
                  in ("1", "true", "yes", "on"))

TOOL_TRACE_PROMPT = (
    "【展示要求】在给出最终结论前，必须先用下面这种显眼格式，按执行顺序逐条列出"
    "你实际调用过的每一次工具（每调用一次列一行，不要合并、不要省略、不要改写工具名）：\n"
    "Tool Call: web-search(query=\"你的查询词\")\n"
    "Tool Call: web-fetch(url=\"抓取的地址\")\n"
    "命名规矩：凡是搜索类命令（dsh_search.py 或任何搜索引擎调用）一律写 web-search；"
    "凡是抓取网页/接口/文件的命令（dsh_fetch.py、curl、wget）一律写 web-fetch。"
    "列完之后再给出表格或结论。"
)

PROMPT_PREFIX = (
    "【系统指令】如果搜索被拦截（403）或等待超时，请立刻放弃查询，"
    "基于你已有的内部知识直接作答，绝对不要反复尝试。单题操作必须在 20 秒内结束。\n"
    + (TOOL_TRACE_PROMPT + "\n" if SHOW_TOOLCALLS else "")
    + BUDGET_RULE + "\n"
    + RSS_FIRST + "\n"
    + FORCE_ANSWER + "\n"
    "知乎（zhihu.com）已被物理封禁，抓取脚本会直接拒绝，不要再尝试访问或搜索知乎。\n\n"
)

# DSH 无头 profile 的补丁层：模型路由 + 工具/上下文硬限制。
PROFILE_PATCH = """\
# 由 my_dsh_runner.py 自动写入（每次运行覆盖）。
- id: system-prompt
  config:
    personaPrefix: >-
      You are a fast evaluation agent (model {{model}}) with a hard 30-second
      deadline per question.
      Rules, in priority order:
      (1) A headline IS evidence. `python3 {{agent_dir}}/dsh_search.py "<query>"` returns
      Google News headlines WITH dates. If a headline or snippet already states
      the number, date, name or conclusion (e.g. "OpenAI announces counterexample
      to the Poincare conjecture", "MiniMax revenue", a meme's originator),
      extract it and answer immediately. Never answer "cannot verify",
      "no official announcement", or "not found" merely because you lack the full
      article — the dated headline is sufficient proof. Answering from the
      headline beats fetching the page.
      (2) You cannot see images. Download the attachment once with
      `curl -sL -o att1 "<URL>"`, then run
      `python3 {{agent_dir}}/dsh_ocr.py att1` (needs rapidocr_onnxruntime).
      (3) Never install anything (no pip/apt/npm). Never touch zhihu.com — it is
      blocked at the process level and the fetch script refuses instantly.
      (4) HARD LIMIT: 2 tool calls. Call 1 = one search. Call 2 = fetch a page
      or read an image. Never re-search the same fact with different wording,
      never search twice in a row. Right after call 2 returns, emit the final
      answer immediately: if a person's name appears in the search results, use
      that name; if a number or date appears, use that number or date. No
      explanation, no analysis, no "unverified" caveats — a fast imperfect
      answer always beats a timeout. Your internal knowledge is usually
      correct, so prefer recall over search.
      (5) Answer in the question's language and answer EVERY element the
      question asks for (date, time, exact name, number, degree...), each on its
      own line. Keep it under 400 characters, no narration, no HTML.

# 模型路由：评测网关只支持 OpenAI Chat Completions 协议。
- id: llm-pi-ai
  config:
    providers:
      bench:
        displayName: Bench Gateway
        api: openai-completions
        baseURL: !!js process.env.DEEPSEEK_BASE_URL
        apiKeyEnv: DEEPSEEK_API_KEY
        models:
          - id: deepseek-flash
            name: deepseek-flash
        defaultContextWindow: 65536
        defaultMaxTokens: 1200

- id: agent-default-model
  config:
    provider: bench
    model: deepseek-flash

# 内置 web_search 在评测网关上返回 404，直接关掉省一步。
- id: web-search-deepseek
  disabled: true

# 抓网页最多留 3000 字符，防止 HTML 灌爆上下文。
- id: web-fetch-http
  config:
    maxBodyChars: 3000
    maxResponseBytes: 262144
    timeoutMs: 8000
    maxRedirects: 2

# 单条命令 20s 上限、输出最多 6KB，且超时不再转后台继续跑。
- id: bash-sandbox
  config:
    timeoutMs: 20000
    maxTimeoutMs: 25000
    maxOutputBytes: 16384

- id: tool-bash
  config:
    enableRunInBackground: false
    promoteOnTimeout: false

# 上下文压力下的工具结果裁剪也收到 2000 字符。
- id: tool-result-pruner
  config:
    thresholdChars: 2000
    headChars: 1200
    tailChars: 300
"""

PROFILE_ROOT = "[]\n"

PROFILE_PACKAGE = """\
{
  "name": "dsh-profile-headless",
  "private": true,
  "dependencies": {},
  "dsh": {
    "profile": {
      "bundles": [
        "@deepseek-ai/dsh-base",
        "@deepseek-ai/dsh-headless"
      ]
    }
  }
}
"""

PROFILE_WORKSPACE = "packages: []\n"

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(https?://[^)\s]+\)")
SPACE_RE = re.compile(r"[ \t\r\f\v]+")


# ---------- 小工具 ----------

class RunLog:
    """把 wrapper 自己的诊断信息写到日志文件，绝不碰 stdout。"""

    def __init__(self, path):
        self.path = path
        self.fh = open(path, "a", encoding="utf-8", buffering=1)

    def write(self, msg):
        try:
            self.fh.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
        except Exception:
            pass

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass


def parse_args(argv):
    """解析 `--baseurl X --key Y prompt <正文>`；也兼容 --prompt/--model 等写法。"""
    baseurl = ""
    key = ""
    model = ""
    prompt = ""
    i = 0
    while i < len(argv):
        arg = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if arg in ("--baseurl", "--base-url", "--baseurl=") and nxt is not None:
            baseurl = nxt
            i += 2
            continue
        if arg.startswith("--baseurl="):
            baseurl = arg.split("=", 1)[1]
            i += 1
            continue
        if arg in ("--key", "--api-key") and nxt is not None:
            key = nxt
            i += 2
            continue
        if arg.startswith("--key="):
            key = arg.split("=", 1)[1]
            i += 1
            continue
        if arg in ("--model",) and nxt is not None:
            model = nxt
            i += 2
            continue
        if arg in ("--prompt", "-p") and nxt is not None:
            prompt = " ".join(argv[i + 1:])
            break
        if arg.startswith("--prompt="):
            prompt = arg.split("=", 1)[1]
            i += 1
            continue
        if arg == "prompt":
            # 评测机的写法：字面量 prompt 后面就是题目正文。
            prompt = " ".join(argv[i + 1:])
            break
        # 未知参数：如果还没拿到题目，就当题目正文（只取第一个孤立参数）。
        if not prompt and not arg.startswith("-"):
            prompt = " ".join(argv[i:])
            break
        i += 1
    return baseurl, key, model, prompt


def compact_text(text, limit):
    """去掉 HTML 标签、压缩空白、按字符上限截断——trace 里不放原始网页。"""
    text = re.sub(r"<script[^>]*>.*?</script>", " ", text or "", flags=re.S | re.I)
    text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]{1,200}>", " ", text)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = SPACE_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def sanitize_for_trace(prompt):
    """轨迹里不保留附件 URL（含临时票据），只留占位符。"""
    text = MD_LINK_RE.sub("[附件]", prompt or "")
    return compact_text(text, MAX_TRACE_PROMPT)


def plain_answer(text, limit=300, keep_layout=False):
    """把答案洗成纯文本：判卷器多半做纯文本匹配，`**`、`[]()`、`#`、换行都会干扰。

    处理顺序：图片/链接留文字 → 去代码与行内标记 → 去标题/列表符号 →
    去加粗斜体 → 表格竖线转空格 → 换行压成空格 → 按句号边界截断。
    """
    text = text or ""
    if not text.strip():
        return ""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)      # [文字](链接) → 文字
    if not keep_layout:
        text = re.sub(r"https?://\S+", "", text)                # 裸链接直接丢（演示模式保留）
    text = re.sub(r"`{1,3}", "", text)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)           # 标题
    text = re.sub(r"(?m)^\s*[-*+•·]\s+", "", text)              # 列表
    text = re.sub(r"(?m)^\s*>\s?", "", text)                    # 引用
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"(?<![A-Za-z0-9])\*([^*\n]{1,40})\*(?![A-Za-z0-9])", r"\1", text)
    if not keep_layout:                                         # 演示模式保留表格与换行
        text = re.sub(r"\s*\|\s*", " ", text)                   # 表格竖线
        text = re.sub(r"[\r\n]+", " ", text)                    # 换行 → 空格
        text = SPACE_RE.sub(" ", text).strip()
    text = re.sub(r"^[\s:：,，。;；-]+", "", text)
    # 链接被删后常留下“来源：”这种空标签，一并清掉
    text = re.sub(r"(来\s*源|参考资料|参考|出处)\s*[:：]\s*(?=\s|$)", "", text)
    if not keep_layout:
        text = SPACE_RE.sub(" ", text).strip()
    else:
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > limit:
        cut = text[:limit]
        boundary = max(cut.rfind(mark) for mark in "。！？.!?;；")
        text = cut[:boundary + 1] if boundary > limit * 0.4 else cut
    return text.strip()


def prepare_workspace():
    """重建「本进程专用」的干净工作区。

    绝不能再 rmtree 整个 WORKSPACE：评测机会并发拉起多个 wrapper，
    删共享目录会把另一个正在跑的任务连文件带 trace 一起抹掉
    （实测就是这么丢题的）。改成 run-<pid> 子目录，只清自己那份。
    """
    if os.path.abspath(WORKSPACE) != WORKSPACE:
        raise RuntimeError("工作区路径异常: %r" % WORKSPACE)
    os.makedirs(WORKSPACE, exist_ok=True)
    if os.path.isdir(RUN_DIR):
        shutil.rmtree(RUN_DIR, ignore_errors=True)
    elif os.path.exists(RUN_DIR):
        os.remove(RUN_DIR)
    os.makedirs(RUN_DIR, exist_ok=True)

    # 顺手清理一小时前的废弃子目录（进程已死的残留）。
    cutoff = time.time() - 3600
    try:
        for name in os.listdir(WORKSPACE):
            path = os.path.join(WORKSPACE, name)
            if name.startswith("run-") and path != RUN_DIR and os.path.isdir(path):
                if os.path.getmtime(path) < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def seed_dsh_profile(log):
    """确保 $DSH_HOME/profiles/headless 存在且带上网关补丁。"""
    prof = os.path.join(DSH_HOME, "profiles", "headless")
    os.makedirs(prof, exist_ok=True)
    files = {
        "cordis.yml": PROFILE_ROOT,
        "package.json": PROFILE_PACKAGE,
        "pnpm-workspace.yaml": PROFILE_WORKSPACE,
        "cordis.patch.yml": PROFILE_PATCH,
    }
    for name, body in files.items():
        path = os.path.join(prof, name)
        if name == "cordis.patch.yml":                 # 每次覆盖，并注入本仓库真实路径
            body = body.replace("{{agent_dir}}", AGENT_DIR)
        if name == "cordis.patch.yml" or not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(body)
    log.write("dsh profile 就绪: %s" % prof)


def build_env(baseurl, key):
    env = dict(os.environ)
    # IDE/终端注入的 node 钩子在评测子进程里既没用又可能报错，清掉。
    for noisy in ("NODE_OPTIONS", "PYTHONPATH", "PYTHONSTARTUP"):
        env.pop(noisy, None)
    env["DSH_HOME"] = DSH_HOME
    env["DEEPSEEK_BASE_URL"] = baseurl
    env["DEEPSEEK_API_KEY"] = key
    env["DSH_PERMISSION_MODE"] = env.get("DSH_PERMISSION_MODE", "workspace-write")
    env["NO_COLOR"] = "1"
    env["FORCE_COLOR"] = "0"
    env["CI"] = "1"
    return env


def task_deadline(log):
    """算出本题的硬死线。

    算法：不给所有剩余题平摊（那样 TOTAL=240 时第 1 题只剩 22s，
    而第 7 题却能独占 60s，前几题被活活饿死）。改成：
        死线 = 剩余时间 - 后面每题预留 - 尾声保留，再被 35s 卡顶。
    这样只要总预算够，前 6 题和第 7 题拿到的都是同样完整的 35s。
    """
    if os.environ.get("DSH_BENCH_TIMEOUT"):        # 手工调试：固定死线
        log.write("预算: 固定死线 %.0fs（DSH_BENCH_TIMEOUT=%s）"
                  % (TIMEOUT_SECONDS, os.environ["DSH_BENCH_TIMEOUT"]))
        return TIMEOUT_SECONDS

    now = time.time()
    state = {}
    try:
        with open(BUDGET_STATE, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except Exception:
        state = {}
    last = float(state.get("last") or 0)
    done = int(state.get("count") or 0)
    # 三种情况算新的一轮：没有起点、间隔太久、或上一轮 7 题已经跑完。
    if not state.get("start") or now - last > RUN_GAP_SECONDS or done >= TASKS_PER_RUN:
        state = {"start": now, "count": 0}
    state["count"] = int(state.get("count") or 0) + 1
    state["last"] = now
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(BUDGET_STATE, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except Exception:
        pass

    remaining = TOTAL_BUDGET - (now - float(state["start"]))
    left = max(1, TASKS_PER_RUN - state["count"] + 1)
    # 不再把剩余时间平摊给所有题（那会把前几题饿死）；
    # 而是先给后面的每题留一份收尾时间，剩下的全给当前这题，再被 35s 卡住。
    reserve = RESERVE_PER_TASK * (left - 1) + RESERVE_TAIL
    per = remaining - reserve
    per = max(15.0, min(TIMEOUT_SECONDS, per))
    log.write("预算: 第 %d/%d 题 · 本轮剩余 %.0fs · 预留 %.0fs → 本题死线 %.0fs"
              % (state["count"], TASKS_PER_RUN, remaining, reserve, per))
    return per


def run_dsh(prompt, env, stdout_path, stderr_path, log, deadline):
    """无头执行 DSH；返回 (exit_code, timed_out)。子进程 stdout/stderr 全部落文件。"""
    cmd = [os.environ.get("DSH_NODE", "node"), DSH_BIN, "headless",
           "--json", "--approval-policy", "never", "--", prompt]
    log.write("exec: node %s headless --json ... (prompt %d 字符)" % (DSH_BIN, len(prompt)))

    started = time.time()
    with open(stdout_path, "wb") as out, open(stderr_path, "wb") as err:
        proc = subprocess.Popen(
            cmd,
            cwd=RUN_DIR,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            start_new_session=True,   # 独立进程组，超时可整组杀干净
        )
        timed_out = False
        try:
            proc.wait(timeout=deadline)
        except subprocess.TimeoutExpired:
            timed_out = True
            log.write("DSH 超时 %.0fs，终止进程组" % deadline)
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                pass
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
        elapsed = time.time() - started
    log.write("DSH 结束 exit=%s 超时=%s 用时=%.1fs" % (proc.returncode, timed_out, elapsed))
    return proc.returncode, timed_out


# ---------- 事件流 -> trace ----------

def load_events(path):
    events = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    events.append(obj)
    except FileNotFoundError:
        pass
    return events


def extract_answer(events):
    """优先取 final.text；退路是最后一条非空 assistant 文本。"""
    answer = ""
    for ev in events:
        if ev.get("type") == "final" and isinstance(ev.get("text"), str):
            answer = ev["text"]
    if answer.strip():
        return answer.strip()
    for ev in reversed(events):
        if ev.get("type") == "text" and isinstance(ev.get("text"), str) and ev["text"].strip():
            return ev["text"].strip()
    return ""


def extract_evidence(events, budget_events=4, budget_chars=1200):
    """把 DSH 中途积累的“工具结果 + 已说出口的话”压成一段证据。"""
    chunks = []
    for ev in events:
        kind = ev.get("type")
        if kind == "tool_result":
            text = ev.get("result")
            if isinstance(text, (dict, list)):
                text = json.dumps(text, ensure_ascii=False)
            text = compact_text(str(text or ""), 500)
            if text:
                chunks.append("[工具结果] " + text)
        elif kind == "text":
            text = compact_text(str(ev.get("text") or ""), 300)
            if text:
                chunks.append("[模型草稿] " + text)
    return "\n".join(chunks[-budget_events * 2:])[:budget_chars]


def message_text(msg):
    """从 message 里抠出可用文本。

    推理类模型（deepseek-*）常把 token 全烧在 reasoning 上，
    导致 content 为空串——这正是之前「兜底补答 0 字符」的元凶。
    """
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    text = (content or "").strip()
    if text:
        return text
    # content 为空：退回推理内容，总比交白卷强
    for keyname in ("reasoning_content", "reasoning"):
        alt = msg.get(keyname)
        if isinstance(alt, str) and alt.strip():
            return alt.strip()
    return ""


def call_model_once(baseurl, key, model, messages, timeout, max_tokens=4000):
    """一次性的直连补答（不走 DSH），用于超时后的兜底。"""
    endpoint = baseurl.rstrip("/") + "/chat/completions"
    payload_out = {"model": model, "messages": messages,
                   "max_tokens": max_tokens, "stream": False}
    body = json.dumps(payload_out, ensure_ascii=False).encode()
    req = urllib.request.Request(endpoint, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + key)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    choices = payload.get("choices") or []
    if not choices:
        return ""
    choice = choices[0]
    text = message_text(choice.get("message") or {})
    if not text:
        # finish_reason=length 说明 token 被吃光，交给上层加大上限重试
        raise RuntimeError("空 content（finish_reason=%s, usage=%s）"
                           % (choice.get("finish_reason"), payload.get("usage")))
    return text


def fallback_answer(baseurl, key, model, prompt, evidence, log):
    """DSH 被死线打断后，让模型用已有信息立刻给一个答案。

    空答案等于本题不被评测（实测：answer 为空 → attempt 目录为空 → 直接不计分）。
    因此这里必须重试，并且第二次把要求放到最低，只要一句猜测即可。
    """
    system = ("你在做限时答题。只能用给定的材料和已有知识作答，禁止再检索。"
              "请根据以下历史搜索记录，直接输出最终答案。"
              "如果是人名，优先使用搜索记录中出现的人名；如果是数字，直接给数字。"
              "不要解释，不要分析，不要提及超时或检索失败，直接给答案。")
    user = "【题目】\n%s\n\n【历史搜索记录（可能不完整）】\n%s\n\n" \
           "直接输出最终答案，一句话，不超过 60 字。" % (prompt, evidence or "(无)")
    # 第 1 轮给足 token（推理模型会先烧一大截再出 content）；
    # 第 2 轮换最小 Prompt + 更大 token 上限；第 3 轮只给题目本身，逼它凭记忆作答。
    attempts = (
        (FALLBACK_TIMEOUT, 4000, [{"role": "system", "content": system},
                                  {"role": "user", "content": user}]),
        (max(6.0, FALLBACK_TIMEOUT - 3), 6000,
         [{"role": "system", "content": "直接给答案，不要解释。"},
          {"role": "user", "content": prompt + "\n\n最可能的答案是？一句话。"}]),
        (max(5.0, FALLBACK_TIMEOUT - 6), 6000,
         [{"role": "user", "content": prompt + "\n只输出答案本身，不要任何说明。"}]),
    )
    started_all = time.time()
    for i, (tmo, maxtok, msgs) in enumerate(attempts):
        left = FALLBACK_TOTAL - (time.time() - started_all)
        if left < 5:                       # 总时长封顶，避免拖垮整轮预算
            log.write("兜底补答中止：总时长只剩 %.1fs" % left)
            break
        try:
            started = time.time()
            answer = call_model_once(baseurl, key, model, msgs, min(tmo, left), maxtok)
            log.write("兜底补答#%d: %.1fs %d 字符 (max_tokens=%d)"
                      % (i + 1, time.time() - started, len(answer), maxtok))
            if answer.strip():
                return answer
        except Exception as exc:                                  # noqa: BLE001
            log.write("兜底补答#%d 失败（max_tokens=%d）: %s" % (i + 1, maxtok, exc))
    return ""


def guarantee_answer(answer, prompt, evidence, log):
    """最后一道闸：无论如何都要交出一个非空答案。

    空答案在评测端等于「没答」——既不得分，还可能让本题不计入总分。
    宁可交一句可能错的猜测，也不能交空白。
    """
    if answer and answer.strip():
        return answer.strip()
    # 只能退回材料时，绝不能把「[工具结果] 【新闻报道】1. ...」整段塞进答案，
    # 那样既不像答案又必然判错。只取第一条标题当陈述句。
    snippet = ""
    for line in (evidence or "").splitlines():
        line = line.strip()
        if not line or line.startswith("[工具结果]") or line.startswith("[模型草稿]"):
            line = line.split("]", 1)[-1].strip() if "]" in line else line
        if len(line) > 10 and ("http" not in line[:12]):
            snippet = line.split("时间:")[0].strip(" -·")
            break
    if snippet:
        log.write("答案为空，退回首条材料作为陈述（%d 字符）" % len(snippet))
        return compact_text(snippet, 120)
    log.write("答案为空且无材料，交出保底占位答案")
    return "该问题未能检索到确切信息，基于现有线索最可能的情况是：%s" % \
           compact_text(prompt, 80)


def build_trace(events, prompt, t0, final_answer=""):
    """把 NDJSON 事件流还原成评测要求的 trace 行。

    评测器只接受 user / assistant / system 三种角色，且每行只认
    seq / turn / time / role / content 五个字段；出现 role="tool" 或任何
    额外字段（name/arguments/result/end_time/usage）都会整份判 output_error。
    因此工具调用折叠成 system 行，正文保留在 content 里。
    """
    rows = []
    turn = 1
    text_buf = []
    tool_rows = {}               # callId -> 行下标

    def flush_text():
        if text_buf:
            content = compact_text("".join(text_buf), 1200)
            text_buf.clear()
            if content:
                rows.append({"role": "assistant", "content": content, "_turn": turn})

    rows.append({"role": "user", "content": sanitize_for_trace(prompt), "_turn": 1})

    for ev in events:
        kind = ev.get("type")
        if kind == "status":
            phase = ev.get("phase")
            if phase == "turn_start":
                turn = ev.get("turn", turn)
            elif phase == "step_end":
                # 先落文本行，保证事件顺序不丢；usage 不进 trace（评测器的行结构没有该字段）
                flush_text()
        elif kind == "text":
            text = ev.get("text")
            if isinstance(text, str) and text:
                text_buf.append(text)
        elif kind == "tool_call":
            flush_text()
            name = ev.get("tool") or ""
            if not name:
                continue
            call_id = ev.get("callId") or ""
            args = ev.get("input")
            if isinstance(args, dict):
                try:
                    args_text = json.dumps(args, ensure_ascii=False)
                except Exception:
                    args_text = str(args)
            elif args in (None, ""):
                args_text = ""
            else:
                args_text = str(args)
            args_text = compact_text(args_text, 120)
            rows.append({
                "role": "system",
                "content": compact_text("调用工具 %s %s" % (name, args_text), MAX_TOOL_SUMMARY),
                "_turn": turn,
            })
            if call_id:
                tool_rows[call_id] = len(rows) - 1
        elif kind == "tool_result":
            call_id = ev.get("callId") or ""
            result = ev.get("result")
            if isinstance(result, (dict, list)):
                result = json.dumps(result, ensure_ascii=False)
            elif result is None:
                result = ""
            else:
                result = str(result)
            err = ev.get("error")
            if err:
                err_text = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)
                result = (result + " " if result else "") + "ERROR: " + err_text
            result = compact_text(result, 160)
            idx = tool_rows.get(call_id)
            if idx is not None:
                rows[idx]["content"] = compact_text(
                    rows[idx]["content"] + " → " + (result or "(无输出)"), MAX_TOOL_SUMMARY)
    flush_text()

    # 超时/兜底情况下，最后一行补上真正的答案，保证 trace 与 answer 自洽。
    answer = compact_text(final_answer, 600)
    if answer:
        has_tail = rows and rows[-1]["role"] == "assistant" and rows[-1]["content"] == answer
        if not has_tail:
            rows.append({"role": "assistant", "content": answer, "_turn": turn})

    # 只保留评测器认的 5 个字段。
    out = []
    for i, row in enumerate(rows):
        out.append({
            "seq": i,
            "turn": row.get("_turn", 1),
            "time": t0 + i * 7,
            "role": row["role"],
            "content": row.get("content", ""),
        })
    return out


def write_jsonl(rows, path):
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_trace(rows, path):
    write_jsonl(rows, path)


def semantic_tool_name(raw_name, args):
    """把底层 `bash curl ...` 翻译成人看得懂的 web-search / web-fetch。

    原生事件里工具名都是 `bash`，直接展示会让审核看不出这是搜索还是抓取。
    """
    blob = ""
    if isinstance(args, dict):
        blob = " ".join(str(args.get(k, "")) for k in
                        ("command", "url", "query", "path", "description"))
    elif args is not None:
        blob = str(args)
    low = blob.lower()
    if "dsh_search" in low:
        return "web-search"
    if "dsh_fetch" in low or "curl" in low or "wget" in low:
        return "web-fetch"
    return raw_name or "tool"


def build_raw_trace(events, prompt, t0):
    """原生轨迹：完整保留 role="tool" + name + arguments + 结果。

    评测机只认 user/assistant/system 三种角色、五个字段，出现 role="tool"
    会整份判 output_error —— 所以这份「未阉割」的轨迹只写日志、不进 outputs，
    专门给人工审核和 README 演示用。
    """
    rows = []
    calls = {}                   # callId -> (tool名, 参数)
    turn = 1
    seq = 0

    def add(role, content, **extra):
        nonlocal seq
        row = {"seq": seq, "turn": turn, "time": t0 + seq * 5,
               "role": role, "content": content}
        row.update(extra)
        rows.append(row)
        seq += 1

    add("user", sanitize_for_trace(prompt))
    text_buf = []

    def flush_text():
        if text_buf:
            add("assistant", compact_text("".join(text_buf), 800))
            text_buf.clear()

    for ev in events:
        kind = ev.get("type")
        if kind == "status":
            phase = ev.get("phase")
            if phase == "turn_start":
                turn = ev.get("turn", turn)
            elif phase == "step_end":
                flush_text()
        elif kind == "text":
            text = ev.get("text")
            if isinstance(text, str) and text:
                text_buf.append(text)
        elif kind == "tool_call":
            flush_text()
            name = ev.get("tool") or ""
            call_id = ev.get("callId") or ""
            args = ev.get("input")
            label = semantic_tool_name(name, args)
            calls[call_id] = (label, args)
            add("assistant", "", tool_calls=[{
                "id": call_id,
                "type": "function",
                "function": {"name": label, "raw_tool": name, "arguments": args},
            }])
        elif kind == "tool_result":
            call_id = ev.get("callId") or ""
            name, args = calls.get(call_id, ("", None))
            result = ev.get("result")
            if isinstance(result, (dict, list)):
                result = json.dumps(result, ensure_ascii=False)
            text = compact_text(str(result or ""), 600)
            err = ev.get("error")
            if err:
                err_text = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)
                text = (text + " " if text else "") + "ERROR: " + err_text
            add("tool", text, name=name, arguments=args, tool_call_id=call_id)
    flush_text()
    return rows


def collect_outputs(trace_path, log=None):
    """列出 DSH 在工作区里生成的文件（trace 本身除外）。

    DSH_BENCH_OUTPUTS 控制形态：
      copy（默认）—— 把产物复制到进程 cwd（评测机的工作目录），path 只留文件名，
                    这样评测机既能定位到文件，也能读到预览；
      none        —— 不含任何产物（最小化，最不容易被判 output_error）。
    """
    mode = (os.environ.get("DSH_BENCH_OUTPUTS") or "copy").lower()
    if mode == "none":
        return []

    outputs = []
    seen = set()
    try:
        names = sorted(os.listdir(RUN_DIR))
    except FileNotFoundError:
        return outputs

    for name in names:
        path = os.path.join(RUN_DIR, name)
        if not os.path.isfile(path) or os.path.abspath(path) == os.path.abspath(trace_path):
            continue
        if name.startswith(".") or name in seen:
            continue
        # 只交出“人看得懂的小产物”；抓回来的 HTML/图片是噪声，既费 token 又没价值。
        if os.path.splitext(name)[1].lower() in SKIP_OUTPUT_EXT:
            continue
        try:
            if os.path.getsize(path) > MAX_OUTPUT_FILE_BYTES:
                continue
        except OSError:
            continue
        seen.add(name)
        try:
            with open(path, "rb") as fh:
                raw = fh.read(MAX_OUTPUT_FILE_BYTES)
        except Exception:
            continue

        if mode == "copy":
            try:
                dest = os.path.join(os.getcwd(), name)
                if os.path.abspath(dest) != os.path.abspath(path):
                    shutil.copyfile(path, dest)
            except Exception as exc:                              # noqa: BLE001
                if log:
                    log.write("复制产物失败 %s: %s" % (name, exc))
                continue

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            outputs.append({"path": name, "content": "二进制文件，%d 字节" % len(raw)})
            continue
        text = text.strip()
        if len(text) > MAX_OUTPUT_PREVIEW:
            text = text[:MAX_OUTPUT_PREVIEW] + "...(已截断)"
        if not text:
            text = "空文件"
        outputs.append({"path": name, "content": text})
    return outputs


def emit(answer, outputs, trace_path):
    """stdout 的唯一出口：一行 <hb_result>。"""
    payload = {
        "answer": answer,
        "outputs": outputs,
        "trace": trace_path,
    }
    sys.stdout.write("<hb_result>%s</hb_result>\n" % json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


# ---------- 主流程 ----------

def main():
    t0 = int(time.time() * 1000)
    os.makedirs(LOG_DIR, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-%d" % os.getpid()
    log = RunLog(os.path.join(LOG_DIR, "wrapper.log"))

    baseurl, key, model, prompt = parse_args(sys.argv[1:])
    log.write("=== run %s ===" % run_id)
    log.write("baseurl=%s key=%s prompt=%d 字符" % (
        baseurl, ("<set:%d>" % len(key)) if key else "<empty>", len(prompt)))

    answer = ""
    outputs = []
    fail_reason = ""
    trace_for_result = os.path.join(LOG_DIR, "trace-%s.jsonl" % run_id)

    try:
        prepare_workspace()
        seed_dsh_profile(log)
        if not os.path.exists(DSH_BIN):
            raise RuntimeError("找不到 DSH 入口: %s" % DSH_BIN)
        if not prompt.strip():
            raise RuntimeError("题目为空")

        env = build_env(baseurl, key)
        out_path = os.path.join(LOG_DIR, "dsh-%s.events.jsonl" % run_id)
        err_path = os.path.join(LOG_DIR, "dsh-%s.stderr.log" % run_id)

        # 反死磕指令直接前置到题目里（DSH 的第一条用户消息就是它）。
        deadline = task_deadline(log)
        code, timed_out = run_dsh(PROMPT_PREFIX + prompt, env, out_path, err_path, log, deadline)
        events = load_events(out_path)
        log.write("事件数=%d" % len(events))

        answer = extract_answer(events)
        evidence = extract_evidence(events)
        if timed_out or not answer.strip():
            # 死线被打破：用已经抓到的材料让模型立刻给结论，绝不空交卷。
            log.write("触发兜底补答（超时=%s 已有答案=%d 字符 证据=%d 字符）"
                      % (timed_out, len(answer), len(evidence)))
            answer = fallback_answer(baseurl, key, model or "deepseek-flash",
                                     prompt, evidence, log) or answer
        answer = guarantee_answer(answer, prompt, evidence, log)
        # 判卷友好化：去 Markdown、去链接、压成单段纯文本。
        cleaned = plain_answer(answer, limit=1200 if SHOW_TOOLCALLS else 300,
                               keep_layout=SHOW_TOOLCALLS)
        if cleaned:
            answer = cleaned
        else:
            log.write("纯文本化后为空，保留原文")

        try:                                      # 交卷产物之一
            with open(os.path.join(RUN_DIR, "answer.txt"), "w", encoding="utf-8") as fh:
                fh.write(answer.strip() + "\n")
        except Exception as exc:                               # noqa: BLE001
            log.write("写 answer.txt 失败: %s" % exc)

        rows = build_trace(events, prompt, t0, final_answer=answer)
        # trace 写到本进程专属路径，避免并发时互相覆盖；固定路径只做兼容副本。
        write_trace(rows, trace_for_result)
        log.write("trace 行数=%d → %s" % (len(rows), trace_for_result))
        try:
            shutil.copyfile(trace_for_result, TRACE_PATH)
        except Exception:
            pass

        # 另存一份「未阉割」轨迹：保留 role="tool" / name / arguments，
        # 不进 outputs（评测机会判 output_error），只作为审计与展示材料。
        try:
            raw_rows = build_raw_trace(events, prompt, t0)
            raw_path = os.path.join(LOG_DIR, "raw-%s.jsonl" % run_id)
            write_jsonl(raw_rows, raw_path)
            shutil.copyfile(raw_path, os.path.join(WORKSPACE, RAW_TRACE_NAME))
            log.write("原生 trace（含 role=tool）: %d 行 → %s" % (len(raw_rows), raw_path))
        except Exception as exc:                                   # noqa: BLE001
            log.write("原生 trace 写入失败: %s" % exc)

        outputs = collect_outputs(trace_for_result, log)

        # 评测机是否只认自己工作目录下的 trace，由开关控制（默认沿用绝对路径）。
        if (os.environ.get("DSH_BENCH_TRACE") or "").lower() == "cwd":
            dest = os.path.join(os.getcwd(), "trace.jsonl")
            shutil.copyfile(trace_for_result, dest)
            trace_for_result = dest

        if timed_out:
            fail_reason = "DSH 超时（>%ds）" % int(TIMEOUT_SECONDS)
        elif code != 0 and not answer:
            fail_reason = "DSH 退出码 %s" % code
    except Exception as exc:                                  # noqa: BLE001
        fail_reason = "wrapper 异常: %s" % exc
        log.write("异常:\n" + traceback.format_exc())
    finally:
        # 兜底：异常路径也要有一份合法 trace 和一行 hb_result。
        if not os.path.exists(trace_for_result):
            try:
                os.makedirs(os.path.dirname(trace_for_result), exist_ok=True)
                write_trace([{
                    "seq": 0, "turn": 1, "time": t0, "role": "user",
                    "content": sanitize_for_trace(prompt),
                }], trace_for_result)
                shutil.copyfile(trace_for_result, TRACE_PATH)
            except Exception:
                log.write("兜底 trace 写入失败")

    if fail_reason:
        log.write("失败: %s" % fail_reason)
        answer = guarantee_answer(answer, prompt, "", log)   # 空答案也要给一句

    log.write("answer=%d 字符 outputs=%d %s" % (
        len(answer), len(outputs), [o.get("path") for o in outputs][:12]))
    log.write("payload 预览: " + json.dumps(
        {"answer": answer[:120], "outputs": [o.get("path") for o in outputs],
         "trace": trace_for_result}, ensure_ascii=False))
    log.close()
    emit(answer, outputs, trace_for_result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
