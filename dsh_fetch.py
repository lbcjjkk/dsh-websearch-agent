#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取网页/PDF 正文。反爬（403/验证码）时自动改用 Jina Reader 重取。

用法：
    python3 dsh_fetch.py <URL> [字符数，默认 3000]

代理通过环境变量注入，不硬编码任何地址：
    export PROXY_URL="http://127.0.0.1:7897"   # 可选，留空则直连

三级降级路线：
  1) 原生抓取（随机 Chrome UA + 多编码兼容）
  2) 代理加速（PROXY_URL 配置且探通时自动启用）
  3) Jina Reader 兜底（403 / 验证码 / PDF 解析失败时接管）
"""
import html
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

PROXY = os.getenv("PROXY_URL", "").strip()
DEFAULT_CHARS = 3000
DEFAULT_CHARS = 3000

UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/119.0.0.0 Safari/537.36",
]
BLOCK_MARKERS = ("安全验证", "验证码", "just a moment", "access denied", "403 forbidden",
                 "unhuman", "请开启 javascript", "enable javascript", "cf-chl")
# 拦截页通常很短；正文里偶尔提到“验证码”的长文章不该被误杀。
BLOCK_MAX_LEN = 2500

# 域名黑名单：这些站会强制人机校验，原生抓取与 Jina 兜底都会拿到同一张验证页，
# 与其耗满超时不如直接跳过，把时间留给后续查询。可按需增删。
BLOCKED_HOST_KEYWORDS = ("zhihu",)


def is_blocked_host(url):
    """命中黑名单即直接拒绝，一个字节都不发。"""
    try:
        host = urllib.parse.urlsplit(url if "//" in url else "//" + url).hostname or ""
    except Exception:                                              # noqa: BLE001
        host = ""
    host = host.lower()
    return any(k in host for k in BLOCKED_HOST_KEYWORDS)


def build_opener():
    """PROXY_URL 配置且端口探通时挂代理，否则直连（探不通绝不阻塞流程）。"""
    handlers = []
    if PROXY:
        try:
            parsed = urllib.parse.urlsplit(PROXY if "//" in PROXY else "//" + PROXY)
            host = parsed.hostname or ""
            port = parsed.port or 8080
            with socket.create_connection((host, port), timeout=2):
                handlers.append(urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))
        except Exception:                                          # noqa: BLE001
            handlers = []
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


def request(url, timeout=12):
    req = urllib.request.Request(url, headers={
        "User-Agent": random.choice(UAS),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept": "text/html,application/xhtml+xml,application/pdf,*/*",
        "Accept-Encoding": "identity",
    })
    opener = build_opener()
    resp = opener.open(req, timeout=timeout)
    body = resp.read(2 * 1024 * 1024)
    return resp.getcode(), resp.geturl(), resp.headers.get("Content-Type", ""), body


def fetch_any(url, timeout=12):
    """抓一次，永不抛异常；返回 (status, final_url, ctype, body, err)。

    注意 HTTPError 也带回真实状态码和响应体（拦截页正文就在里面）。
    """
    try:
        status, final, ctype, body = request(url, timeout=timeout)
        return status, final, ctype, body, ""
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(2 * 1024 * 1024)
        except Exception:                                          # noqa: BLE001
            body = b""
        headers = getattr(exc, "headers", None)
        ctype = headers.get("Content-Type", "") if headers else ""
        return exc.code, (exc.geturl() or url), ctype, body, str(exc)
    except Exception as exc:                                       # noqa: BLE001
        return 0, url, "", b"", str(exc)


def looks_blocked(text):
    """命中拦截词且内容很短才算被拦（长正文里的“验证码”多数是正常讨论）。"""
    text = text or ""
    head = text[:1500].lower()
    if not any(m in head for m in BLOCK_MARKERS):
        return False
    return len(text) < BLOCK_MAX_LEN


def via_jina(url, limit, attempts=2):
    """Jina Reader：把目标页转成 markdown 纯文本，用于绕过多数反爬。"""
    jurl = "https://r.jina.ai/" + url
    text = ""
    for i in range(attempts):
        status, _final, _ctype, body, err = fetch_any(jurl, timeout=20)
        text = body.decode("utf-8", "replace")
        text = re.sub(r"(?m)^(Title|URL Source|Published Time|Markdown Content):.*$", "", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if status == 200 and len(text) >= 40:
            break
        # Jina 免费额度会偶发 403/429，退一步再试一次。
        if i + 1 < attempts:
            time.sleep(2)
            continue
        if status != 200:
            print("Jina Reader 返回 HTTP %s%s" % (status or "无响应",
                                              (" (%s)" % err) if err and not status else ""))
            return ""
    if looks_blocked(text):
        print("Jina Reader 拿到的仍是拦截页（目标站点需登录/人机校验）")
        return ""
    if len(text) < 40:
        print("Jina Reader 返回内容过短（%d 字符）" % len(text))
        return ""
    print("（以下内容经 Jina Reader 转换）")
    print(text[:limit])
    return text


def main():
    if len(sys.argv) < 2:
        print("用法: python3 dsh_fetch.py <URL> [字符数]", file=sys.stderr)
        return 2
    url = sys.argv[1]
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_CHARS

    if is_blocked_host(url):
        print("知乎域名已物理拉黑（IP 被封 + Jina 同样拦截），直接放弃，不消耗任何时间。")
        return 1

    status, final_url, ctype, raw, err = fetch_any(url)
    if err:
        print("直连失败: %s" % err)
    is_pdf = "pdf" in ctype.lower() or url.lower().split("?")[0].endswith(".pdf")

    if status == 200 and not is_pdf:
        text = to_text(decode(raw, ctype))
        if text and not looks_blocked(text):
            print(text[:limit])
            return 0
        print("命中反爬/空正文，改用 Jina Reader 重试…")
    elif is_pdf and raw:
        if shutil.which("pdftotext") is None:
            print("未安装 pdftotext，PDF 改用 Jina Reader 解析…")
        else:
            try:
                with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
                    tmp.write(raw)
                    tmp.flush()
                    out = subprocess.run(["pdftotext", "-q", tmp.name, "-"],
                                         capture_output=True, timeout=25).stdout
                body = out.decode("utf-8", "replace")
                body = re.sub(r"[ \t]+", " ", body)
                body = re.sub(r"\n\s*\n+", "\n", body).strip()
                if body:
                    print(body[:limit])
                    return 0
            except Exception as exc:                               # noqa: BLE001
                print("PDF 解析失败（%s），改用 Jina Reader…" % exc)

    try:
        if via_jina(url, limit):
            return 0
    except Exception as exc:                                       # noqa: BLE001
        print("Jina Reader 也失败: %s" % exc)

    print("抓取失败（HTTP %s）: %s" % (status or "无响应", final_url))
    return 1


if __name__ == "__main__":
    sys.exit(main())
