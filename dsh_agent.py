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
MAX_ROUNDS = int(os.environ.get("AGENT_MAX_ROUNDS", "16"))         # 最多几轮模型决策
DEADLINE_SECONDS = float(os.environ.get("AGENT_DEADLINE", "168"))  # 单题时间预算；正式题限时 180s，图片预检在 main 里自动降到 52s
CALL_TIMEOUT = float(os.environ.get("AGENT_CALL_TIMEOUT", "22"))  # 单次模型调用超时
PLAN_TOKENS = int(os.environ.get("AGENT_PLAN_TOKENS", "640"))     # 决策轮输出上限
ANSWER_TOKENS = int(os.environ.get("AGENT_ANSWER_TOKENS", "1100")) # 作答轮输出上限（推理模型会先耗 reasoning tokens）
SEARCH_TOP = int(os.environ.get("AGENT_SEARCH_TOP", "5"))         # 每次搜索保留条数
SEARCH_SNIPPET = int(os.environ.get("AGENT_SNIPPET", "150"))      # 摘要截断
FETCH_CHARS = int(os.environ.get("AGENT_FETCH_CHARS", "2000"))     # 抓取正文截断（原文核对）
MAX_TOOL_CALLS = int(os.environ.get("AGENT_MAX_TOOL_CALLS", "18")) # 全程工具调用次数上限
MAX_PAGE_IMAGES = int(os.environ.get("AGENT_MAX_IMAGES", "3"))     # 每次抓取自动识别的配图数
MODEL = os.environ.get("AGENT_MODEL", "deepseek-flash")
VISION_MODEL = os.environ.get("AGENT_VISION_MODEL", MODEL)
LOG_DIR = os.environ.get("AGENT_LOG_DIR", "/tmp/dsh_agent_logs")
CURRENT_PROMPT = ""
RUN_BASEURL = ""
RUN_KEY = ""
EVIDENCE_NOTES = []
PLAN_STATE = {}
PROGRESS_STATE = {}
IMAGE_CACHE = {}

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
    finish_reason = choices[0].get("finish_reason") or ""
    if isinstance(usage, dict):
        usage = dict(usage)
        usage["_finish_reason"] = finish_reason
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
    t0 = time.time()
    try:
        searcher = _load_module("dsh_search", "dsh_search.py")
        searcher.TOTAL_DEADLINE = max(2.0, min(7.0, budget_s))
        searcher.REQUEST_TIMEOUT = max(2.0, min(5.0, budget_s))
        opener = searcher.build_opener()
        rows = searcher.run_channels(opener, query)
        rows = searcher.dedup(rows)
        if not rows:
            # 搜索无结果时用更短、更少限定的关键词重试一次（常见于引号、长限定词）。
            simple = " ".join(re.sub(r"[\"'“”‘’()（）]+", " ", query).split()[:4])
            if simple and simple != query:
                rows = searcher.dedup(searcher.run_channels(opener, simple))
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
    return "\n".join(lines)[:1900]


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


IMG_JUNK = ("face.t.sinajs.cn", "smiley", "emoji", "emoticon", "favicon",
            "qrcode", "qr-code", "avatar", "logo.", "/logo", "icon_", "/icon",
            "static/media", "get_app", "loading", "spacer", "blank.gif",
            "tvax1.sinaimg", "tvax2.sinaimg", "tvax3.sinaimg", "tvax4.sinaimg")
IMG_URL_RE = re.compile(r"https?://[^\s\)\]>\"'，。；]+", re.I)


def _looks_like_image(url):
    low = url.lower()
    path = low.split("?", 1)[0]
    if any(bad in low for bad in IMG_JUNK):
        return False
    return (path.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"))
            or any(h in low for h in ("sinaimg.cn", "douyinpic.com", "xhscdn.com", "byteimg.com",
                                      "hdslb.com", "360buyimg.com")))


def extract_image_urls(text):
    """从抓取结果中按出现顺序提取正文配图 URL（focus 段落里的图会排在最前）。"""
    urls, seen = [], set()

    def add(url):
        url = url.strip().rstrip(".,;、）)")
        if url.startswith("http") and _looks_like_image(url) and url not in seen:
            seen.add(url)
            urls.append(url)

    for line in (text or "").splitlines():
        if "【页面链接】" in line:
            break
        for m in re.finditer(r"\[图片[^\]]*\]\s*(https?://\S+)", line):
            add(m.group(1))
        for m in re.finditer(r"!\[[^\]]*\]\((https?://[^)\s]+)\)", line):
            add(m.group(1))
        if re.match(r"^\s*\d+\.\s", line):
            for m in IMG_URL_RE.finditer(line):
                add(m.group(0))
    # 兜底：结果里任何显式图片文件/图片 CDN 链接
    if len(urls) < 2:
        for m in IMG_URL_RE.finditer(text or ""):
            add(m.group(0))
    return urls


