#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检索工具：Google News RSS（带日期新闻） + Bing 网页结果的双通道检索。

代理通过环境变量注入，不硬编码任何地址：
    export PROXY_URL="http://127.0.0.1:7897"   # 可选，留空则直连

用法：
    python3 dsh_search.py "查询词"            # 新闻 + 网页（默认）
    python3 dsh_search.py --news "查询词"     # 只查新闻
    python3 dsh_search.py --web  "查询词"     # 只查网页

输出为纯文本：标题 / 来源 / 时间 / 链接，便于直接阅读。
"""
import html
import os
import re
import socket
import sys
import urllib.parse
import urllib.request

PROXY = os.getenv("PROXY_URL", "").strip()
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
MAX_NEWS = 6
MAX_WEB = 4
TAG_RE = re.compile(r"<[^>]{1,300}>")
SPACE_RE = re.compile(r"\s+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def build_opener():
    """设置了 PROXY_URL 且端口探通时走代理，否则一律直连（不阻塞、不报错）。"""
    handlers = []
    if PROXY:
        try:
            parsed = urllib.parse.urlsplit(PROXY if "//" in PROXY else "//" + PROXY)
            host = parsed.hostname or ""
            port = parsed.port or 8080
            with socket.create_connection((host, port), timeout=2):
                handlers.append(urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))
        except Exception:
            handlers = []
    opener = urllib.request.build_opener(*handlers)
    opener.addheaders = [("User-Agent", UA),
                         ("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8")]
    return opener


def clean(text):
    text = TAG_RE.sub(" ", text or "")
    text = html.unescape(text)
    return SPACE_RE.sub(" ", text).strip()


def fetch(opener, url, timeout=12):
    with opener.open(url, timeout=timeout) as resp:
        raw = resp.read(800 * 1024)
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def google_news(opener, query):
    """Google News RSS：不受 JS 限制，标题+来源+时间通常是可直接引用的事实。"""
    zh = bool(CJK_RE.search(query))
    loc = {"hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans"} if zh else \
          {"hl": "en-US", "gl": "US", "ceid": "US:en"}
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(dict(q=query, **loc))
    xml = fetch(opener, url)
    out = []
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S)[:MAX_NEWS]:
        title = clean(re.search(r"<title>(.*?)</title>", item, re.S).group(1)) if \
            re.search(r"<title>(.*?)</title>", item, re.S) else ""
        date = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
        src = re.search(r"<source[^>]*>(.*?)</source>", item, re.S)
        link = re.search(r"<link>(.*?)</link>", item, re.S)
        if not title or title.endswith("- Google News"):
            continue
        out.append((title, src.group(1) if src else "",
                    date.group(1) if date else "", link.group(1) if link else ""))
    return out


def bing_web(opener, query):
    url = "https://cn.bing.com/search?" + urllib.parse.urlencode(
        {"q": query, "setlang": "zh-CN", "ensearch": "0"})
    page = fetch(opener, url)
    out = []
    for chunk in page.split('class="b_algo"')[1:]:
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S)
        if not m:
            continue
        snip = re.search(r"<p[^>]*>(.*?)</p>", chunk, re.S)
        out.append((clean(m.group(2)), clean(snip.group(1)) if snip else "",
                    html.unescape(m.group(1))))
        if len(out) >= MAX_WEB:
            break
    return out


def main(argv):
    mode = "both"
    args = [a for a in argv]
    if args and args[0] in ("--news", "--web", "--both"):
        mode = args[0][2:]
        args = args[1:]
    if not args:
        print("用法: python3 dsh_search.py [--news|--web] <查询词>", file=sys.stderr)
        return 2
    query = " ".join(args).strip()
    opener = build_opener()
    news, web = [], []

    if mode in ("news", "both"):
        try:
            news = google_news(opener, query)
        except Exception as exc:                                  # noqa: BLE001
            news = []
            print("[新闻检索失败: %s]" % exc)
        if news:
            print("【新闻报道】")
            for i, (title, src, date, link) in enumerate(news, 1):
                print("%d. %s" % (i, title))
                print("   来源: %s   时间: %s" % (src or "-", date or "-"))
                if mode == "news" and link:
                    print("   链接: %s" % link)
            print()

    if mode in ("web", "both"):
        try:
            web = bing_web(opener, query)
        except Exception as exc:                                  # noqa: BLE001
            web = []
            print("[网页检索失败: %s]" % exc)
        if web:
            print("【网页结果】")
            for i, (title, snip, link) in enumerate(web, 1):
                print("%d. %s\n   URL: %s" % (i, title, link))
                if snip:
                    print("   摘要: %s" % snip[:200])

    if not news and not web:
        print("检索无结果（查询词：%s）" % query)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
