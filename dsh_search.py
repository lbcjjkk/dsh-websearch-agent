#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检索工具：多通道并发（Firecrawl / Google News / Bing News / 360 / Wikipedia / DDG Lite / GitHub）。

限时答题场景的取舍：
  * 多通道同时发，谁先回来算谁的，慢通道到点直接丢，不拖整题；
  * 结果按通道轮询混排，避免某个站点刷屏把其他来源全挤出前 5 条；
  * URL 一律还原成真实站点 —— 360 读 data-mdurl，DDG 解 uddg 参数，
    绝不把「/link?url=…」这种跳转串交给模型（模型打不开，还占字符）；
  * 时间只认真解析出来的绝对日期，解析不到就留空 —— 绝不拿「当前时间」冒充发布时间；
  * DDG 遇到 202 或 0 条即熔断 120s：那是被限流了，重试只会把整题拖死。

用法：
    python3 /root/dsh_search.py "查询词"           # 三通道并发
    python3 /root/dsh_search.py --news "查询词"    # 同义写法，留给老调用方
"""
import html
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dsh_firecrawl  # noqa: E402

PROXY = "http://127.0.0.1:7897"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# 超时不再写死在调用点：默认值保留，环境变量可覆盖（调试/评测机不必改代码）。
REQUEST_TIMEOUT = float(os.environ.get("DSH_SEARCH_TIMEOUT") or 6)
TOTAL_DEADLINE = float(os.environ.get("DSH_SEARCH_TOTAL") or 7)
PROXY_PROBE_TIMEOUT = float(os.environ.get("DSH_PROXY_PROBE") or 1.5)
MAX_PER_CHANNEL = int(os.environ.get("DSH_SEARCH_PER_CHANNEL") or 3)
MAX_READ_BYTES = 400 * 1024

# DDG 熔断状态写文件而不是进程内变量：每道题都是新进程，120s 必须跨题生效。
DDG_BREAKER = "/tmp/dsh_bench_logs/ddg_breaker.json"
DDG_COOLDOWN = 120.0
# 这些域名出现即「不是搜索结果」：360 的导航、视频站、必应入口，以及它自己的跳转串。
NOISE_HOSTS = ("hao.360.com", "360kan.com", "bing.com", "so.com/link")

TAG_RE = re.compile(r"<[^>]{1,300}>")
SPACE_RE = re.compile(r"\s+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 只认「2026-12-10 / 2026年12月10日」这种绝对日期；「3 小时前」一律算解析不出来。
DATE_RE = re.compile(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})")
CLOCK_RE = re.compile(r"(\d{1,2}):(\d{2})")
# Google News 的 pubDate 是 RFC 822（Thu, 10 Dec 2026 08:30:00 GMT）。
RFC_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})\s+(\d{2}):(\d{2})")
MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
          "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}


def build_opener(route="auto"):
    """能走代理就走代理，代理不通立刻退回直连（探测本身也不许拖时间）。

    route="proxy" 表示只走代理、绝不退回直连：DDG 的两种失败必须分清——
    直连没路由是 000（假阴性，白等一次超时），代理被反爬拦是 202（真结论，
    交给熔断器记住）。混着走只会让 000 把 202 盖掉，永远学不到教训。
    """
    handlers = []
    if route == "proxy":
        handlers.append(urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))
    elif route == "direct":
        handlers.append(urllib.request.ProxyHandler({}))      # 显式禁用环境变量里的代理
    elif route == "auto":
        try:
            host, port = PROXY.split("//", 1)[1].split(":")
            s = socket.create_connection((host, int(port)), timeout=PROXY_PROBE_TIMEOUT)
            s.close()
            handlers.append(urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))
        except Exception:
            pass
    opener = urllib.request.build_opener(*handlers)
    opener.addheaders = [("User-Agent", UA),
                         ("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8")]
    return opener


def clean(text):
    text = TAG_RE.sub(" ", text or "")
    text = html.unescape(text)
    return SPACE_RE.sub(" ", text).strip()


def fetch(opener, url, timeout=None, headers=None):
    """单次 GET：返回 (状态码, 文本)。网络错误记 0，由调用方决定要不要熔断。"""
    budget = min(timeout if timeout is not None else REQUEST_TIMEOUT, REQUEST_TIMEOUT)
    if budget <= 0.3:
        return 0, ""
    try:
        def _open():
            if headers:
                req = urllib.request.Request(url, headers=headers)
                return opener.open(req, timeout=budget)
            return opener.open(url, timeout=budget)
        with _open() as resp:
            raw = resp.read(MAX_READ_BYTES)
            status = resp.getcode()
    except urllib.error.HTTPError as exc:
        return exc.code, ""                     # 403/429 这类，正文没用，别浪费解析
    except Exception:                           # noqa: BLE001
        return 0, ""
    for enc in ("utf-8", "gb18030"):
        try:
            return status, raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return status, raw.decode("utf-8", "replace")


def parse_time(text):
    """从一段文本里抠绝对日期，抠不到返回空串（禁止用当前时间兜底）。"""
    match = DATE_RE.search(text or "")
    if not match:
        return ""
    year, month, day = (int(g) for g in match.groups())
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return ""
    out = "%04d-%02d-%02d" % (year, month, day)
    clock = CLOCK_RE.search((text or "")[match.end():match.end() + 16])
    if clock and int(clock.group(1)) < 24 and int(clock.group(2)) < 60:
        out += " %02d:%s" % (int(clock.group(1)), clock.group(2))
    return out


def rfc822_time(raw):
    """Google News 的 pubDate → YYYY-MM-DD HH:MM（GMT）；解析失败留空。"""
    match = RFC_RE.search(raw or "")
    if not match:
        return ""
    day, mon, year, hour, minute = match.groups()
    month = MONTHS.get(mon.lower())
    if not month:
        return ""
    return "%s-%02d-%02d %s:%s" % (year, month, int(day), hour, minute)


def unwrap_ddg(href):
    """DDG 的结果链接是 //duckduckgo.com/l/?uddg=<编码后的真实地址>，取出真实地址。"""
    href = html.unescape(href or "")
    if "uddg=" not in href:
        return href
    try:
        query = urllib.parse.urlsplit(href if "//" in href else "//" + href).query
        target = (urllib.parse.parse_qs(query).get("uddg") or [""])[0]
        return urllib.parse.unquote(target) or href
    except Exception:                                              # noqa: BLE001
        return href