def _download_image(url, referer="", timeout=5.0):
    """下载页面配图：按原 URL 直连，失败时尝试常见尺寸与 Referer 变体。"""
    if not url or time_left() < 12:
        return ""
    import socket
    candidates = [url]
    # 某些 CDN 的缩略图/不同尺寸路径可用性不同：原图失败时再试常见变体。
    if "sinaimg.cn/" in url:
        for pat, rep in ((r"(sinaimg\.cn/)(?:cmw\d+|mw\d+|orj\d+|wap\d+)/", r"\1large/"),
                         (r"(sinaimg\.cn/)(?:large|original|bmiddle)/", r"\1cmw960/")):
            alt = re.sub(pat, rep, url)
            if alt != url and alt not in candidates:
                candidates.append(alt)
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
    referers = [referer] if referer else []
    try:
        host = urllib.parse.urlparse(url).netloc
        referers.append("https://%s/" % host)
        if "sinaimg.cn" in host:
            referers.append("https://weibo.com/")
    except Exception:                                              # noqa: BLE001
        pass
    referers.append("")
    seen_ref = set()
    referers = [r for r in referers if not (r in seen_ref or seen_ref.add(r))]
    routes = [None]
    try:
        s = socket.create_connection(("127.0.0.1", 7897), timeout=0.4)
        s.close()
        routes.append("http://127.0.0.1:7897")
    except Exception:                                              # noqa: BLE001
        pass
    raw = b""
    last_err = ""
    for try_url in candidates:
        if time_left() < 13:
            break
        for ref in referers:
            headers = {"User-Agent": ua, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
                       "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
            if ref:
                headers["Referer"] = ref
            for proxy in routes:
                handlers = ([urllib.request.ProxyHandler({"http": proxy, "https": proxy})]
                            if proxy else [urllib.request.ProxyHandler({})])
                opener = urllib.request.build_opener(*handlers)
                try:
                    req = urllib.request.Request(try_url, headers=headers)
                    with opener.open(req, timeout=min(timeout, max(1.5, time_left() - 8))) as resp:
                        raw = resp.read(8 * 1024 * 1024)
                    if len(raw) >= 1500:
                        break
                except Exception as exc:                           # noqa: BLE001
                    last_err = str(exc)
                    raw = b""
            if len(raw) >= 1500:
                break
        if len(raw) >= 1500:
            break
    if len(raw) < 1500:
        log("配图下载失败（%s）：%s" % (compact(last_err, 80), compact(url, 100)))
        return ""
    ext = ".png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else ".webp" if raw[:4] == b"RIFF" else ".jpg"
    path = os.path.join(LOG_DIR, "page-%d-%d%s" % (os.getpid(), int(time.time() * 1000) % 1000000, ext))
    try:
        with open(path, "wb") as fh:
            fh.write(raw)
    except Exception:                                              # noqa: BLE001
        return ""
    return path


def _ocr_image_paths(paths, timeout=10):
    """一次进程批量 OCR 多张配图（RapidOCR 只加载一次，省时）。返回与 paths 对齐的文本。"""
    if not paths:
        return []
    try:
        out = subprocess.run([sys.executable, os.path.join(HERE, "dsh_ocr.py")] + list(paths),
                             capture_output=True, text=True, timeout=max(1.0, min(10.0, float(timeout)))).stdout
    except Exception:                                              # noqa: BLE001
        return ["" for _ in paths]
    chunks = re.split(r"(?m)^===== .*? =====\s*$", out)
    # dsh_ocr 输出以标题行开头，split 后第 1 段属于第一张图
    chunks = [c.strip() for c in chunks if c is not None]
    if chunks and chunks[0] == "" and len(chunks) > 1:
        chunks = chunks[1:]
    result = []
    for i in range(len(paths)):
        part = chunks[i] if i < len(chunks) else ""
        lines = [ln.strip() for ln in part.splitlines()
                 if ln.strip() and ln.strip() != "(未识别到文字)" and not ln.startswith("OCR 失败")]
        result.append(compact(" ".join(lines), 420))
    return result


def _ocr_image_path(path):
    got = _ocr_image_paths([path])
    return got[0] if got else ""


def _vision_score(url, ocr_text, focus=""):
    blob = ((url or "") + " " + (ocr_text or "")).lower()
    ctx = (CURRENT_PROMPT + " " + focus).lower()
    score = 0
    for tok in re.findall(r"[a-z][a-z0-9_.-]{1,}|[a-z]{1,2}\d+", ctx):
        if len(tok) >= 2 and tok in blob:
            score += 2
        elif len(tok) >= 4 and tok[:3] in blob:
            score += 1
    return score


def _vision_prepare(path):
    """小图放大后再送视觉模型，提升折线图/小字识别稳定性；Pillow 不可用时原图返回。"""
    try:
        if not path or os.path.exists(path + ".up.png"):
            return path + ".up.png" if path and os.path.exists(path + ".up.png") else path
        from PIL import Image, ImageEnhance
        img = Image.open(path).convert("RGB")
        w, h = img.size
        if max(w, h) < 1000:
            scale = min(3.0, 1800.0 / max(w, h))
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
            img = ImageEnhance.Contrast(img).enhance(1.08)
            out = path + ".up.png"
            img.save(out)
            return out
    except Exception:                                              # noqa: BLE001
        pass
    return path


def _vision_call(path, question, timeout_limit=None, max_tokens=1000):
    if not path or not RUN_BASEURL or not RUN_KEY or time_left() < 12:
        return ""
    try:
        vpath = _vision_prepare(path)
        with open(vpath, "rb") as fh:
            raw = fh.read()
        mime = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/webp" if raw[:4] == b"RIFF" else "image/jpeg"
        content = [{"type": "text", "text": question},
                   {"type": "image_url", "image_url": {"url": "data:%s;base64,%s"
                                                         % (mime, base64.b64encode(raw).decode())}}]
        v_timeout = max(6.0, min(18.0, time_left() - 8))
        if timeout_limit is not None:
            v_timeout = min(v_timeout, max(4.0, float(timeout_limit)))
        msg, _ = chat(RUN_BASEURL, RUN_KEY, [{"role": "user", "content": content}],
                      max_tokens=max_tokens,
                      timeout=v_timeout,
                      extra={"model": VISION_MODEL, "thinking": {"type": "disabled"}})
        return compact(msg.get("content") or "", 1000)
    except Exception as exc:                                       # noqa: BLE001
        log("配图视觉识别失败：%s" % exc)
        return ""


def _vision_read_image(path, focus="", timeout_limit=None):
    """让多模态模型直接读图：先抄录图中证据，再回答问题。"""
    question = (
        "请阅读这张网页配图并回答问题。只依据图片中真实可见的信息。\n"
        "输出格式：\n"
        "结论：<直接给出题目答案；若题目要求只输出特定格式，这里也严格遵守>\n"
        "依据：<先说明图片类型并抄录标题、图例、坐标轴、单位、关键文字和表格；"
        "如果是折线图或柱状图，先确认每条曲线/柱子的颜色与图例、横纵轴刻度，"
        "再逐个核对横轴整数刻度上的数值或高低关系；看不清或图中没有的信息写“无法辨认”，不要猜>\n"
        "问题：" + compact(CURRENT_PROMPT, 520)
    )
    if focus:
        question += "\n页面相关关键词：" + compact(focus, 80)
    return _vision_call(path, question, timeout_limit=timeout_limit, max_tokens=1000)


def _vision_read_image_checked(path, focus="", timeout_limit=None):
    """图表类图片用两次独立读图 + 模型核对减少视觉模型偶发误读；仍全部由大模型完成。"""
    first = _vision_read_image(path, focus=focus, timeout_limit=timeout_limit)
    if not first:
        return ""
    low = first.lower()
    if not any(word in low for word in ("折线图", "柱状图", "散点图", "曲线", "line chart", "bar chart", "scatter")):
        return first
    if time_left() < 22:
        return first
    question = (
        "请独立逐点复核这张图表，不要参考任何先前结论，只依据图中可见信息。\n"
        "输出格式：\n"
        "结论：<直接回答题目；若题目要求只输出特定格式，这里也严格遵守>\n"
        "依据：<抄录图例、每条曲线的颜色、横纵轴名称与刻度；对前 12 个横轴整数刻度，"
        "逐个写出各曲线的估计数值或明确的高低关系；某刻度两条线接近到无法区分时写“不确定”，不要强行选>\n"
        "问题：" + compact(CURRENT_PROMPT, 520)
    )
    if focus:
        question += "\n页面相关关键词：" + compact(focus, 80)
    second = _vision_call(path, question, timeout_limit=timeout_limit, max_tokens=1000)
    if not second:
        return first
    try:
        reconcile = (
            "你是事实核验器。下面是对同一张图表和同一问题的两次独立读图结果，请核对冲突并给出更可靠的答案。\n"
            "问题：" + compact(CURRENT_PROMPT, 520) + "\n\n结果 A：\n" + first + "\n\n结果 B：\n" + second +
            "\n\n要求：只依据图中可见证据；若两份依据对某刻度的高低冲突，比较各自记录的数值/位置，"
            "无法确认的点不要列入答案；若两者结论一致则保留。\n"
            "输出格式：\n结论：<最终答案>\n依据：<一句话说明关键逐点比较结果>"
        )
        msg, _ = chat(RUN_BASEURL, RUN_KEY, [{"role": "user", "content": reconcile}],
                      max_tokens=420, timeout=max(5.0, min(12.0, time_left() - 8)),
                      extra={"thinking": {"type": "disabled"}})
        final = compact(msg.get("content") or "", 700)
        if final:
            return final
    except Exception as exc:                                       # noqa: BLE001
        log("视觉结果核对失败：%s" % exc)
    return first


def analyze_page_images(text, referer, focus="", max_seconds=None):
    """自动 OCR（必要时多模态读图）页面配图中的前几张；返回追加给模型的文字。"""
    t_start = time.time()
    img_deadline = t_start + max_seconds if max_seconds is not None else None

    def _img_left():
        if img_deadline is None:
            return 999.0
        return img_deadline - time.time()

    urls = extract_image_urls(text)
    if not urls or _img_left() < 2.0:
        return ""
    notes, items = [], []
    for idx, url in enumerate(urls[:MAX_PAGE_IMAGES], 1):
        if time_left() < 12 or _img_left() < 2.0:
            break
        path = _download_image(url, referer=referer, timeout=max(1.5, min(5.0, _img_left() - 0.5)))
        if path:
            items.append((idx, url, path))
    if not items:
        return ""
    ocr_list = _ocr_image_paths([p for _i, _u, p in items], timeout=max(1.0, min(10.0, _img_left() - 0.5)))
    raw_items = items
    items = []
    for (idx, url, path), ocr_text in zip(raw_items, ocr_list):
        if ocr_text:
            notes.append("【配图OCR %d】%s" % (idx, ocr_text))
        items.append((idx, url, path, ocr_text))
    # 选与问题最相关的图，交给多模态模型读图；文字识别与语义判断都由模型完成。
    candidates = sorted(items, key=lambda it: (-_vision_score(it[1], it[3], focus), it[0]))
    best = candidates[0] if candidates else None
    if best and time_left() > 12 and _img_left() > 3.0:
        t0 = time.time()
        vtext = _vision_read_image_checked(best[2], focus=focus, timeout_limit=_img_left() - 1.0)
        if vtext:
            notes.append("【配图视觉 %d】%s" % (best[0], vtext))
            log("配图%d 视觉 %.1fs：%s" % (best[0], time.time() - t0, compact(vtext, 80)))
    for _idx, _url, path, _ocr in items:
        try:
            os.remove(path)
        except Exception:                                          # noqa: BLE001
            pass
    return "\n".join(notes)


def tool_web_fetch(url, budget_s, focus=""):
    """抓取网页正文（dsh_fetch：Firecrawl 优先 + 本地抓取 + Jina 兜底）；focus 非空时找相关段落。"""
    url = (url or "").strip()
    if not url.startswith("http"):
        return "错误：url 必须以 http 开头"
    if _looks_like_image(url):
        if url in IMAGE_CACHE:
            return IMAGE_CACHE[url] + "\n（该图片已分析过，请直接使用以上结果，不要重复抓取。）"
        img_budget = max(4.0, min(15.0, budget_s))
        path = _download_image(url, referer="", timeout=img_budget)
        if not path:
            return "图片抓取失败：下载被拒绝或超时。可以换搜索结果中的网页链接，由网页配图分析流程读取。"
        notes = []
        try:
            ocr = _ocr_image_path(path)
            if ocr:
                notes.append("【图片文字】" + ocr)
            vis = _vision_read_image_checked(path, focus=focus, timeout_limit=max(4.0, img_budget - 1.0))
            if vis:
                notes.append("【图片视觉】" + vis)
        finally:
            try:
                os.remove(path)
            except Exception:                                      # noqa: BLE001
                pass
        result = "\n".join(notes)[:1800] if notes else "图片已下载，但未识别出文字或视觉内容。"
        IMAGE_CACHE[url] = result
        return result
    if "zhihu.com" in url:
        got = _zhihu_member(url)
        if got:
            return got
    if re.search(r"douyin\.com/user/|iesdouyin\.com/(?:share/)?user/", url):
        dy_budget = max(4.0, min(14.0, time_left() - 16.0))
        try:
            dy_out = subprocess.run(
                [sys.executable, os.path.join(HERE, "dsh_douyin.py"), url, str(int(dy_budget))],
                capture_output=True, text=True, timeout=dy_budget + 2).stdout
            if dy_out and dy_out.strip() and "抖音主页抓取失败" not in dy_out:
                return compact(dy_out.strip(), 1800)
            if dy_out and "抓取失败" in dy_out:
                log("抖音主页接口失败，改普通抓取：%s" % compact(dy_out.strip(), 80))
        except Exception as exc:                                  # noqa: BLE001
            log("抖音主页抓取失败：%s" % exc)
    if re.search(r"(?:youtube\.com/(?:@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+))", url) and \
            not re.search(r"/(?:watch|shorts|playlist|results|search)(?:[/?#]|$)", url):
        yt_budget = max(10.0, min(48.0, time_left() - 20.0))
        try:
            yt_out = subprocess.run(
                [sys.executable, os.path.join(HERE, "dsh_youtube.py"), url, "90", str(int(yt_budget - 4))],
                capture_output=True, text=True, timeout=yt_budget + 2).stdout
            if yt_out and yt_out.strip():
                return compact(yt_out, 3200)
        except Exception as exc:                                  # noqa: BLE001
            log("YouTube 频道排行抓取失败：%s" % exc)
    t0 = time.time()
    budget_s = max(4.0, min(18.0, float(budget_s)))
    env = dict(os.environ)
    env["DSH_FETCH_MAX_CHARS"] = str(max(FETCH_CHARS, 600))
    env["DSH_FETCH_TIMEOUT"] = str(max(3.0, min(6.0, budget_s - 4)))
    env["DSH_FETCH_TOTAL"] = str(max(4.0, min(12.0, budget_s - 4.0)))
    env["DSH_FIRECRAWL_TIMEOUT"] = str(max(3.0, min(7.0, budget_s - 5.0)))
    cmd = [sys.executable, os.path.join(HERE, "dsh_fetch.py"), url, str(FETCH_CHARS)]
    focus = (focus or "").strip()
    if focus:
        cmd.append(focus[:60])
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=max(4.0, min(13.0, budget_s - 3.0)), env=env).stdout
    except Exception as exc:                                       # noqa: BLE001
        return "抓取失败：%s" % exc
    out = compact(out, FETCH_CHARS + 900)
    if not out:
        return "抓取失败：页面无正文"
    img_budget = max(0.0, budget_s - (time.time() - t0))
    img_note = analyze_page_images(out, url, focus, max_seconds=img_budget) if img_budget > 2.0 else ""
    if img_note:
        out = out + "\n" + img_note
    return out[:FETCH_CHARS + 1500]


