#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取网页/PDF 正文。HTML 优先用 Firecrawl 提取主内容，失败再走本地抓取与 Jina Reader。

用法：
    python3 /root/dsh_fetch.py <URL> [字符数，默认 2400] [focus关键词]

路线：
  1) 普通网页：Firecrawl /v2/scrape（渲染 JS、去导航、转正文）→ 本地代理直连 → Jina Reader
  2) PDF：本地下载 + pdftotext -layout（保留表格列）→ Firecrawl → Jina Reader
"""
import html
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dsh_firecrawl  # noqa: E402

PROXY = "http://127.0.0.1:7897"
_PROXY_UP = None

# 正文预算：Firecrawl 已去掉导航噪声，默认多给一些，避免只看摘要错过表格/脚注。
DEFAULT_CHARS = int(os.environ.get("DSH_FETCH_CHARS") or 2400)
MAX_CHARS = int(os.environ.get("DSH_FETCH_MAX_CHARS") or 4000)
# 单次请求 6s、Firecrawl 11s、Jina 兜底 8s、整脚本 16s。
REQUEST_TIMEOUT = float(os.environ.get("DSH_FETCH_TIMEOUT") or 6)
FIRECRAWL_TIMEOUT = float(os.environ.get("DSH_FIRECRAWL_TIMEOUT") or 8)
JINA_TIMEOUT = float(os.environ.get("DSH_FETCH_JINA") or 8)
TOTAL_DEADLINE = float(os.environ.get("DSH_FETCH_TOTAL") or 16)

UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36",
]
BLOCK_MARKERS = ("实名认证", "手机号验证", "请登录", "扫码登录", "账号异常", "访问受限",
                 "仅限登录用户", "页面不存在", "该内容已被删除", "安全验证", "人机验证",
                 "滑动验证", "验证码", "just a moment", "access denied", "403 forbidden",
                 "unhuman", "请开启 javascript", "enable javascript", "cf-chl")
# 登录墙/反爬提示条一定出现在开头；真文章里「实名认证」常出现在 400 字之后。
BLOCK_HEAD_CHARS = 400
# 短正文里出现拦截文案就基本是拦截页本身。
BLOCK_MAX_LEN = 3000

# 死规则：知乎 IP 已被封死，Jina 拿到的也是同一张验证页。
# 任何知乎链接直接拒绝，一个字节都不发，把时间留给后面的题。
BLOCKED_HOST_KEYWORDS = ("zhihu",)


def is_blocked_host(url):
    """域名里带 zhihu 一律拉黑（含 www/zhuanlan/链接跳转前的短链）。"""
    try:
        host = urllib.parse.urlsplit(url if "//" in url else "//" + url).hostname or ""
    except Exception:                                              # noqa: BLE001
        host = ""
    host = host.lower()
    return any(k in host for k in BLOCKED_HOST_KEYWORDS)


def proxy_alive():
    global _PROXY_UP
    if _PROXY_UP is not None:
        return _PROXY_UP
    try:
        import socket
        host, port = PROXY.split("//", 1)[1].split(":")
        conn = socket.create_connection((host, int(port)), timeout=2)
        conn.close()
        _PROXY_UP = True
    except Exception:
        _PROXY_UP = False
    return _PROXY_UP


def build_opener(use_proxy=True):
    handlers = []
    if use_proxy and proxy_alive():
        handlers.append(urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))
    return urllib.request.build_opener(*handlers)


def decode(raw, content_type):
    if "gb" in (content_type or "").lower():
        return raw.decode("gb18030", "replace")
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def to_text(page):
    page = re.sub(r"<script[^>]*>.*?</script>", " ", page, flags=re.S | re.I)
    page = re.sub(r"<style[^>]*>.*?</style>", " ", page, flags=re.S | re.I)
    page = re.sub(r"<!--.*?-->", " ", page, flags=re.S)
    page = re.sub(r"<(br|p|div|li|h[1-6]|tr|section|article)[^>]*>", "\n", page, flags=re.I)
    page = re.sub(r"<[^>]*>", " ", page)          # 不设长度上限：class 列表可能极长
    page = html.unescape(page)
    page = re.sub(r"<[^>]*>", " ", page)          # 二次清洗：被转义过的标签
    page = re.sub(r"[ \t\r\f\v]+", " ", page)
    page = re.sub(r"\n\s*\n+", "\n", page)
    return page.strip()


_IMG_JUNK = ("face.t.sinajs.cn", "smiley", "emoji", "emoticon", "favicon",
             "qrcode", "qr-code", "avatar", "logo.", "/logo", "icon_", "/icon",
             "static/media", "get_app", "loading", "spacer", "blank.gif",
             "tvax1.sinaimg", "tvax2.sinaimg", "tvax3.sinaimg", "tvax4.sinaimg")
_LINK_WORDS = ("下一页", "下页", "上一页", "尾页", "next", "more", "full", "public log",
               "update", "updates", "log", "完整", "全部", "更多", "详情", "查看",
               "archive", "page", "list", "index", "source", "原文", "附件", "download")


def _attrs(tag):
    out = {}
    for m in re.finditer(r'([A-Za-z0-9_-]+)\s*=\s*(["\'])(.*?)\2', tag, re.S):
        out[m.group(1).lower()] = html.unescape(m.group(3)).strip()
    return out


def extract_media(page, base_url):
    """从原始 HTML 提取正文配图与链接线索（图片优先 data-src，链接保留锚文本）。"""
    images, links, seen_i, seen_l = [], [], set(), set()
    for tag in re.findall(r"<img\b[^>]*>", page or "", flags=re.I | re.S):
        attrs = _attrs(tag)
        alt = re.sub(r"\s+", " ", attrs.get("alt") or "").strip()
        src = ""
        for key in ("data-src", "data-original", "data-url", "data-lazy-src",
                    "data-echo", "data-actualsrc", "src"):
            val = attrs.get(key) or ""
            if val and not val.startswith("data:"):
                src = val
                break
        if not src:
            continue
        src = urllib.parse.urljoin(base_url, src).strip()
        if not src.startswith("http"):
            continue
        low = (src + " " + alt).lower()
        if any(bad in low for bad in _IMG_JUNK):
            continue
        path = urllib.parse.urlsplit(src).path.lower()
        if not path.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")) and not any(
                h in low for h in ("sinaimg.cn", "douyinpic.com", "xhscdn.com", "byteimg.com")):
            continue
        if src in seen_i:
            continue
        seen_i.add(src)
        images.append((alt[:50], src))
    for m in re.finditer(r"<a\b([^>]*)>(.*?)</a>", page or "", flags=re.I | re.S):
        attrs = _attrs(m.group(1))
        href = attrs.get("href") or ""
        if not href or href.lower().startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        href = urllib.parse.urljoin(base_url, html.unescape(href)).strip()
        if not href.startswith("http"):
            continue
        text = re.sub(r"<[^>]+>", " ", m.group(2))
        text = re.sub(r"\s+", " ", html.unescape(text)).strip()
        if not text or len(text) > 400:
            continue
        key = (text.lower(), href)
        if key in seen_l:
            continue
        seen_l.add(key)
        links.append((text, href))
    return images, links


def media_note(images, links, focus="", max_images=6, max_links=10, budget=850):
    """渲染【页面配图】与【页面链接】，优先保留与 focus 或翻页/完整日志相关的链接。"""
    if not images and not links:
        return ""
    terms = [t.lower() for t in re.split(r"[\s,，、]+", focus or "") if len(t.strip()) >= 2]
    scored = []
    for idx, (text, href) in enumerate(links):
        blob = (text + " " + href).lower()
        score = sum(3 for t in terms if t in blob)
        if any(word in blob for word in _LINK_WORDS):
            score += 2
        if text.lower() in ("下一页", "下页", "next", "more", "更多", "完整日志", "查看完整日志"):
            score += 3
        if score > 0:
            scored.append((-score, idx, text, href))
    scored.sort(key=lambda x: (x[0], x[1]))
    picked, seen = [], set()
    for _score, _idx, text, href in scored[:max_links]:
        if href in seen:
            continue
        seen.add(href)
        picked.append((text, href))
    # 如果关键词链接不足，再补前几条普通链接，让模型能看到站内导航。
    if len(picked) < 4:
        for text, href in links[:8]:
            if href not in seen:
                seen.add(href)
                picked.append((text, href))
            if len(picked) >= 4:
                break
    parts, used = [], 0
    if images:
        parts.append("【页面配图】")
        for i, (alt, src) in enumerate(images[:max_images], 1):
            line = "%d. %s%s" % (i, ("[%s] " % alt) if alt else "", src)
            if used + len(line) > budget:
                break
            parts.append(line)
            used += len(line) + 1
    if picked and used < budget:
        parts.append("【页面链接】")
        for i, (text, href) in enumerate(picked, 1):
            shown = text[:60]
            for t in terms:
                pos = text.lower().find(t)
                if pos >= 0:
                    shown = text[max(0, pos - 24):pos + 40].strip()
                    break
            line = "%d. %s -> %s" % (i, shown, href)
            if used + len(line) > budget:
                break
            parts.append(line)
            used += len(line) + 1
    return "\n".join(parts)[:budget]


def emit_page(text, focus, limit, label, images=None, links=None):
    """输出正文节选 + 页面配图/链接线索；有媒体线索时给正文留 65% 预算。"""
    media = media_note(images or [], links or [], focus)
    main_limit = max(500, int(limit * 0.65)) if media else limit
    emit_text(text, focus, main_limit, label)
    if media:
        print(media)


def normalize_url(url):
    """把含中文/空格的 URL 规范成可请求的 ASCII 形式（保留已有 % 转义）。"""
    raw = (url or "").strip()
    try:
        parts = urllib.parse.urlsplit(raw)
        path = urllib.parse.quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = urllib.parse.quote(parts.query, safe="=&%/:?@!$'()*+,;[]~-._")
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))
    except Exception:                                              # noqa: BLE001
        return raw


def request(url, timeout=REQUEST_TIMEOUT, use_proxy=True):
    url = normalize_url(url)
    req = urllib.request.Request(url, headers={
        "User-Agent": random.choice(UAS),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept": "text/html,application/xhtml+xml,application/pdf,*/*",
        "Accept-Encoding": "identity",
    })
    opener = build_opener(use_proxy=use_proxy)
    resp = opener.open(req, timeout=timeout)
    ctype = resp.headers.get("Content-Type", "")
    final = resp.geturl()
    limit = 12 * 1024 * 1024 if ("pdf" in ctype.lower() or
                                  final.lower().split("?")[0].endswith(".pdf")) else 2 * 1024 * 1024
    body = resp.read(limit)
    return resp.getcode(), final, ctype, body


def fetch_any(url, timeout=REQUEST_TIMEOUT):
    """抓一次，永不抛异常；返回 (status, final_url, ctype, body, err)。

    注意 HTTPError 也带回真实状态码和响应体（拦截页正文就在里面）。
    """
    try:
        status, final, ctype, body = request(url, timeout=timeout)
        return status, final, ctype, body, ""
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(12 * 1024 * 1024)
        except Exception:                                          # noqa: BLE001
            body = b""
        headers = getattr(exc, "headers", None)
        ctype = headers.get("Content-Type", "") if headers else ""
        # 代理出口 IP 被部分站点拦截（403/451），但服务器直连可能正常，短超时补试一次。
        if exc.code in (403, 429, 451, 502, 503) and proxy_alive():
            try:
                st2, final2, ctype2, body2 = request(
                    url, timeout=min(timeout, 3.5), use_proxy=False)
                if st2 == 200 and body2:
                    return st2, final2, ctype2, body2, ""
            except Exception:                                      # noqa: BLE001
                pass
        return exc.code, (exc.geturl() or url), ctype, body, str(exc)
    except Exception as exc:                                       # noqa: BLE001
        # 代理偶发 SSL/连接错误（如部分港交所/政府域名）时，立即改直连再试一次。
        try:
            status, final, ctype, body = request(url, timeout=timeout, use_proxy=False)
            return status, final, ctype, body, ""
        except urllib.error.HTTPError as exc2:
            try:
                body = exc2.read(2 * 1024 * 1024)
            except Exception:                                      # noqa: BLE001
                body = b""
            headers = getattr(exc2, "headers", None)
            ctype = headers.get("Content-Type", "") if headers else ""
            return exc2.code, (exc2.geturl() or url), ctype, body, str(exc2)
        except Exception as exc2:                                  # noqa: BLE001
            return 0, url, "", b"", "%s；直连也失败：%s" % (exc, exc2)


def looks_blocked(text):
    """反爬/登录墙判定：命中文案 且（出现在开头 400 字内 或 正文 < 3000 字）。

    只看「开头」是不够的：muchong 这类站点把提示条塞在导航之后，
    但整篇正文也只有 2000 字；只按长度判也不够——有的墙页正文并不短。
    两个条件缺一不可，才不会把 400 字之后正常讨论「实名认证」的长文误杀。
    """
    text = text or ""
    low = text.lower()
    pos = -1
    for marker in BLOCK_MARKERS:
        found = low.find(marker.lower())
        if found >= 0 and (pos < 0 or found < pos):
            pos = found
    if pos < 0:
        return False
    return pos < BLOCK_HEAD_CHARS or len(text) < BLOCK_MAX_LEN


def via_jina(url, limit, budget=JINA_TIMEOUT):
    """Jina Reader：把目标页转成 markdown 纯文本，用于绕过多数反爬。

    只尝试一次 —— 免费额度 403/429 时重试同样是 403，白等 2 秒还不如放弃。
    """
    jurl = "https://r.jina.ai/" + url
    status, _final, _ctype, body, err = fetch_any(jurl, timeout=max(2.0, budget))
    text = body.decode("utf-8", "replace")
    text = re.sub(r"(?m)^(Title|URL Source|Published Time|Markdown Content):.*$", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if status != 200:
        print("Jina Reader 返回 HTTP %s%s（不重试，直接放弃）"
              % (status or "无响应", (" (%s)" % err) if err and not status else ""))
        return ""
    if looks_blocked(text):
        print("Jina Reader 拿到的仍是拦截页（目标站点需登录/人机校验），放弃")
        return ""
    if len(text) < 40:
        print("Jina Reader 返回内容过短（%d 字符）" % len(text))
        return ""
    print("（以下内容经 Jina Reader 转换）")
    print(text[:limit])
    return text


def strip_boilerplate(text):
    """跳过页头导航/菜单：找到第一处连续出现多条长行的位置，当作正文起点。"""
    lines = text.split("\n")
    for i in range(len(lines)):
        window = lines[i:i + 12]
        if sum(1 for line in window if len(line) >= 100) >= 3:
            return "\n".join(lines[i:]) if i > 0 else text
    return text


def focus_excerpts(text, focus, limit):
    """在整页正文里找出包含 focus 关键词（空格分隔，任一命中）的段落，按原顺序返回。"""
    terms = [t.strip().lower() for t in re.split(r"[\s,，、]+", focus) if t.strip()]
    if not terms:
        return ""
    all_lines = text.split("\n")
    hits, seen = [], set()
    for idx, line in enumerate(all_lines):
        low = line.lower()
        if not any(t in low for t in terms):
            continue
        # 长的命中块打包 5 行，便于把相邻的日期、配图、来源字段一起带给模型。
        block = " | ".join(x.strip() for x in all_lines[idx:idx + 5] if x.strip())
        block = block[:420]
        key = block[:60]
        if not block or key in seen:
            continue
        seen.add(key)
        # 用合并后的 3 行一起判断命中词与数字：财务表格常把科目名和数值拆成多行。
        block_low = block.lower()
        score = sum(1 for t in terms if t in block_low)
        num_bonus = min(len(re.findall(r"\d[\d,.]*", block)), 6)
        # 短行+带数字优先，避免长段落把 1000 字预算占满而挤掉真正的表格行。
        table_bonus = 6 if len(line.strip()) <= 90 and num_bonus else 0
        hits.append((-(score + table_bonus), -num_bonus, idx, block))
    hits.sort()
    out, total = [], 0
    for _neg, _rank, _idx, line in hits:
        piece = line if len(line) <= 360 else line[:360] + "…"
        if total + len(piece) > limit:
            break
        out.append(piece)
        total += len(piece)
    return "\n".join(out)[:limit]


def emit_text(text, focus, limit, label):
    """按 focus 定位段落，否则输出正文前 limit 字符。"""
    if focus and len(text) > limit:
        hits = focus_excerpts(text, focus, limit)
        if hits:
            print("【%s内命中「%s」的段落】\n%s" % (label, focus, hits))
            return
    print(text[:limit])


def via_firecrawl(url, limit, focus, budget):
    """Firecrawl 提取正文：优先用于 JS 页面/反爬页面，也兜底解析 PDF。"""
    if budget < 2.5:
        return False
    try:
        text = dsh_firecrawl.scrape(url, timeout=min(FIRECRAWL_TIMEOUT, budget))
    except Exception as exc:                                       # noqa: BLE001
        print("Firecrawl 调用失败：%s" % exc)
        return False
    if not text:
        print("Firecrawl 未返回正文，继续尝试本地抓取…")
        return False
    if len(text) < 80:
        print("Firecrawl 返回内容过短（%d 字符），继续尝试本地抓取…" % len(text))
        return False
    # 长文里出现「请登录/验证码」等只是正文提及，只有短页面才判定为拦截页。
    if len(text) < 1500 and looks_blocked(text):
        print("Firecrawl 拿到的疑似拦截页，继续尝试本地抓取…")
        return False
    images, links = [], []
    # Firecrawl 的 Markdown 会丢掉 <a href> 和懒加载图片；本地 HTML 再补一份配图/链接线索。
    local_budget = min(3.5, max(1.0, budget - 2.0))
    try:
        st, final_url, ctype, raw = request(url, timeout=local_budget, use_proxy=False)
        if st == 200 and raw and "html" in (ctype or "").lower():
            page = decode(raw, ctype)
            images, links = extract_media(page, final_url)
    except Exception:                                              # noqa: BLE001
        pass
    for anchor, href in re.findall(r"\[链接:([^\]]+)\]\s*(https?://[^\s\]\)]+)", text):
        if not any(href == h for _t, h in links):
            links.append((anchor.strip(), href.rstrip(".,;")))
    print("【Firecrawl 原文】")
    emit_page(text, focus, limit, "原文", images, links)
    return True


def parse_pdf(raw, focus, limit, label="PDF "):
    """pdftotext -layout 解析 PDF，保留表格列；成功输出并返回 True。"""
    if not raw:
        return False
    if shutil.which("pdftotext") is None:
        print("未安装 pdftotext，PDF 改用 Firecrawl 解析…")
        return False
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
            tmp.write(raw)
            tmp.flush()
            out = subprocess.run(["pdftotext", "-q", "-layout", tmp.name, "-"],
                                 capture_output=True, timeout=12).stdout
        body = out.decode("utf-8", "replace")
        body = re.sub(r"[ \t]+", " ", body)
        body = re.sub(r"\n\s*\n+", "\n", body).strip()
        if not body:
            return False
        emit_text(body, focus, limit, label)
        return True
    except Exception as exc:                                       # noqa: BLE001
        print("PDF 解析失败（%s）" % exc)
        return False


def main():
    if len(sys.argv) < 2:
        print("用法: python3 /root/dsh_fetch.py <URL> [字符数] [focus关键词]", file=sys.stderr)
        return 2
    started = time.time()
    url = sys.argv[1]
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_CHARS
    limit = max(200, min(limit, MAX_CHARS))        # 上限锁死 4000，防止 token 爆炸
    focus = sys.argv[3] if len(sys.argv) > 3 else ""

    if is_blocked_host(url):
        print("知乎域名已物理拉黑（IP 被封 + Jina 同样拦截），直接放弃，不消耗任何时间。")
        return 1

    is_pdf_hint = url.lower().split("?")[0].endswith(".pdf")
    is_plain_hint = url.lower().split("?")[0].endswith(".txt")
    direct_first = is_pdf_hint or is_plain_hint
    status, final_url, ctype, raw, err = 0, url, "", b"", ""

    # 1) PDF / TXT 直链：本地直接取原文最准（PDF 保留表格列，RFC 等纯文本不被 Markdown 转换改写）。
    if direct_first:
        status, final_url, ctype, raw, err = fetch_any(url, timeout=REQUEST_TIMEOUT)
        if is_pdf_hint and raw and parse_pdf(raw, focus, limit):
            return 0
        if is_plain_hint and status == 200 and raw:
            low_ctype = (ctype or "").lower()
            if "html" in low_ctype:
                plain_text = strip_boilerplate(to_text(decode(raw, ctype)))
            else:
                plain_text = decode(raw, ctype).replace("\r\n", "\n").replace("\r", "\n")
                plain_text = re.sub(r"[ \t]+\n", "\n", plain_text).strip()
            if plain_text and not looks_blocked(plain_text):
                emit_text(plain_text, focus, limit, "原文")
                return 0
    else:
        # 2) 普通网页：Firecrawl 优先（渲染 JS、去导航噪声、避开反爬），失败再本地直连。
        left = TOTAL_DEADLINE - (time.time() - started)
        if via_firecrawl(url, limit, focus, left):
            return 0

        status, final_url, ctype, raw, err = fetch_any(url, timeout=REQUEST_TIMEOUT)
        if err:
            print("直连失败（6s 内）：%s" % err)
        is_pdf = "pdf" in ctype.lower()
        if status == 200 and not is_pdf:
            page = decode(raw, ctype)
            text = strip_boilerplate(to_text(page))
            if text and not looks_blocked(text):
                images, links = extract_media(page, final_url)
                emit_page(text, focus, limit, "页面", images, links)
                return 0
            print("命中反爬/空正文")
        elif is_pdf and raw:
            if parse_pdf(raw, focus, limit):
                return 0

    # 3) PDF/TXT 直链本地解析失败：再让 Firecrawl 兜底一次（Firecrawl 也能解析 PDF）。
    if direct_first:
        left = TOTAL_DEADLINE - (time.time() - started)
        if via_firecrawl(url, limit, focus, left):
            return 0

    # 4) 总时长闸门：本地/Firecrawl 已耗掉大半时间，就别再去 Jina 排队。
    left = TOTAL_DEADLINE - (time.time() - started)
    if left < 3.0:
        print("抓取总耗时已到上限，立即放弃该网页（不重试）。")
        return 1
    try:
        if via_jina(url, limit, budget=min(JINA_TIMEOUT, left)):
            return 0
    except Exception as exc:                                       # noqa: BLE001
        print("Jina Reader 也失败: %s" % exc)

    print("抓取失败（HTTP %s），放弃: %s" % (status or "无响应", final_url))
    return 1


if __name__ == "__main__":
    sys.exit(main())
