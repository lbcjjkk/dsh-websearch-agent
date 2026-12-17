#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""联网搜索 Agent（ReAct 工具调用循环）。

协议（Harness Bench）：
    dsh --baseurl <模型地址> --key <临时凭据> prompt "<题目>"

工作流程：
    1) 若题目带图片附件：下载 → OCR（无文字时再用多模态模型读图）；
    2) 进入决策循环：模型自己决定调用 web_search / web_fetch，
       工具结果回填给模型，直到模型给出最终答案或步数/时间预算用尽；
    3) 写出 answer.txt 与轨迹 jsonl，在 stdout 输出 <hb_result>{...}</hb_result>。

依赖：同目录的 dsh_search.py（多通道搜索）、dsh_fetch.py（网页抓取）、dsh_ocr.py（OCR）。
"""
import base64
import importlib.util
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))

# --------------------------------------------------------------------------
# 参数
# --------------------------------------------------------------------------
MAX_ROUNDS = int(os.environ.get("AGENT_MAX_ROUNDS", "12"))         # 最多几轮模型决策
DEADLINE_SECONDS = float(os.environ.get("AGENT_DEADLINE", "52"))  # 单题总时间预算（兼顾 60s 预检）
CALL_TIMEOUT = float(os.environ.get("AGENT_CALL_TIMEOUT", "22"))  # 单次模型调用超时
PLAN_TOKENS = int(os.environ.get("AGENT_PLAN_TOKENS", "640"))     # 决策轮输出上限
ANSWER_TOKENS = int(os.environ.get("AGENT_ANSWER_TOKENS", "720")) # 作答轮输出上限
SEARCH_TOP = int(os.environ.get("AGENT_SEARCH_TOP", "5"))         # 每次搜索保留条数
SEARCH_SNIPPET = int(os.environ.get("AGENT_SNIPPET", "150"))      # 摘要截断
FETCH_CHARS = int(os.environ.get("AGENT_FETCH_CHARS", "1000"))     # 抓取正文截断
MODEL = os.environ.get("AGENT_MODEL", "deepseek-flash")
LOG_DIR = os.environ.get("AGENT_LOG_DIR", "/tmp/dsh_agent_logs")

MD_LINK_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")
WS_RE = re.compile(r"\s+")

START_TS = time.time()
_LOG_FILE = ""


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    try:
        with open(_LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def compact(text, limit):
    text = WS_RE.sub(" ", text or "").strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def time_left():
    return DEADLINE_SECONDS - (time.time() - START_TS)


def elapsed_ms(t0):
    return int((time.time() - t0) * 1000)


# --------------------------------------------------------------------------
# 参数解析（协议固定 6 个参数，兼容 --prompt / 直接给题干的写法）
# --------------------------------------------------------------------------
def parse_args(argv):
    baseurl = key = prompt = ""
    i = 0
    while i < len(argv):
        a = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if a in ("--baseurl", "--base-url") and nxt is not None:
            baseurl, i = nxt, i + 2
            continue
        if a.startswith("--baseurl="):
            baseurl, i = a.split("=", 1)[1], i + 1
            continue
        if a in ("--key", "--api-key") and nxt is not None:
            key, i = nxt, i + 2
            continue
        if a.startswith("--key="):
            key, i = a.split("=", 1)[1], i + 1
            continue
        if a in ("--model",) and nxt is not None:
            global MODEL
            MODEL = nxt
            i += 2
            continue
        if a in ("prompt", "--prompt", "-p") and nxt is not None:
            prompt = " ".join(argv[i + 1:])
            break
        if a.startswith("--prompt="):
            prompt = a.split("=", 1)[1]
            break
        if not prompt and not a.startswith("-"):
            prompt = " ".join(argv[i:])
            break
        i += 1
    return baseurl, key, prompt


# --------------------------------------------------------------------------
# 模型调用（显式走平台代理 + 系统 CA）
# --------------------------------------------------------------------------
_OPENER = None


def model_opener():
    global _OPENER
    if _OPENER is not None:
        return _OPENER
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or ""
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    ca = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE") or ""
    try:
        ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
    except Exception:
        ctx = ssl.create_default_context()
    handlers.append(urllib.request.HTTPSHandler(context=ctx))
    _OPENER = urllib.request.build_opener(*handlers)
    return _OPENER


USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0}


def chat(baseurl, key, messages, tools=None, max_tokens=400, timeout=20.0, extra=None):
    """一次非流式 chat/completions；返回 (message_dict, usage_dict)。"""
    body = {"model": MODEL, "messages": messages, "stream": False,
            "temperature": 0, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if extra:
        body.update(extra)
    req = urllib.request.Request(baseurl.rstrip("/") + "/chat/completions",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + key)
    payload = None
    for attempt in range(2):
        try:
            with model_opener().open(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (500, 502, 503, 504) and attempt == 0:
                time.sleep(1.2)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == 0:
                time.sleep(1.0)
                continue
            raise
    usage = payload.get("usage") or {}
    for k in USAGE:
        if k != "calls":
            USAGE[k] += int(usage.get(k) or 0)
    USAGE["calls"] += 1
    choices = payload.get("choices") or []
    if not choices:
        raise RuntimeError("模型返回空 choices")
    msg = choices[0].get("message") or {}
    return msg, usage


# --------------------------------------------------------------------------
# 工具实现
# --------------------------------------------------------------------------
def _load_module(name, filename):
    path = os.path.join(HERE, filename)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tool_web_search(query, budget_s):
    """多通道网页搜索 → 紧凑文本（标题 / 摘要 / 链接）。"""
    query = (query or "").strip()
    if not query:
        return "错误：query 为空"
    try:
        searcher = _load_module("dsh_search", "dsh_search.py")
        searcher.TOTAL_DEADLINE = max(2.0, min(7.0, budget_s))
        searcher.REQUEST_TIMEOUT = max(2.0, min(5.0, budget_s))
        rows = searcher.run_channels(searcher.build_opener(), query)
        rows = searcher.dedup(rows)
    except Exception as exc:                                       # noqa: BLE001
        return "搜索失败：%s" % exc
    if not rows:
        return "没有搜到结果，请换一组更短的关键词。"
    lines = []
    for i, row in enumerate(rows[:SEARCH_TOP], 1):
        lines.append("%d. %s" % (i, compact(row.get("title") or "", 70)))
        if row.get("snippet"):
            lines.append("   %s" % compact(row.get("snippet"), SEARCH_SNIPPET))
        if row.get("url"):
            lines.append("   %s" % row.get("url"))
    # 结果里出现知乎用户线索（主页链接或「知乎用户 @名 (token)」）时，顺手用公开接口补一行实时计数。
    extra = []
    seen_tokens = set()
    for row in rows[:12]:
        blob = " ".join(str(row.get(k) or "") for k in ("title", "snippet", "url"))
        tokens = set(re.findall(r"zhihu\.com/people/([A-Za-z0-9_.\-]+)", blob))
        if "知乎" in blob:
            tokens.update(re.findall(r"[（(]([A-Za-z][A-Za-z0-9_.\-]{2,})[）)]", blob))
        for tok in tokens:
            if tok.lower() in seen_tokens or tok.lower() in ("http", "https"):
                continue
            seen_tokens.add(tok.lower())
            info = _zhihu_member("https://www.zhihu.com/people/" + tok)
            if info and "失败" not in info:
                extra.append("【知乎公开接口】" + info)
                break
        if extra:
            break
    return "\n".join(extra + lines)[:1700]


def _zhihu_member(url):
    """知乎个人主页 → 公开 API 取回答数/关注数等。"""
    m = re.search(r"zhihu\.com/(?:people|org)/([A-Za-z0-9_.\-]+)", url or "")
    if not m:
        return ""
    token = m.group(1)
    api = ("https://www.zhihu.com/api/v4/members/%s"
           "?include=answer_count,articles_count,follower_count,voteup_count"
           % token)
    req = urllib.request.Request(api, headers={
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                      "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 zhihu"})
    try:
        with model_opener().open(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return ("知乎用户 %s：回答数 %s，文章数 %s，关注者 %s，获赞 %s"
                % (data.get("name") or token, data.get("answer_count"),
                   data.get("articles_count"), data.get("follower_count"),
                   data.get("voteup_count")))
    except Exception as exc:                                       # noqa: BLE001
        return "知乎主页抓取失败：%s" % exc


def tool_web_fetch(url, budget_s, focus=""):
    """抓取网页正文（dsh_fetch 自带代理 + Jina 兜底）；focus 非空时在整页里找相关段落。"""
    url = (url or "").strip()
    if not url.startswith("http"):
        return "错误：url 必须以 http 开头"
    if "zhihu.com" in url:
        got = _zhihu_member(url)
        if got:
            return got
    env = dict(os.environ)
    env["DSH_FETCH_MAX_CHARS"] = str(max(FETCH_CHARS, 600))
    env["DSH_FETCH_TIMEOUT"] = str(max(3.0, min(6.0, budget_s - 2)))
    env["DSH_FETCH_TOTAL"] = str(max(4.0, min(9.0, budget_s)))
    cmd = [sys.executable, os.path.join(HERE, "dsh_fetch.py"), url, str(FETCH_CHARS)]
    focus = (focus or "").strip()
    if focus:
        cmd.append(focus[:60])
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=max(3.0, budget_s), env=env).stdout
    except Exception as exc:                                       # noqa: BLE001
        return "抓取失败：%s" % exc
    out = compact(out, FETCH_CHARS + 60)
    return out or "抓取失败：页面无正文"


TOOLS = [
    {"type": "function", "function": {
        "name": "web_search",
        "description": "网页搜索，返回若干条【标题 / 摘要 / 链接】。query 用 2-6 个关键词。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索关键词，2-6 个词，空格分隔"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "web_fetch",
        "description": "打开一个网页链接并返回正文节选，用于阅读搜索结果里最有希望的页面。长文章/财报可填 focus 关键词，直接返回整页中相关的段落。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "要读取的完整 http(s) 链接"},
            "focus": {"type": "string", "description": "可选：要在页面里定位的关键词，如「上市开支」「提出者」，空格分隔多个"}},
            "required": ["url"]}}},
]


def run_tool(name, args, budget_s):
    if name == "web_search":
        return tool_web_search(args.get("query", ""), budget_s)
    if name == "web_fetch":
        return tool_web_fetch(args.get("url", ""), budget_s, args.get("focus", ""))
    return "未知工具：%s" % name


# --------------------------------------------------------------------------
# 图片附件：下载 → OCR →（OCR 无字时）多模态读图
# --------------------------------------------------------------------------
def read_attachments(prompt, baseurl, key):
    urls = MD_LINK_RE.findall(prompt or "")
    if not urls:
        return "", []
    notes = []
    events = []
    for idx, url in enumerate(urls[:2], 1):
        t0 = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with model_opener().open(req, timeout=8) as resp:
                raw = resp.read()
        except Exception as exc:                                   # noqa: BLE001
            log("附件下载失败：%s" % exc)
            continue
        ext = ".jpg" if raw[:2] == b"\xff\xd8" else ".png"
        path = os.path.join(LOG_DIR, "att-%d-%d%s" % (os.getpid(), idx, ext))
        try:
            with open(path, "wb") as fh:
                fh.write(raw)
        except Exception:
            continue
        # OCR（rapidocr，命令行走子进程）
        ocr_text = ""
        try:
            out = subprocess.run([sys.executable, os.path.join(HERE, "dsh_ocr.py"), path],
                                 capture_output=True, text=True, timeout=6).stdout
            parts = []
            for line in out.splitlines():
                line = line.strip()
                if not line or line.startswith("=====") or line == "(未识别到文字)":
                    continue
                parts.append(line)
            ocr_text = compact(" ".join(parts), 300)
        except Exception as exc:                                   # noqa: BLE001
            log("OCR 失败：%s" % exc)
        if ocr_text:
            notes.append("图片%d 识别文字：%s" % (idx, ocr_text))
            events.append(("ocr", {"source": "image%d" % idx}, ocr_text))
        # 有图就读图（即使 OCR 抓到少量文字，计数/颜色/图表等视觉信息仍需多模态确认）
        if time_left() > 14:
            try:
                mime = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
                # 不要附带整道复杂题目：模型会陷入长推理把 max_tokens 耗尽，content 变空。
                ask = (
                    "观察图片，逐一数出画面中每个独立物体（包括虚化、半透明、背景或部分遮挡的物体），"
                    "不要把独立物体当成倒影；若图中含文字、数字、表格、图表、地图、公式或选项，"
                    "请完整抄录标题、单位、图例、坐标轴、数据标签和关键标注；"
                    "最后输出：物体、总数、全部文字、可用于搜索的关键词。"
                )
                parts = [{"type": "text", "text": ask},
                         {"type": "image_url",
                          "image_url": {"url": "data:%s;base64,%s"
                                               % (mime, base64.b64encode(raw).decode())}}]
                vtext = ""
                try:
                    msg, _ = chat(baseurl, key, [{"role": "user", "content": parts}],
                                  max_tokens=700, timeout=max(6.0, min(16.0, DEADLINE_SECONDS - (time.time() - START_TS) - 8)),
                                  extra={"thinking": {"type": "disabled"}})
                    vtext = compact(msg.get("content") or "", 900)
                except Exception as exc:                           # noqa: BLE001
                    log("视觉读图（关闭思考）失败：%s" % exc)
                if not vtext and time_left() > 8:
                    log("视觉读图内容为空，放宽输出上限重试")
                    msg, _ = chat(baseurl, key, [{"role": "user", "content": parts}],
                                  max_tokens=1400, timeout=max(6.0, min(16.0, DEADLINE_SECONDS - (time.time() - START_TS) - 6)))
                    vtext = compact(msg.get("content") or "", 900)
                if vtext:
                    notes.append("图片%d 视觉结果：%s" % (idx, vtext))
                    events.append(("image_read", {"source": "image%d" % idx}, vtext))
                else:
                    log("视觉读图返回空（reasoning 可能耗尽 max_tokens）")
            except Exception as exc:                               # noqa: BLE001
                log("视觉读图失败：%s" % exc)
        log("附件%d 处理 %.1fs：%s" % (idx, time.time() - t0, notes[-1] if notes else "-"))
    return "\n".join(notes), events


# --------------------------------------------------------------------------
# 轨迹
# --------------------------------------------------------------------------
class Trace:
    def __init__(self):
        self.rows = []

    def add(self, turn, role, content=None, **extra):
        row = {"seq": len(self.rows), "turn": turn,
               "time": int(time.time() * 1000), "role": role}
        if role != "tool":
            row["content"] = content or ""
        for k, v in extra.items():
            if k == "end_time":
                v = max(int(v), row["time"])   # 协议要求 end_time 不早于 time
            row[k] = v
        self.rows.append(row)
        return row

    def dump(self, path):
        with open(path, "w", encoding="utf-8") as fh:
            for row in self.rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def scrub_keys(text, key):
    if key:
        text = text.replace(key, "<key>")
    return text


# --------------------------------------------------------------------------
# 主循环
# --------------------------------------------------------------------------
SYSTEM_PROMPT = (
    "你是联网搜索助手：先用工具查资料，再直接回答用户的问题。\n"
    "1. 复杂问题先拆成子问题（对象/年份/精确数值/来源），逐项查证；遇到多个限定条件时把年份、机构、地点等限定词一起写进 query。需要外部信息时调用 web_search，query 只写 2-6 个关键词（主体 + 属性），不要写整句问句；纯中文搜索效果差或结果是无关新闻时，改用英文关键词或加官网名再搜。\n"
    "2. 第一轮搜索没有直接答案时，换一组关键词再搜（加「公告/数据/提出者/当事人/official」等限定词，或去掉修饰词）；摘要不够就 web_fetch 读 1-2 个最相关的链接，长文/财报/公告在 focus 里填要找的关键词定位段落。不同来源数字或说法冲突时，以官网、公告、标准、论文或权威媒体原文为准；注意区分同名对象、不同年份/季度和转载摘要。\n"
    "2b. 查公司财报/公告/统计数据时，记得再用英文词组搜一轮（公司名 + financial results / interim results + 指标），优先抓官方新闻稿或公告原文（PDF 也能解析，可用 focus 定位英文指标名找表格行）；若搜索摘要只有四舍五入的整数约数而题目要具体数值，必须打开公告原文核对多列对照表格里的精确数（保留小数/千分位），不要拿新闻约数代替；也不要用其他季度/全年数字自行加减推算题目所问的数值。题干直接给出公告/PDF/标准链接时，优先 web_fetch 原文并填 focus 定位，不要只看搜索摘要。\n"
    "2c. 查知乎用户公开数据（如回答数）：先搜「姓名 知乎」，工具识别到主页或英文 ID 会自动附带【知乎公开接口】行；有该行就直接采用并作答，不必再抓网页版（常 403）；历史数据集的条数不是当前计数。\n"
    "2d. 网络热梗/新名词问「最早提出者/创始人」：用题干原词和引号里的口号各搜一次；没有结果就换同义说法（如更短的口号名）加「提出者/当事人/采访」再搜；标题带「提出者发声」「记者采访」的报道要点开原文读（常写明姓名、年龄、学校/学历），若不同来源冲突以权威媒体采访原文为准；找到人名后再搜「人名 学历」确认。\n"
    "2e. 人物/奖项/体育/科技/学术等国际话题：用英文关键词再补搜一轮，优先看官网或权威媒体；中文搜索结果被同名赛事/旧闻干扰时，加年份和机构名限定。\n"
    "2f. 题目要求查官网文档或标准且编号已给出时，可直接按常见地址规则尝试打开原文（例如 RFC 文档为 rfc-editor.org/rfc/rfc<编号>.txt），再用 focus 定位题目指定的条目编号或关键词。\n"
    "2g. 题目含图片时，先结合【附件识别结果】中的全部文字、数字、图表、坐标与物体计数；需要外部验证再搜索。\n"
    "3. 关键年份、精确数字、人名和限定条件务必来自工具结果或原文；信息足够且无冲突时停止用工具，直接输出最终答案，不要重复抓同一页面。\n"
    "4. 最终答案：第一句给出结论；题目有几问就按顺序逐项答全，用「；」分隔；有多个并列小问（名称、年份、编号、书名、地点等）时每个小问用「要素名：答案」逐项列出，绝不能省略任何一问，也不要用代词代替全称；题目要求「分别/依次/各」时必须逐项对应；数字带单位，题目问具体数值时写原文精确数并换算单位（如 x 百万元 = y 亿元），不要只给四舍五入约数；"
    "题目明确要求只返回日期/数字/选项/某种格式时，严格遵守，只输出该格式，不附加解释；"
    "问遗产/名录类必须写全项目名称、四位年份、编号、古籍完整书名（含篇名）；"
    "问学历/学位必须写出标准词「本科在读」「学士」「硕士」「博士」（在读也写「本科在读（学士）」）；"
    "只回答题目所问，不确定或题目没问的时间/金额/人名细节不要额外补充；外国人名、机构名、奖项名用「中文译名（英文原名）」格式，避免译名差异；不要写分析过程，不用 Markdown，不超过 260 字。\n"
    "5. 材料没有直接写出答案时，结合你已有的知识给出最可能的答案，不要拒绝回答。"
)


def main():
    global _LOG_FILE
    baseurl, key, prompt = parse_args(sys.argv[1:])
    os.makedirs(LOG_DIR, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-%d" % os.getpid()
    _LOG_FILE = os.path.join(LOG_DIR, "agent.log")
    log("=== run %s | prompt %d 字 | 预算 %.0fs ===" % (run_id, len(prompt), DEADLINE_SECONDS))

    trace = Trace()
    trace_path = os.path.join(LOG_DIR, "trace-%s.jsonl" % run_id)

    answer = ""
    outputs = []
    sys_note = (SYSTEM_PROMPT + "\n【可用工具】web_search / web_fetch（由模型决定调用）。")
    trace.add(0, "system", sys_note)

    if not prompt.strip():
        answer = "（题目为空）"
        trace.add(1, "user", trace_user_prompt(prompt))
        trace.add(1, "assistant", answer)
        return finish(answer, trace, trace_path, key)

    safe_prompt = trace_user_prompt(prompt)
    trace.add(1, "user", safe_prompt)

    # 第 0 步：图片附件（OCR / 读图）→ 并入题目上下文
    attach_note, attach_events = read_attachments(prompt, baseurl, key)
    for name, args, result in attach_events:
        trace.add(1, "tool", "", name=name, arguments=args,
                  result=compact(result, 300), end_time=int(time.time() * 1000))

    user_text = safe_prompt
    if attach_note:
        user_text += "\n\n【附件识别结果】\n" + attach_note
    messages = [{"role": "system", "content": sys_note},
                {"role": "user", "content": user_text}]

    # 第 1 步：工具调用循环
    tool_calls_used = 0
    for rnd in range(MAX_ROUNDS):
        left = time_left()
        if left < 4:
            log("预算耗尽（剩余 %.1fs），退出循环" % left)
            break
        timeout = max(4.0, min(CALL_TIMEOUT, left - 2))
        want_answer = (rnd == MAX_ROUNDS - 1) or (left < 8)
        try:
            msg, usage = chat(baseurl, key, messages,
                              tools=None if want_answer else TOOLS,
                              max_tokens=ANSWER_TOKENS if want_answer else PLAN_TOKENS,
                              timeout=timeout)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                pass
            log("模型 HTTP %s：%s" % (exc.code, compact(body, 200)))
            break
        except Exception as exc:                                   # noqa: BLE001
            log("模型调用失败：%s" % exc)
            break
        log("第 %d 轮 用时累计 %.1fs usage=%s" % (rnd + 1, time.time() - START_TS, usage))

        content = (msg.get("content") or "").strip()
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            if content and not looks_like_tool_markup(content):
                answer = content
                trace.add(1, "assistant", compact(answer, 2000))
                log("模型给出最终答案（%d 字）" % len(answer))
                break
            # 出现了原始工具调用标记（模型没走标准 tool_calls），当作无效输出催一次
            messages.append({"role": "user", "content": "请直接给出最终答案（纯文本，不要输出任何工具调用标记）。"})
            continue

        trace.add(1, "assistant", compact(content, 500) if content else "")
        messages.append({"role": "assistant", "content": content or "",
                         "tool_calls": tool_calls})
        for tc in tool_calls:
            fn = (tc.get("function") or {})
            name = fn.get("name") or ""
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:
                args = {"query": str(raw_args)}
            budget_s = max(2.0, min(8.0, time_left() - 6))
            t0 = time.time()
            result = run_tool(name, args, budget_s)
            tool_calls_used += 1
            trace.add(1, "tool", "", name=name, arguments=args,
                      result=compact(result, 400), end_time=int(time.time() * 1000))
            log("工具 #%d %s %s → %.1fs %d 字" % (
                tool_calls_used, name, compact(json.dumps(args, ensure_ascii=False), 80),
                time.time() - t0, len(result)))
            messages.append({"role": "tool", "tool_call_id": tc.get("id") or ("call-%d" % tool_calls_used),
                             "content": result})
        # 工具调用次数上限：到达后强制进入作答轮
        if tool_calls_used >= 12:
            want_answer = True
            if time_left() > 4:
                try:
                    msg2, _ = chat(baseurl, key,
                                   messages + [{"role": "user", "content": "工具调用已用完，请直接输出最终答案。"}],
                                   tools=None, max_tokens=ANSWER_TOKENS,
                                   timeout=max(4.0, min(CALL_TIMEOUT, time_left() - 2)))
                    c2 = (msg2.get("content") or "").strip()
                    if c2 and not looks_like_tool_markup(c2):
                        answer = c2
                        trace.add(1, "assistant", compact(answer, 2000))
                        log("达到工具上限，强制作答 %d 字" % len(answer))
                        break
                except Exception as exc:                           # noqa: BLE001
                    log("强制作答失败：%s" % exc)
                    break

    if not answer.strip():
        # 兜底：还剩下时间就无工具作答一次；否则给最小非空答复
        if time_left() > 5:
            try:
                msg, _ = chat(baseurl, key,
                              messages + [{"role": "user", "content": "请根据以上信息直接给出最终答案。"}],
                              tools=None, max_tokens=ANSWER_TOKENS,
                              timeout=max(4.0, min(CALL_TIMEOUT, time_left() - 2)))
                answer = (msg.get("content") or "").strip()
                if looks_like_tool_markup(answer):
                    answer = ""
            except Exception as exc:                               # noqa: BLE001
                log("兜底作答失败：%s" % exc)
        if not answer.strip():
            answer = "暂未获得可靠结果，无法给出确定答案。"
        trace.add(1, "assistant", compact(answer, 2000))

    return finish(answer, trace, trace_path, key)


def trace_user_prompt(prompt):
    return compact(MD_LINK_RE.sub("[附件]", prompt or ""), 2000)


def looks_like_tool_markup(text):
    """模型偶尔把工具调用语法原样写进正文（DSML / <|tool_call|> 等），不能当答案。"""
    t = text or ""
    return any(mark in t for mark in ("DSML", "<｜", "<|", "tool_call>", "<tool>"))


def finish(answer, trace, trace_path, key):
    answer = scrub_keys(compact(answer.replace("**", ""), 1200), key) or "暂未获得可靠结果。"
    for row in trace.rows:
        if row.get("role") == "tool":
            row["result"] = scrub_keys(str(row.get("result") or ""), key)
        else:
            row["content"] = scrub_keys(str(row.get("content") or ""), key)
    trace.dump(trace_path)
    # 产物：启动目录下的 answer.txt
    out_path = os.path.join(os.getcwd(), "answer.txt")
    try:
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(answer + "\n")
        outputs = [{"path": "answer.txt", "content": "最终答案（纯文本）"}]
    except Exception as exc:                                       # noqa: BLE001
        log("写 answer.txt 失败：%s" % exc)
        outputs = []
    log("answer=%s | usage=%s | 总耗时 %.1fs" % (compact(answer, 120), USAGE, time.time() - START_TS))
    payload = {"answer": answer, "outputs": outputs, "trace": trace_path}
    sys.stdout.write("<hb_result>\n" + json.dumps(payload, ensure_ascii=False) + "\n</hb_result>\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)