#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取网页/PDF 正文。反爬（403/验证码）时自动改用 Jina Reader 重取。

用法：
    python3 /root/dsh_fetch.py <URL> [字符数，默认 3000]

路线：
  1) 本地代理 127.0.0.1:7897（探不通就直连）+ 随机 Chrome UA
  2) 失败或命中反爬页 → https://r.jina.ai/<原URL>（同样走代理）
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

PROXY = "http://127.0.0.1:7897"
_PROXY_UP = None

# 快速失败：正文只要前 2000 字符（核心数据都在这儿），多余内容只会拖慢生成。
DEFAULT_CHARS = int(os.environ.get("DSH_FETCH_CHARS") or 2000)
MAX_CHARS = int(os.environ.get("DSH_FETCH_MAX_CHARS") or 2000)
# 单次请求 6s、Jina 兜底 8s、整脚本 10s —— 超了就是没有，绝不重试、绝不恋战。
# 秒数不再写死在调用点：默认值保留，环境变量可覆盖（与 profile 的 timeoutMs: 8000 对齐）。
REQUEST_TIMEOUT = float(os.environ.get("DSH_FETCH_TIMEOUT") or 6)
JINA_TIMEOUT = float(os.environ.get("DSH_FETCH_JINA") or 8)
TOTAL_DEADLINE = float(os.environ.get("DSH_FETCH_TOTAL") or 10)

UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/119.0.0.0 Safari/537.36",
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


def request(url, timeout=REQUEST_TIMEOUT, use_proxy=True):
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
        # 短的命中行（标题/表格行）往往信息最密，连同后面两行一起给出（金额常在邻行/邻列）。
        block = " | ".join(x.strip() for x in all_lines[idx:idx + 3] if x.strip())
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


def main():
    if len(sys.argv) < 2:
        print("用法: python3 /root/dsh_fetch.py <URL> [字符数] [focus关键词]", file=sys.stderr)
        return 2
    started = time.time()
    url = sys.argv[1]
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_CHARS
    limit = max(200, min(limit, MAX_CHARS))        # 上限锁死 3000，防止 token 爆炸
    focus = sys.argv[3] if len(sys.argv) > 3 else ""

    if is_blocked_host(url):
        print("知乎域名已物理拉黑（IP 被封 + Jina 同样拦截），直接放弃，不消耗任何时间。")
        return 1

    status, final_url, ctype, raw, err = fetch_any(url, timeout=REQUEST_TIMEOUT)
    if err:
        print("直连失败（6s 内）：%s" % err)
    is_pdf = "pdf" in ctype.lower() or url.lower().split("?")[0].endswith(".pdf")

    if status == 200 and not is_pdf:
        text = strip_boilerplate(to_text(decode(raw, ctype)))
        if text and not looks_blocked(text):
            if focus and len(text) > limit:
                hits = focus_excerpts(text, focus, limit)
                if hits:
                    print("【页面内命中「%s」的段落】\n%s" % (focus, hits))
                    return 0
            print(text[:limit])
            return 0
        print("命中反爬/空正文")
    elif is_pdf and raw:
        if shutil.which("pdftotext") is None:
            print("未安装 pdftotext，PDF 改用 Jina Reader 解析…")
        else:
            try:
                with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
                    tmp.write(raw)
                    tmp.flush()
                    out = subprocess.run(["pdftotext", "-q", "-layout", tmp.name, "-"],
                                         capture_output=True, timeout=12).stdout
                body = out.decode("utf-8", "replace")
                body = re.sub(r"[ \t]+", " ", body)
                body = re.sub(r"\n\s*\n+", "\n", body).strip()
                if body:
                    if focus and len(body) > limit:
                        hits = focus_excerpts(body, focus, limit)
                        if hits:
                            print("【PDF 内命中「%s」的段落】\n%s" % (focus, hits))
                            return 0
                    print(body[:limit])
                    return 0
            except Exception as exc:                               # noqa: BLE001
                print("PDF 解析失败（%s），改用 Jina Reader…" % exc)

    # 总时长闸门：原生抓取已经耗掉大半时间，就别再去 Jina 排一次队。
    left = TOTAL_DEADLINE - (time.time() - started)
    if left < 3.0:
        print("抓取总耗时已到 10s 上限，立即放弃该网页（不重试）。")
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