def tool_web_paginate(url, budget_s, pages=9, focus=""):
    """批量抓取分页列表，抽取日期条目用于区间计数。"""
    url = (url or "").strip()
    if not url.startswith("http"):
        return "错误：url 必须以 http 开头"
    try:
        pages = int(pages)
    except Exception:
        pages = 9
    pages = max(2, min(pages, 12))
    env = dict(os.environ)
    env["DSH_FETCH_TIMEOUT"] = str(max(3.0, min(6.0, budget_s - 2)))
    cmd = [sys.executable, os.path.join(HERE, "dsh_paginate.py"), url, str(pages), (focus or "").strip()[:60]]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=max(5.0, budget_s + 1), env=env).stdout
    except Exception as exc:                                       # noqa: BLE001
        return "分页抓取失败：%s" % exc
    out = (out or "").strip()
    return compact(out, 3000) if out else "分页抓取失败：无内容"


def tool_web_weibo_search(query, budget_s, uid="", focus=""):
    """微博站内搜索：找博主帖子详情页。"""
    query = (query or "").strip()
    if not query:
        return "错误：query 不能为空"
    cmd = [sys.executable, os.path.join(HERE, "dsh_weibo.py"), query[:80],
           str(uid or "")[:30], (focus or "").strip()[:40], "6"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=max(5.0, budget_s + 1)).stdout or ""
    except Exception as exc:                                       # noqa: BLE001
        out = "微博搜索失败：%s" % exc
    out = out.strip()
    return compact(out, 2400) if out and "失败" not in out else (out or "微博搜索无结果")