def breaker_state():
    try:
        with open(DDG_BREAKER, "r", encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:                                              # noqa: BLE001
        return {}


def on_cooldown(name):
    """还在熔断窗口里就整条通道跳过：不重试、不白等 6 秒。"""
    return time.time() < float(breaker_state().get(name) or 0)


def trip(name, reason):
    """记一次熔断：DDG_COOLDOWN 秒内不再碰这个通道。"""
    state = breaker_state()
    state[name] = time.time() + DDG_COOLDOWN
    try:
        os.makedirs(os.path.dirname(DDG_BREAKER), exist_ok=True)
        with open(DDG_BREAKER, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except Exception:                                              # noqa: BLE001
        pass
    print("[通道熔断] %s：%s（%ds 内不再尝试）"
          % (name, reason, int(DDG_COOLDOWN)), file=sys.stderr)


def tavily_key():
    key = (os.environ.get("TAVILY_API_KEY") or os.environ.get("TAVILY_KEY") or "").strip()
    if key:
        return key
    for path in ("/root/.tavily_key", os.path.expanduser("~/.tavily_key")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
            if value:
                return value
        except Exception:                                          # noqa: BLE001
            continue
    return ""


def firecrawl_search(opener, query, timeout):
    """Firecrawl 搜索主力通道：结果质量高、带真实链接与摘要，失败自动让位给其他通道。"""
    rows = dsh_firecrawl.search(query, limit=MAX_PER_CHANNEL + 2, timeout=timeout)
    for row in rows:
        row["title"] = clean(row.get("title") or "")
        row["snippet"] = clean(row.get("snippet") or "")
        row["time"] = parse_time(row.get("time") or "") or row.get("time") or ""
    return [row for row in rows if row.get("url") and len(row.get("title") or "") >= 2]


def tavily_search(opener, query, timeout):
    """Tavily 搜索：稳定返回相关网页与摘要，走 JSON API；无 key 时跳过。"""
    key = tavily_key()
    if not key:
        return []
    payload = json.dumps({
        "api_key": key,
        "query": query,
        "search_depth": "basic",
        "max_results": MAX_PER_CHANNEL + 3,
        "include_answer": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request("https://api.tavily.com/search", data=payload,
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": UA},
                                 method="POST")
    try:
        with opener.open(req, timeout=max(1.5, float(timeout))) as resp:
            data = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8", "replace"))
    except Exception:                                              # noqa: BLE001
        return []
    out = []
    for item in (data.get("results") or []):
        url = (item.get("url") or "").strip()
        title = clean(item.get("title") or "")
        content = clean(item.get("content") or "")
        if not url.startswith("http") or len(title) < 2:
            continue
        out.append({
            "channel": "tavily",
            "title": title,
            "url": url,
            "time": parse_time(content or "") or "",
            "snippet": content[:520],
            "source": "tavily.com",
            "fetchable": True,
        })
    return out


def google_news(opener, query, timeout):
    """Google News RSS：按查询语言切换区域，中英文时事都能拿到最新标题。"""
    if CJK_RE.search(query):
        loc = {"hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans"}
    else:
        loc = {"hl": "en-US", "gl": "US", "ceid": "US:en"}
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(dict(q=query, **loc))
    status, xml = fetch(opener, url, timeout)
    if status != 200 or not xml:
        return []
    out = []
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S)[:MAX_PER_CHANNEL]:
        title = re.search(r"<title>(.*?)</title>", item, re.S)
        date = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
        source = re.search(r'<source url="([^"]+)"', item)
        title = clean(title.group(1)) if title else ""
        if not title or title.endswith("- Google News"):
            continue
        # 文章链接是 news.google.com 的跳转串，模型打不开；真实站点取 <source url=…>。
        # fetchable=False：这个 URL 只作展示，正文一律改用标题去 360 二次检索，
        # 否则 C 块会去抓 theguardian.com 首页，白烧 3 秒换回一堆导航栏。
        out.append({"channel": "google-news",
                    "title": title,
                    "url": html.unescape(source.group(1)) if source else "",
                    "time": rfc822_time(date.group(1) if date else ""),
                    "source": "news.google.com",
                    "fetchable": False})
    return out


def is_real_result(url, title):
    """剔掉导航/站内跳转：标题太短、或落回 360 自家域名的不算搜索结果。"""
    if len(title) < 6:
        return False
    low = (url or "").lower()
    return not any(bad in low for bad in NOISE_HOSTS)


def news360(opener, query, timeout):
    """360 搜索（中文题主力通道）：新闻条目混在综合结果里，地址藏在 data-mdurl。

    原计划用 news.so.com/ns 的新闻列表，但那个端点在本机返回的是 JS 骨架屏，
    静态 HTML 里一条结果都没有（data-mdurl 只有右侧导航那一个），已合并到
    www.so.com/s —— 同一批新闻条目，服务端渲染，日期就贴在标题后面。
    href 全是 /link?m=… 跳转串，真实站点只在 data-mdurl 里，不能拿 href 交差。
    www.so.com 被验证码拦截时，自动改走移动端 m.so.com（结构不同，另写解析）。
    """
    if not CJK_RE.search(query):
        return []
    url = "https://www.so.com/s?" + urllib.parse.urlencode({"q": query, "ie": "utf-8"})
    status, page = fetch(opener, url, timeout)
    out = []
    if status == 200 and page and "访问异常页面" not in page and "验证码" not in page[:3000]:
        for match in re.finditer(r'<a[^>]+data-mdurl="([^"]+)"[^>]*>(.*?)</a>', page, re.S):
            if len(out) >= MAX_PER_CHANNEL:
                break
            real = html.unescape(match.group(1))
            title = clean(match.group(2))
            if not is_real_result(real, title):
                continue
            # 发布时间就贴在标题后面一小段里（res-desc 的 gray 前缀）；抠不到留空。
            tail = page[match.end():match.end() + 260]
            out.append({"channel": "360-web",
                        "title": title,
                        "url": real,
                        "time": parse_time(tail),
                        "source": "so.com",
                        "fetchable": True})
    if out:
        return out
    return m_news360(opener, query, max(1.5, timeout))


def m_news360(opener, query, timeout):
    """360 移动端结果页 m.so.com：每张结果卡带 data-pcurl 真地址 + 标题 + 摘要。"""
    url = "https://m.so.com/s?" + urllib.parse.urlencode({"q": query})
    status, page = fetch(opener, url, timeout)
    if status != 200 or not page or "访问异常页面" in page[:3000]:
        return []
    starts = [m.start() for m in re.finditer(r'<div[^>]+class="[^"]*\bg-card\b[^"]*res-list', page)]
    out = []
    for i, pos in enumerate(starts):
        if len(out) >= MAX_PER_CHANNEL:
            break
        block = page[pos:starts[i + 1] if i + 1 < len(starts) else pos + 6000]
        um = re.search(r'data-pcurl="([^"]+)"', block)
        tm = re.search(r'<h3[^>]*class="[^"]*res-title[^"]*"[^>]*>(.*?)</h3>', block, re.S)
        if not um or not tm:
            continue
        real = html.unescape(um.group(1)).strip()
        title = clean(tm.group(1))
        if not real.startswith("http") or len(title) < 4:
            continue
        sm = re.search(r'<p[^>]*class="[^"]*\bsummary\b[^"]*"[^>]*>(.*?)</p>', block, re.S)
        snippet = clean(html.unescape(sm.group(1))) if sm else ""
        timem = re.search(r"<time[^>]*>(.*?)</time>", block, re.S)
        out.append({"channel": "360-web",
                    "title": title,
                    "url": real,
                    "time": parse_time((timem.group(1) if timem else "") + " "),
                    "snippet": snippet if len(snippet) >= 8 else "",
                    "source": "m.so.com",
                    "fetchable": True})
    return out


def ddg_html(opener, query, timeout):
    """DuckDuckGo Lite：不限语言，带真实站点链接和摘要。202 或 0 条即熔断 120s。"""
    if on_cooldown("ddg"):
        return []
    url = "https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode({"q": query})
    status, page = fetch(opener, url, timeout, headers={
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml",
        "Referer": "https://lite.duckduckgo.com/",
    })
    if status in (202, 403, 429):
        trip("ddg", "HTTP %d 限流" % status)
        return []
    out = []
    if status == 200 and page:
        anchors = list(re.finditer(
            r'<a\b([^>]*class=["\']result-link["\'][^>]*)>(.*?)</a>', page, re.S | re.I))
        for idx, match in enumerate(anchors):
            if len(out) >= MAX_PER_CHANNEL:
                break
            attrs, inner = match.group(1), match.group(2)
            href_m = re.search(r'href=["\']([^"\']+)["\']', attrs, re.I)
            if not href_m:
                continue
            title = clean(inner)
            if len(title) < 4:
                continue
            real = html.unescape(href_m.group(1))
            real = unwrap_ddg(real)
            if real.startswith("//"):
                real = "https:" + real
            next_pos = anchors[idx + 1].start() if idx + 1 < len(anchors) else match.end() + 2500
            snippet = ""
            sm = re.search(r'<td[^>]*class=["\']result-snippet["\'][^>]*>(.*?)</td>',
                           page[match.end():next_pos], re.S | re.I)
            if sm:
                snippet = clean(sm.group(1))
            out.append({"channel": "ddg",
                        "title": title,
                        "url": real,
                        "time": "",            # Lite 版没有发布时间，不猜
                        "snippet": snippet if len(snippet) >= 8 else "",
                        "source": "duckduckgo.com",
                        "fetchable": real.startswith("http")})
    return out


def bing_news(opener, query, timeout):
    """Bing 资讯 RSS：中英文都出结果，description 就是摘要，链接里带着真实文章地址。

    英文题只有 Google News 时常常只拿到 3 条干标题（没有摘要、链接还是跳转串），
    正文抓不到、日期也无从谈起；Bing 资讯补上这条「带摘要 + 真地址」的通道。
    """
    url = "https://www.bing.com/news/search?" + urllib.parse.urlencode(
        {"q": query, "format": "RSS"})
    status, page = fetch(opener, url, timeout)
    if status != 200 or not page:
        return []
    out = []
    cap = MAX_PER_CHANNEL + 3
    for item in re.findall(r"<item>(.*?)</item>", page, re.S):
        if len(out) >= cap:
            break
        title = re.search(r"<title>(.*?)</title>", item, re.S)
        link = re.search(r"<link>(.*?)</link>", item, re.S)
        desc = re.search(r"<description>(.*?)</description>", item, re.S)
        date = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
        title = clean(title.group(1)) if title else ""
        if not title:
            continue
        real = html.unescape(link.group(1)) if link else ""
        # apiclick 跳转串里 url= 参数才是真文章地址；解开后直接可抓。
        target = urllib.parse.parse_qs(urllib.parse.urlparse(real).query).get("url") or []
        if target:
            real = target[0]
        snippet = clean(html.unescape(desc.group(1))) if desc else ""
        if len(snippet) < 8:
            snippet = ""
        out.append({"channel": "bing-news",
                    "title": title,
                    "url": real,
                    "time": rfc822_time(date.group(1) if date else ""),
                    "snippet": snippet,
                    "source": "bing.com/news",
                    "fetchable": bool(real.startswith("http"))})
    return out


def wiki_search(opener, query, timeout):
    """维基百科搜索 API：人物/奖项/历史/地理类事实的高信噪比线索。"""
    lang = "zh" if CJK_RE.search(query) else "en"
    url = "https://%s.wikipedia.org/w/api.php?" % lang + urllib.parse.urlencode(
        {"action": "query", "list": "search", "srsearch": query,
         "srlimit": MAX_PER_CHANNEL, "format": "json"})
    status, body = fetch(opener, url, timeout, headers={
        "User-Agent": "Mozilla/5.0",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    if status != 200 or not body:
        return []
    try:
        data = json.loads(body)
    except Exception:                                              # noqa: BLE001
        return []
    out = []
    raw_terms = [t.strip().lower() for t in re.split(r"[\s,，、]+", query) if len(t.strip()) >= 2]
    stop = {"提出者", "谁提出", "最早", "起源", "来源", "出处", "创始人",
            "发明者", "什么", "怎么", "意思", "是谁", "哪位", "谁说的"}
    terms = [t for t in raw_terms if t not in stop]
    for item in (data.get("query") or {}).get("search") or []:
        title = str(item.get("title") or "").strip()
        if len(title) < 2:
            continue
        snippet = clean(item.get("snippet") or "")
        # 维基全文检索对中文复合查询会召回无关条目；多词查询至少命中一个核心词才保留。
        if len(raw_terms) >= 2 and terms:
            blob = (title + " " + snippet).lower()
            if not any(t in blob for t in terms):
                continue
        out.append({"channel": "wiki",
                    "title": "%s - 维基百科" % title,
                    "url": "https://%s.wikipedia.org/wiki/%s"
                           % (lang, urllib.parse.quote(title.replace(" ", "_"))),
                    "time": "",
                    "snippet": snippet,
                    "source": "%s.wikipedia.org" % lang,
                    "fetchable": True})
    return out


GH_QUOTA = "/tmp/dsh_bench_logs/github_quota.json"
GH_PER_MINUTE = int(os.environ.get("DSH_GITHUB_PER_MIN") or 8)


def _gh_allow():
    """GitHub 匿名搜索限流 10 次/分钟；跨进程用文件记录最近 60s 的调用次数。"""
    now = time.time()
    try:
        with open(GH_QUOTA, "r") as fh:
            stamps = json.load(fh)
        stamps = [float(t) for t in stamps if now - float(t) < 60]
    except Exception:                                              # noqa: BLE001
        stamps = []
    if len(stamps) >= GH_PER_MINUTE:
        return False
    stamps.append(now)
    try:
        os.makedirs(os.path.dirname(GH_QUOTA), exist_ok=True)
        with open(GH_QUOTA, "w") as fh:
            json.dump(stamps, fh)
    except Exception:                                              # noqa: BLE001
        pass
    return True


def _github_web(opener, query, timeout):
    """GitHub 网页版仓库搜索（不占 API 配额）：解析页面内嵌的 react-app JSON。"""
    url = "https://github.com/search?" + urllib.parse.urlencode(
        {"q": query, "type": "repositories"})
    req = urllib.request.Request(url, headers={
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        "Accept-Encoding": "identity",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    try:
        with opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return []
            page = resp.read().decode("utf-8", "replace")
    except Exception:                                              # noqa: BLE001
        return []
    m = re.search(r'<script[^>]*data-target="react-app\.embeddedData"[^>]*>(.*?)</script>',
                  page, re.S)
    if not m:
        return []
    try:
        results = json.loads(m.group(1)).get("payload", {}).get("blackbirdSearchRoute", {}).get("results", [])
    except Exception:                                              # noqa: BLE001
        return []
    rows = []
    for item in results[:MAX_PER_CHANNEL]:
        full = (item.get("hl_name") or "").strip()
        desc = re.sub(r"<[^>]+>", "", item.get("hl_trunc_description") or "")
        desc = clean(html.unescape(desc))
        if not full or len(desc) < 4:
            continue
        rows.append({"channel": "github",
                     "title": "%s：%s" % (full, desc),
                     "url": "https://github.com/" + full,
                     "time": "",
                     "snippet": desc,
                     "source": "github.com",
                     "fetchable": True})
    return rows


def github_search(opener, query, timeout):
    """GitHub 仓库检索：技术/数据集类长尾事实常出现在 README/描述里。

    GitHub 搜索会把查询词全部当作必含词，加一个修饰词就可能 0 条；
    所以 0 条时用「前 2 个词」放宽重试一次。
    """
    if not CJK_RE.search(query):
        return []

    def _query(q):
        if not _gh_allow():
            return []
        url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
            {"q": q, "per_page": MAX_PER_CHANNEL})
        status, body = fetch(opener, url, timeout)
        if status != 200 or not body:
            return []
        try:
            data = json.loads(body)
        except Exception:                                          # noqa: BLE001
            return []
        # GitHub 的模糊匹配会召回毫不相关的仓库：只保留标题/描述里真的出现了查询词的。
        terms = [t.strip().lower() for t in re.split(r"[\s,，]+", q) if len(t.strip()) >= 2]
        if not terms:
            terms = [q.strip().lower()]
        rows = []
        for item in (data.get("items") or [])[:MAX_PER_CHANNEL]:
            full = (item.get("full_name") or "").strip()
            desc = clean(item.get("description") or "")
            title = "%s：%s" % (full, desc) if desc else full
            if not item.get("html_url") or len(title) < 6:
                continue
            blob = (title or "").lower()
            if not any(t in blob for t in terms):
                continue
            rows.append({"channel": "github",
                         "title": title,
                         "url": item.get("html_url"),
                         "time": "",                 # 不参与时间排序，避免挤掉带日期的新闻
                         "snippet": desc,
                         "source": "api.github.com",
                         "fetchable": True})
        return rows

    rows = _query(query)
    if not rows:
        terms = query.split()
        if len(terms) > 2:
            rows = _query(" ".join(terms[:2]))
    if not rows:
        rows = _github_web(opener, query, timeout)
        if not rows and len(query.split()) > 2:
            rows = _github_web(opener, " ".join(query.split()[:2]), timeout)
    return rows


# 通道 → (处理函数, 线路)。
# DDG 固定走代理：本机直连 000、代理才 202；360 固定走直连：代理 IP 被反爬拦成 302。
CHANNELS = (("tavily", tavily_search, "auto"),
            ("firecrawl", firecrawl_search, "auto"),
            ("google-news", google_news, "auto"),
            ("bing-news", bing_news, "auto"),
            ("360-web", news360, "direct"),
            ("wiki", wiki_search, "auto"),
            ("ddg", ddg_html, "proxy"),
            ("github", github_search, "auto"))

# 展示时的通道优先级：Tavily/Firecrawl 综合网页 > 中文网页 > 新闻 > 百科 > 技术。
CHANNEL_RANK = ("tavily", "firecrawl", "360-web", "ddg", "bing-news", "google-news",
                "wiki", "github")


def run_channels(opener, query):
    """三通道并发：每个通道拿一份自己的超时，慢的那个到点就被丢下。"""
    started = time.time()
    results, threads = {}, []
    for name, func, route in CHANNELS:
        def work(channel=name, handler=func, channel_route=route):
            left = TOTAL_DEADLINE - (time.time() - started)
            if left <= 0.5:
                results[channel] = []
                return
            # 只走代理的通道自己建 opener，绝不退回直连（否则 000 会盖掉 202）。
            channel_opener = opener if channel_route == "auto" else build_opener(route=channel_route)
            results[channel] = handler(channel_opener, query, min(REQUEST_TIMEOUT, left))
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        threads.append(thread)
    cutoff = started + TOTAL_DEADLINE
    for thread in threads:
        thread.join(max(0.0, cutoff - time.time()))
    rows = []
    for name, _handler, _route in CHANNELS:
        rows.extend(results.get(name) or [])
    return rows


def run_aux(opener, query, budget=2.5):
    """来源类问题的轻量补充检索：只用新闻/网页通道，不占 Firecrawl 配额。"""
    wanted = ("bing-news", "360-web", "ddg")
    results, threads = {}, []
    started = time.time()
    for name, func, route in CHANNELS:
        if name not in wanted:
            continue
        def work(channel=name, handler=func, channel_route=route):
            channel_opener = opener if channel_route == "auto" else build_opener(route=channel_route)
            results[channel] = handler(channel_opener, query, min(3.0, budget))
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        threads.append(thread)
    cutoff = started + budget
    for thread in threads:
        thread.join(max(0.0, cutoff - time.time()))
    rows = []
    for name in wanted:
        rows.extend(results.get(name) or [])
    return rows


def dedup(rows):
    """去重后混排：Firecrawl 前两条优先，其余按通道轮询，避免单站刷屏。"""
    seen, buckets = set(), {}
    for row in rows:
        key = (row.get("url") or row.get("title") or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        buckets.setdefault(row.get("channel") or "other", []).append(row)
    channels = [c for c in CHANNEL_RANK if c in buckets]
    channels += [c for c in buckets if c not in channels]
    out, used = [], {}
    # Firecrawl 是主力网页检索：先保留前两条最相关结果。
    fc = buckets.get("firecrawl", [])
    if fc:
        out.extend(fc[:2])
        used["firecrawl"] = len(fc[:2])
    # 其余来源（先不含已预取的 Firecrawl）轮询，保证多来源覆盖。
    others = [c for c in channels if c != "firecrawl"]
    depth = 0
    while any(len(buckets[c]) > depth for c in others):
        for c in others:
            if len(buckets[c]) > depth:
                out.append(buckets[c][depth])
        depth += 1
    # 其他来源不够 5 条时，再用 Firecrawl 剩余结果补齐。
    if fc:
        idx = used.get("firecrawl", 0)
        while idx < len(fc) and len(out) < 8:
            out.append(fc[idx])
            idx += 1
    return out


def main(argv):
    args = list(argv)
    if args and args[0] in ("--news", "--web", "--both"):
        if args[0] != "--news":
            print("[提示] %s 已下线，统一走三通道并发。" % args[0], file=sys.stderr)
        args = args[1:]
    if not args:
        print("用法: python3 /root/dsh_search.py [--news] <查询词>", file=sys.stderr)
        return 2
    query = " ".join(args).strip()
    opener = build_opener()
    rows = dedup(run_channels(opener, query))
    if not rows:
        print("检索无结果（查询词：%s）" % query)
        return 0
    print("【检索结果】%s" % query)
    for i, row in enumerate(rows, 1):
        print("%d. %s" % (i, row["title"]))
        print("   channel: %s   time: %s   fetchable: %s   url: %s"
              % (row["channel"], row["time"] or "-",
                 "yes" if row.get("fetchable") else "no", row["url"] or "-"))
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
