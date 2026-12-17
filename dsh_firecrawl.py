#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Firecrawl 客户端封装：搜索 + 正文提取（Markdown → 纯文本）。

密钥读取顺序：
  1) 环境变量 FIRECRAWL_API_KEY / FIRECRAWL_KEY
  2) ~/.firecrawl_key 或 /root/.firecrawl_key（本地私有文件，不提交到仓库）
也支持 FIRECRAWL_API_URL 指向自建实例。

该模块永不抛异常：失败返回空列表 / 空字符串，让上层自动回退到其他通道。
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = (os.environ.get("FIRECRAWL_API_URL") or "https://api.firecrawl.dev").rstrip("/")
KEY_PATHS = ("/root/.firecrawl_key", os.path.expanduser("~/.firecrawl_key"))
BREAKER = "/tmp/dsh_bench_logs/firecrawl_breaker.json"
COOLDOWN = 45.0

_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_TAG_RE = re.compile(r"<[^>]{1,240}>")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_WS_RE = re.compile(r"\s+")
_JUNK_IMG = ("face.t.sinajs.cn", "smiley", "emoji", "emoticon", "favicon",
             "qrcode", "qr-code", "avatar", "logo.", "/logo", "icon_", "/icon",
             "static/media", "get_app",
             "tvax1.sinaimg", "tvax2.sinaimg", "tvax3.sinaimg", "tvax4.sinaimg")
_IMPORTANT_LINK_WORDS = ("full", "public log", " log", "update", "more", "next",
                         "下一页", "下页", "更多", "完整", "查看全部", "详情",
                         "archive", "source", "原文", "附件", "history", "see all")


def api_key():
    key = (os.environ.get("FIRECRAWL_API_KEY") or os.environ.get("FIRECRAWL_KEY") or "").strip()
    if key:
        return key
    for path in KEY_PATHS:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
            if value:
                return value
        except Exception:                                          # noqa: BLE001
            continue
    return ""


def _on_cooldown():
    try:
        with open(BREAKER, "r", encoding="utf-8") as fh:
            until = float((json.load(fh) or {}).get("until") or 0)
        return time.time() < until
    except Exception:                                              # noqa: BLE001
        return False


def _trip(reason):
    try:
        os.makedirs(os.path.dirname(BREAKER), exist_ok=True)
        with open(BREAKER, "w", encoding="utf-8") as fh:
            json.dump({"until": time.time() + COOLDOWN, "reason": reason}, fh)
    except Exception:                                              # noqa: BLE001
        pass


def _post(path, payload, timeout):
    """POST Firecrawl API；任何错误返回 None，不重试（上层有本地回退）。"""
    if _on_cooldown():
        return None
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "dsh-websearch-agent/1.0",
    }
    key = api_key()
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(BASE_URL + path, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=max(1.5, float(timeout))) as resp:
            raw = resp.read(4 * 1024 * 1024)
        data = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("success") is False:
            return None
        return data
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 402, 403, 429, 432):
            _trip("HTTP %d" % exc.code)
        return None
    except Exception:                                              # noqa: BLE001
        return None