def tool_browser_open(url, budget_s, scroll=2, wait_ms=1500):
    """无头浏览器渲染动态网页（滚动加载、JS 渲染、普通 web_fetch 打不开时使用）。"""
    url = (url or "").strip()
    if not url.startswith("http"):
        return "错误：url 必须以 http 开头"
    cmd = [sys.executable, os.path.join(HERE, "dsh_browser.py"), url[:1000],
           str(int(scroll or 2))[:2], str(int(wait_ms or 1500))[:5]]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=max(6.0, min(28.0, float(budget_s) + 1)))
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if not out and err:
            return "浏览器打开失败：" + compact(err, 300)
        return compact(out, 3600) if out else "浏览器未返回内容。"
    except subprocess.TimeoutExpired:
        return "浏览器打开超时，请换一个来源或稍后再试。"
    except Exception as exc:                                       # noqa: BLE001
        return "浏览器打开失败：%s" % exc


def tool_plan_next_searches(gaps, queries):
    """结构化规划工具：模型把信息缺口和下一轮候选查询显式写下来。"""
    if isinstance(gaps, str):
        gaps = [gaps]
    if isinstance(queries, str):
        queries = [queries]
    gaps = [compact(str(g), 160) for g in (gaps or []) if str(g).strip()][:8]
    queries = [compact(str(q), 120) for q in (queries or []) if str(q).strip()][:8]
    PLAN_STATE["gaps"] = gaps
    PLAN_STATE["queries"] = queries
    lines = ["已记录检索计划。"]
    if gaps:
        lines.append("信息缺口：\n" + "\n".join("- " + g for g in gaps))
    if queries:
        lines.append("候选查询（按优先级）：\n" + "\n".join("%d. %s" % (i, q) for i, q in enumerate(queries, 1)))
    lines.append("现在用 web_search / web_fetch / web_weibo_search 等工具执行最关键的下一项；已有证据足够时直接给出答案。")
    return "\n".join(lines)


