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
import urllib.request

BASE_URL = (os.environ.get("FIRECRAWL_API_URL") or "https://api.firecrawl.dev").rstrip("/")
KEY_PATHS = ("/root/.firecrawl_key", os.path.expanduser("~/.firecrawl_key"))
BREAKER = "/tmp/dsh_bench_logs/firecrawl_breaker.json"
COOLDOWN = 45.0

_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_TAG_RE = re.compile(r"<[^>]{1,240}>")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_WS_RE = re.compile(r"\s+")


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


def markdown_to_text(markdown):
    """保留段落/表格行结构（focus 需要逐行定位），去掉图片、链接 URL 与装饰符。"""
    md = markdown or ""
    md = re.sub(r"<script[^>]*>.*?</script>", " ", md, flags=re.S | re.I)
    md = re.sub(r"<style[^>]*>.*?</style>", " ", md, flags=re.S | re.I)
    md = md.replace("\r", "")
    lines = []
    for line in md.split("\n"):
        if re.match(r"^\s*```", line):
            continue
        line = _IMG_RE.sub(" ", line)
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
        "formats": ["markdown"],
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
    return markdown_to_text(markdown)