def clean_inline(text, limit=420):
    text = _IMG_RE.sub(" ", text or "")
    text = _LINK_RE.sub(r"\1", text)
    text = _TAG_RE.sub(" ", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _image_marker(alt, src, base_url=""):
    """把 Markdown 图片转成可下载的 [图片] 行；跳过表情、图标、头像等装饰图。"""
    alt = (alt or "").strip()
    src = (src or "").strip()
    if not src or src.startswith("data:"):
        return " "
    if base_url and not re.match(r"^https?://", src, re.I):
        src = urllib.parse.urljoin(base_url, src)
    low = (alt + " " + src).lower()
    if any(bad in low for bad in _JUNK_IMG):
        return " "
    label = alt[:40] if alt and len(alt) <= 40 else "图"
    return " [图片:%s] %s " % (label, src)


def _link_marker(text, href, base_url=""):
    """只保留“完整日志/更多/下一页/原文”等高价值链接的绝对 URL，其余只留锚文本。"""
    text = (text or "").strip()
    href = (href or "").strip()
    if not href or href.startswith("data:"):
        return text
    if base_url and not re.match(r"^https?://", href, re.I):
        href = urllib.parse.urljoin(base_url, href)
    low = (text + " " + href).lower()
    if len(text) <= 60 and any(word in low for word in _IMPORTANT_LINK_WORDS):
        return " [链接:%s] %s " % (text[:50], href)
    return text


def markdown_to_text(markdown, base_url=""):
    """保留段落/表格行结构，保留正文配图的绝对 URL，去掉装饰图片与链接 URL。"""
    md = markdown or ""
    md = re.sub(r"<script[^>]*>.*?</script>", " ", md, flags=re.S | re.I)
    md = re.sub(r"<style[^>]*>.*?</style>", " ", md, flags=re.S | re.I)
    md = md.replace("\r", "")
    lines = []
    for line in md.split("\n"):
        if re.match(r"^\s*```", line):
            continue
        line = _MD_IMG_RE.sub(lambda m: _image_marker(m.group(1), m.group(2), base_url), line)
        line = _MD_LINK_RE.sub(lambda m: _link_marker(m.group(1), m.group(2), base_url), line)
        line = _LINK_RE.sub(r"\1", line)
        line = _TAG_RE.sub(" ", line)
        line = re.sub(r"^\s{0,3}#{1,6}\s*", "", line)
        line = line.replace("**", "").replace("__", "").replace("`", "")
        line = _SPACE_RE.sub(" ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def search(query, limit=5, timeout=6):
    """Firecrawl Search → 统一结果行（channel=firecrawl）。"""
    payload = {"query": query, "limit": max(1, min(int(limit), 8)), "sources": ["web"]}
    data = _post("/v2/search", payload, timeout=timeout)
    if not isinstance(data, dict):
        return []
    web = ((data.get("data") or {}).get("web") or [])
    rows = []
    for item in web:
        title = clean_inline(item.get("title") or "", 120)
        url = (item.get("url") or "").strip()
        if not url.startswith("http") or len(title) < 2:
            continue
        snippet = clean_inline(item.get("description") or item.get("snippet") or "", 520)
        meta = item.get("metadata") or {}
        when = ""
        for key in ("publishedTime", "publishedDate", "date"):
            val = meta.get(key)
            if val:
                when = str(val)[:19].replace("T", " ")
                break
        rows.append({
            "channel": "firecrawl",
            "title": title,
            "url": url,
            "time": when,
            "snippet": snippet if len(snippet) >= 8 else "",
            "source": "firecrawl.dev",
            "fetchable": True,
        })
    return rows


def scrape(url, timeout=10):
    """Firecrawl Scrape → 正文纯文本（仅主内容，自动渲染 JS / 处理反爬）。"""
    if not url:
        return ""
    payload = {
        "url": url,
        "formats": ["markdown", "links"],
        "onlyMainContent": True,
        "blockAds": True,
        "removeBase64Images": True,
        "timeout": int(max(3.0, min(float(timeout), 25.0)) * 1000),
    }
    data = _post("/v2/scrape", payload, timeout=timeout)
    if not isinstance(data, dict):
        return ""
    info = data.get("data") or {}
    markdown = info.get("markdown") or info.get("content") or ""
    text = markdown_to_text(markdown, base_url=url)
    # Firecrawl 的 links 列表没有锚文本，但能兜住 Markdown 被清洗掉的关键链接
    # （例如 Dove 的 updates.php 完整公开日志、列表下一页等）。
    extra = []
    for href in (info.get("links") or []):
        if not isinstance(href, str) or not href.startswith("http") or "#" in href:
            continue
        low = href.lower()
        if any(w in low for w in ("update", "/log", "full", "/list", "page=", "next", "more", "detail", "archive", "history")):
            if href not in text and all(href != e[1] for e in extra):
                extra.append(("页面链接", href))
        if len(extra) >= 12:
            break
    if extra:
        text += "\n" + " ".join("[链接:%s] %s" % (label, href) for label, href in extra)
    return text