def tool_evidence_note(fact, source="", confidence=""):
    """记录一条经过原文核实的事实和来源，方便后续综合与复查。"""
    fact = compact(str(fact or ""), 500)
    if not fact:
        return "证据内容为空，请填写从原文核实的事实。"
    source = compact(str(source or ""), 300)
    EVIDENCE_NOTES.append({"fact": fact, "source": source, "confidence": compact(str(confidence or ""), 30)})
    return "已记录证据 #%d：%s%s" % (
        len(EVIDENCE_NOTES), fact, ("（来源：%s）" % source) if source else "")


def tool_analyze_progress(status="", missing="", next_step=""):
    """让模型显式判断当前证据是否足以作答，并输出缺失项。"""
    status = (status or "").strip().lower()
    if status not in ("sufficient", "insufficient", "mismatched"):
        status = "insufficient"
    PROGRESS_STATE.update({"status": status, "missing": compact(str(missing or ""), 300),
                           "next_step": compact(str(next_step or ""), 300)})
    label = {"sufficient": "证据已足够", "insufficient": "证据不足",
             "mismatched": "当前检索方向不匹配"}[status]
    lines = ["进度评估：" + label]
    if missing:
        lines.append("仍缺：" + PROGRESS_STATE["missing"])
    if next_step:
        lines.append("下一步：" + PROGRESS_STATE["next_step"])
    if status == "mismatched":
        lines.append("请换个角度重写查询：换关键词/语言、换信息来源，或打开搜索结果中更相关的原文，不要重复刚才的查询。")
    elif status == "insufficient":
        lines.append("请优先补齐缺失信息；如果连续两轮仍找不到，改用不同来源或关键词。")
    else:
        lines.append("请逐项确认题目所有小问都有原文证据，然后直接输出最终答案。")
    if EVIDENCE_NOTES:
        lines.append("当前证据表：")
        for i, item in enumerate(EVIDENCE_NOTES[-8:], max(1, len(EVIDENCE_NOTES) - 7)):
            lines.append("%d. %s%s" % (i, item["fact"], ("（来源：%s）" % item["source"]) if item["source"] else ""))
    return "\n".join(lines)


TOOLS = [
    {"type": "function", "function": {
        "name": "plan_next_searches",
        "description": "复杂问题或多跳问题的检索规划：把当前信息缺口和下一轮候选搜索词写出来。只做规划，不返回网页内容；简单问题可直接搜索。",
        "parameters": {"type": "object", "properties": {
            "gaps": {"type": "array", "items": {"type": "string"}, "description": "当前尚未确认的信息缺口"},
            "queries": {"type": "array", "items": {"type": "string"}, "description": "下一轮候选搜索词，按优先级排序"}},
            "required": ["gaps", "queries"]}}},
    {"type": "function", "function": {
        "name": "web_search",
        "description": "网页搜索，仅返回线索（标题、短摘要、链接）。下一步用 web_fetch 打开相关原文核对。query 用简洁关键词。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索关键词，空格分隔"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "web_fetch",
        "description": "打开网页、PDF 或图片并返回正文节选、页面配图和相关链接；会自动 OCR 配图并调用视觉模型理解图片。可用 focus 关键词定位长文中的相关段落。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "要读取的完整 http(s) 链接"},
            "focus": {"type": "string", "description": "可选：用于定位段落的关键词，空格分隔多个"}},
            "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "web_paginate",
        "description": "批量抓取相邻分页列表，返回各页条目及日期信息，用于需要连续翻页或按时间范围筛选列表的场景。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "列表第一页或任意一页的 URL"},
            "pages": {"type": "integer", "description": "要抓取的页数，最多12"},
            "focus": {"type": "string", "description": "可选：过滤关键词或年月范围"}},
            "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "web_weibo_search",
        "description": "微博站内搜索：返回帖子日期、博主、正文摘要、详情页链接和配图数量；详情页可用 web_fetch 继续读取。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索关键词"},
            "uid": {"type": "string", "description": "可选：博主数字 UID"},
            "focus": {"type": "string", "description": "可选：时间或关键词"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "browser_open",
        "description": "通用无头浏览器：渲染动态网页并可向下滚动加载，返回可见文本与页面链接。普通 web_fetch 打不开、返回 403、内容为空或页面需要滚动/点击加载时使用。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "要打开的完整 http(s) 链接"},
            "scroll": {"type": "integer", "description": "向下滚动次数，0-5，默认2"},
            "wait_ms": {"type": "integer", "description": "页面加载后等待毫秒数，默认1500"}},
            "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "evidence_note",
        "description": "记录一条已从原文核实的事实及其来源 URL/页面标题；最终作答前用它整理证据，避免把搜索摘要当成事实。",
        "parameters": {"type": "object", "properties": {
            "fact": {"type": "string", "description": "从页面核实到的具体事实或数值"},
            "source": {"type": "string", "description": "来源 URL 或页面标题"},
            "confidence": {"type": "string", "description": "可选：high/medium/low"}},
            "required": ["fact"]}}},
    {"type": "function", "function": {
        "name": "analyze_progress",
        "description": "判断当前检索进度：证据是 sufficient（足够）/ insufficient（不足）/ mismatched（方向不匹配），并列出缺失信息与下一步。准备作答前或连续搜不到时调用。",
        "parameters": {"type": "object", "properties": {
            "status": {"type": "string", "enum": ["sufficient", "insufficient", "mismatched"]},
            "missing": {"type": "string", "description": "尚未确认的信息；没有可留空"},
            "next_step": {"type": "string", "description": "下一步检索或作答建议"}},
            "required": ["status"]}}},
]


