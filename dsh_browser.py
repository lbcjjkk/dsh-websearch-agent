#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用无头浏览器工具：渲染动态网页、滚动加载，返回可见文本与链接。

用法：
    python3 dsh_browser.py "https://example.com" [scroll] [wait_ms]
依赖：playwright（没有安装时返回明确错误，不影响其他工具）。
"""
import os
import re
import sys
import time
from urllib.parse import urljoin

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def browse(url, scroll=2, wait_ms=1500, max_chars=2600):
    url = (url or "").strip()
    if not url.startswith("http"):
        return "错误：url 必须以 http 开头"
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                                       # noqa: BLE001
        return "浏览器工具不可用（未安装 playwright）：%s" % exc
    scroll = max(0, min(int(scroll or 0), 6))
    wait_ms = max(300, min(int(wait_ms or 1500), 5000))
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
            )
            context = browser.new_context(user_agent=UA, locale="zh-CN",
                                          viewport={"width": 1366, "height": 900})
            page = context.new_page()
            page.goto(url, timeout=18000, wait_until="domcontentloaded")
            page.wait_for_timeout(wait_ms)
            for _ in range(scroll):
                page.mouse.wheel(0, 1600)
                page.wait_for_timeout(450)
            title = (page.title() or "").strip()
            final_url = page.url
            text = page.inner_text("body") or ""
            try:
                anchors = page.eval_on_selector_all(
                    "a[href]",
                    "els => els.map(e => [ (e.innerText || '').trim().slice(0,80), e.href ])",
                ) or []
            except Exception:                                      # noqa: BLE001
                anchors = []
            browser.close()
    except Exception as exc:                                       # noqa: BLE001
        return "浏览器打开失败：%s" % str(exc)[:160]
    lines = [ln.strip() for ln in text.replace("\r", "").split("\n")]
    lines = [ln for ln in lines if ln]
    body = re.sub(r"[ \t]+", " ", "\n".join(lines))
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "\n…（正文已截断）"
    seen, links = set(), []
    for label, href in anchors:
        if not href or href.startswith("javascript:") or href.startswith("#"):
            continue
        href = urljoin(final_url, href)
        if href in seen or len(label) < 2:
            continue
        seen.add(href)
        links.append("- %s | %s" % (label[:60], href[:240]))
        if len(links) >= 18:
            break
    head = "【浏览器渲染】标题：%s\nURL：%s\n正文：\n%s" % (title[:120], final_url[:300], body)
    if links:
        head += "\n页面链接：\n" + "\n".join(links)
    return head[:3800]


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    sc = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    wm = int(sys.argv[3]) if len(sys.argv) > 3 else 1500
    print(browse(u, sc, wm))