THINK_TOOLS = ("plan_next_searches", "evidence_note", "analyze_progress")


def fetch_succeeded(result):
    """web_fetch 是否真的拿到了正文（排除报错/拦截提示）。"""
    text = (result or "").strip()
    if len(text) < 60:
        return False
    bad = ("抓取失败", "错误：", "知乎主页抓取失败", "没有返回正文", "返回内容过短")
    return not text.startswith(bad)


def run_tool(name, args, budget_s):
    if name == "plan_next_searches":
        return tool_plan_next_searches(args.get("gaps", []), args.get("queries", []))
    if name == "evidence_note":
        return tool_evidence_note(args.get("fact", ""), args.get("source", ""), args.get("confidence", ""))
    if name == "analyze_progress":
        return tool_analyze_progress(args.get("status", ""), args.get("missing", ""), args.get("next_step", ""))
    if name == "web_search":
        return tool_web_search(args.get("query", ""), budget_s)
    if name == "web_fetch":
        return tool_web_fetch(args.get("url", ""), budget_s, args.get("focus", ""))
    if name == "web_paginate":
        return tool_web_paginate(args.get("url", ""), budget_s,
                                 args.get("pages", 6), args.get("focus", ""))
    if name == "web_weibo_search":
        return tool_web_weibo_search(args.get("query", ""), budget_s,
                                     args.get("uid", ""), args.get("focus", ""))
    if name == "browser_open":
        return tool_browser_open(args.get("url", ""), budget_s,
                                 args.get("scroll", 2), args.get("wait_ms", 1500))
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
                    "观察图片并输出可见信息：若是照片/场景，逐一数出每个独立物体（包括虚化、半透明、背景或部分遮挡的物体），"
                    "不要把独立物体当倒影；若图中含文字、数字、表格、图表、地图、公式或选项，"
                    "完整抄录标题、单位、图例、坐标轴、数据标签和关键标注；若是折线图/柱状图，"
                    "先确认每条曲线的颜色和图例，再逐个列出横轴刻度上各曲线的数值或高低关系。"
                    "看不清的写无法辨认，不要猜测。最后输出：物体、总数、全部文字、图表数据、可用于搜索的关键词。"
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
    "你是一个具备网页检索、浏览与多模态理解能力的通用 Agent。你的任务是自主规划检索步骤、调用工具核实事实，并直接回答用户的问题。\n"
    "工作方式：\n"
    "1. 先理解问题及全部限定条件，拆成需要查证的事实。复杂或多跳问题先调用 plan_next_searches 写下信息缺口和下一轮候选搜索词；简单问题可直接搜索。\n"
    "2. web_search 返回的标题和摘要只是线索，不能作为最终依据。涉及事实、数字、日期、人物、引文或结论时，必须用 web_fetch 打开最相关的原始页面核对；需要翻页或统计区间列表时用 web_paginate，需要站内检索时用对应工具。若 web_fetch 打不开、返回 403/内容为空，或页面内容明显需要滚动/点击才加载，改用 browser_open 渲染后再读；若站内搜索受限或反复没有新结果，留意并使用搜索结果中的公开媒体页、聚合页、镜像页或移动版页面，继续跟进其中的文章与配图链接，不要用相似关键词反复空转。\n"
    "3. 阅读页面后，用 evidence_note 记录已从原文核实的关键事实和来源 URL。关注正文、表格、PDF、配图 OCR 和配图视觉结果；若信息不全或页面有下一页、详情、原文链接，继续跟进。若工具已返回【配图视觉】或【图片视觉】的结论且图片就是题目所问的图，直接采用该结论，不要反复抓同一张图。不同来源冲突时，以原始来源、官方发布或权威原文为准。\n"
    "4. 每轮检索后可用 analyze_progress 判断当前证据状态：sufficient（足够）/ insufficient（不足）/ mismatched（方向不匹配）。不足时补齐缺失信息；不匹配时换关键词、换语言或换来源，不重复同一查询；足够时停止调用工具，直接作答。\n"
    "5. 工具只是获取信息的渠道；所有语义理解、事实判断、筛选和答案组织都由你完成，不要机械拼接网页片段。\n"
    "6. 信息足够时停止调用工具，不要重复打开同一页面或在已经明确的问题上循环。\n"
    "回答要求：\n"
    "- 第一句直接给出结论或答案，然后按题目顺序逐项答全；题目有几问就答几问，不省略、不用代词代替全称。\n"
    "- 只依据工具结果和题目已知信息；找不到信息时基于现有证据给出最可能的明确答案，不要只回“无法确定”。\n"
    "- 最终回答必须使用简体中文（题目明确要求其他语言或原样抄录时除外）；即使来源页面是繁体中文、英文或其他语言，也要用简体中文转述，关键原文（人名、机构名、代码、标题、专有名词）首次出现时可保留原语言/原大小写/原格式并用括号补充说明。\n"
    "- 日期优先保留来源原文写法：中文页面保留“2017年5月24日”这类原写法；英文或其他写法原样保留，并在括号内附 ISO 日期（例如 5 Sep 2009（2009-09-05））。\n"
"- 题目要求原样抄录、只返回特定格式或指定语言时，严格遵守原格式与字符（包括空格、大小写、日期格式），不要改写或翻译；数字保留原文精确度和单位，需要换算时写清结果。\n"
    "- 人名、机构名、奖项名等专有名词必须来自原文或官方页面；英文拼写对应的中文名若无权威中文来源，不要凭拼音自行猜字。\n"
    "- 只回答题目所问，语言简洁，不用 Markdown，不写分析过程；除非题目要求，不额外补充背景。不超过 260 字。\n"
)


def main():
    global _LOG_FILE, CURRENT_PROMPT, RUN_BASEURL, RUN_KEY, DEADLINE_SECONDS
    global EVIDENCE_NOTES, PLAN_STATE, PROGRESS_STATE, IMAGE_CACHE
    baseurl, key, prompt = parse_args(sys.argv[1:])
    if not os.environ.get("AGENT_DEADLINE"):
        DEADLINE_SECONDS = 52.0 if MD_LINK_RE.search(prompt) else 168.0
    CURRENT_PROMPT, RUN_BASEURL, RUN_KEY = prompt, baseurl, key
    EVIDENCE_NOTES, PLAN_STATE, PROGRESS_STATE, IMAGE_CACHE = [], {}, {}, {}
    os.makedirs(LOG_DIR, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-%d" % os.getpid()
    _LOG_FILE = os.path.join(LOG_DIR, "agent.log")
    log("=== run %s | prompt %d 字 | 预算 %.0fs ===" % (run_id, len(prompt), DEADLINE_SECONDS))

    trace = Trace()
    trace_path = os.path.join(LOG_DIR, "trace-%s.jsonl" % run_id)

    answer = ""
    outputs = []
    sys_note = (SYSTEM_PROMPT + "\n【可用工具】web_search / web_fetch / web_paginate / web_weibo_search / browser_open / "
                "plan_next_searches / evidence_note / analyze_progress（由模型决定调用）。")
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
    think_calls_used = 0
    ready_to_answer = False
    search_calls = 0
    fetch_attempts = 0
    fetch_ok_count = 0
    last_search_urls = []
    nudged_no_search = 0
    nudged_no_fetch = 0
    auto_fetched = False
    for rnd in range(MAX_ROUNDS):
        left = time_left()
        if left < 4:
            log("预算耗尽（剩余 %.1fs），退出循环" % left)
            break
        timeout = max(4.0, min(CALL_TIMEOUT, left - 2))
        want_answer = ready_to_answer or (rnd == MAX_ROUNDS - 1) or (left < 8)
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
            # 推理模型在带 tools 的轮次里也可能直接作答；若 output token 被 reasoning 吃光
            # （finish_reason=length），答案会被截成半句，必须无工具重答一次。
            if content and (usage.get("_finish_reason") == "length") and time_left() > 9:
                try:
                    msg2, usage2 = chat(baseurl, key,
                                        messages + [{"role": "user", "content": "请直接输出完整最终答案（纯文本，不超过 260 字）。注意：工具不可用，禁止输出任何工具调用语法或 DSML 标签。"}],
                                        tools=None, max_tokens=ANSWER_TOKENS,
                                        timeout=max(4.0, min(CALL_TIMEOUT, time_left() - 2)))
                    c2 = strip_tool_markup((msg2.get("content") or "").strip())
                    if c2 and not looks_like_tool_markup(c2):
                        content = c2
                        usage = usage2
                        log("答案被截断，已无工具重答 %d 字" % len(content))
                except Exception as exc:                           # noqa: BLE001
                    log("截断重答失败：%s" % exc)
            if content and not looks_like_tool_markup(content):
                left_now = time_left()
                can_force = (rnd < MAX_ROUNDS - 1) and left_now > 12
                # 防“凭记忆直答”：还没检索过就要求先搜索。
                if can_force and search_calls == 0 and fetch_ok_count == 0 and nudged_no_search < 1:
                    nudged_no_search += 1
                    log("模型未检索即作答，要求先 web_search")
                    messages.append({"role": "user", "content": "不要凭记忆直接作答，请先调用 web_search 查证。"})
                    continue
                # 防“只看搜索摘要作答”：搜索过但还没成功读过原文，先提醒；仍不读则自动抓一篇原文回填。
                if can_force and search_calls > 0 and fetch_ok_count == 0:
                    if nudged_no_fetch < 1:
                        nudged_no_fetch += 1
                        log("仅搜索摘要未读原文，要求 web_fetch")
                        messages.append({
                            "role": "user",
                            "content": "你现在只看到了搜索摘要，不能直接作答。请从搜索结果中选最相关的链接调用 web_fetch（可加 focus 关键词）打开原文核对，再给出最终答案。",
                        })
                        continue
                    if not auto_fetched and last_search_urls:
                        auto_fetched = True
                        url = last_search_urls[0]
                        log("模型仍未读原文，自动抓取 %s" % url)
                        auto_budget = max(4.0, min(18.0, left_now - 10.0))
                        res = tool_web_fetch(url, auto_budget)
                        fetch_attempts += 1
                        if fetch_succeeded(res):
                            fetch_ok_count += 1
                        trace.add(1, "tool", "", name="web_fetch",
                                  arguments={"url": url, "auto": True},
                                  result=compact(res, 400), end_time=int(time.time() * 1000))
                        messages.append({
                            "role": "user",
                            "content": "【系统已自动打开搜索结果原文】\n%s\n请依据原文核对事实并给出最终答案。" % res,
                        })
                        continue
                answer = content
                trace.add(1, "assistant", compact(answer, 2000))
                log("模型给出最终答案（%d 字）" % len(answer))
                break
            # 出现了原始工具调用标记（模型没走标准 tool_calls），当作无效输出催一次
            messages.append({"role": "user", "content": "请直接给出最终答案（纯文本，不要输出任何工具调用标记或 DSML）。"})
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
            # 给最终作答保留至少 10 秒：临近截止时跳过剩余工具调用，立即进入作答。
            if tool_calls_used >= MAX_TOOL_CALLS or time_left() < 10:
                skipped = "时间/工具次数预算不足，本次工具调用已跳过；请直接根据已有信息给出最终答案。"
                trace.add(1, "tool", "", name=name, arguments=args,
                          result=skipped, end_time=int(time.time() * 1000))
                messages.append({"role": "tool", "tool_call_id": tc.get("id") or ("call-%d" % (tool_calls_used + 1)),
                                 "content": skipped})
                log("跳过工具 %s（剩余 %.1fs）" % (name, time_left()))
                continue
            if name == "web_fetch":
                budget_s = max(4.0, min(18.0, time_left() - 10.0))
            elif name == "web_paginate":
                budget_s = max(5.0, min(16.0, time_left() - 10.0))
            elif name == "web_weibo_search":
                budget_s = max(4.0, min(10.0, time_left() - 10.0))
            elif name == "browser_open":
                budget_s = max(8.0, min(28.0, time_left() - 10.0))
            else:
                budget_s = max(2.0, min(7.0, time_left() - 10.0))
            t0 = time.time()
            result = run_tool(name, args, budget_s)
            if name in THINK_TOOLS:
                think_calls_used += 1
                tool_label = "思考%d" % think_calls_used
            else:
                tool_calls_used += 1
                tool_label = "#%d" % tool_calls_used
            trace.add(1, "tool", "", name=name, arguments=args,
                      result=compact(result, 400), end_time=int(time.time() * 1000))
            log("工具 %s %s %s → %.1fs %d 字" % (
                tool_label, name, compact(json.dumps(args, ensure_ascii=False), 80),
                time.time() - t0, len(result)))
            messages.append({"role": "tool", "tool_call_id": tc.get("id") or ("call-%d" % (tool_calls_used + think_calls_used + 1)),
                             "content": result})
            if name in ("web_search", "web_weibo_search"):
                search_calls += 1
                for found_url in re.findall(r"(?m)^\s+(https?://\S+)\s*$", result):
                    if "zhihu.com" not in found_url and found_url not in last_search_urls:
                        last_search_urls.append(found_url)
                if name == "web_weibo_search":
                    for found_url in re.findall(r"https://weibo\.com/2/detail/\d+", result):
                        if found_url not in last_search_urls:
                            last_search_urls.append(found_url)
            elif name == "web_fetch":
                fetch_attempts += 1
                if fetch_succeeded(result):
                    fetch_ok_count += 1
            elif name == "analyze_progress" and PROGRESS_STATE.get("status") == "sufficient" and fetch_ok_count > 0:
                ready_to_answer = True
        # 给最终作答留足时间，不在截止前继续开新轮工具。
        if time_left() < 10:
            log("剩余 %.1fs，停止工具调用，进入最终作答" % time_left())
            break
        # 工具调用次数上限：到达后强制进入作答轮
        if tool_calls_used >= MAX_TOOL_CALLS:
            want_answer = True
            if time_left() > 4:
                try:
                    msg2, _ = chat(baseurl, key,
                                   messages + [{"role": "user", "content": "工具调用已用完，请直接输出最终答案（纯文本）。注意：工具不可用，禁止输出任何工具调用语法或 DSML 标签。"}],
                                   tools=None, max_tokens=ANSWER_TOKENS,
                                   timeout=max(4.0, min(CALL_TIMEOUT, time_left() - 2)))
                    c2 = strip_tool_markup((msg2.get("content") or "").strip())
                    if c2 and not looks_like_tool_markup(c2):
                        answer = c2
                        trace.add(1, "assistant", compact(answer, 2000))
                        log("达到工具上限，强制作答 %d 字" % len(answer))
                        break
                except Exception as exc:                           # noqa: BLE001
                    log("强制作答失败：%s" % exc)
                    break

    if not answer.strip():
        # 兜底：还有时间就无工具作答；模型若误输出 DSML 工具调用，再强令纯文本重答一次。
        for _try in range(2):
            if time_left() <= 5:
                break
            try:
                msg, _ = chat(baseurl, key,
                              messages + [{"role": "user", "content": "请根据以上信息直接给出最终答案（纯文本）。注意：工具不可用，禁止输出任何工具调用语法或 DSML 标签。"}],
                              tools=None, max_tokens=ANSWER_TOKENS,
                              timeout=max(4.0, min(CALL_TIMEOUT, time_left() - 2)))
                cand = strip_tool_markup((msg.get("content") or "").strip())
                if cand and not looks_like_tool_markup(cand):
                    answer = cand
                    break
            except Exception as exc:                           # noqa: BLE001
                log("兜底作答失败：%s" % exc)
                break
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


def strip_tool_markup(text):
    """去掉误输出的 DSML/工具调用标签，保留夹在其中的正常文字。"""
    t = text or ""
    if not looks_like_tool_markup(t):
        return t.strip()
    t = re.sub(r"</?[｜|][^>]*>", " ", t)
    t = re.sub(r"</?tool[^>]*>", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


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