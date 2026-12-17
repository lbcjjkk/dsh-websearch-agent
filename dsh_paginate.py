#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""列表/分页批量抓取：一次抓多页并抽取日期条目，用于“某栏目某时间段有多少条”类统计。

用法：
    python3 dsh_paginate.py <起始URL> [页数，默认6] [focus关键词]

策略：
  1) URL 带 list32.htm / page=3 等页码：直接并行抓取相邻页；
  2) 否则从起始页沿“下一页/next”链接顺序翻页。
每页优先从 <li> 列表项解析「标题 + 日期」，只输出命中年份/关键词的条目。
"""
import html
import os
import re
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dsh_fetch  # noqa: E402

DATE_RE = re.compile(r"20\d{2}[-/年.]\d{1,2}[-/月.]\d{1,2}日?")
TAG_RE = re.compile(r"<[^>]+>")
MAX_OUTPUT = 3600
NEXT_WORDS = ("下一页", "下页", "next", "next page", ">", "›")


def _date_match(blob, date, focus_terms):
    """支持 focus 传年月（2024-08 2024-09）或完整起止日期（2024-08-01 2024-09-30）。"""
    full = []
    loose = []
    for t in focus_terms:
        m = re.match(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", t)
        if m:
            full.append("%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3))))
        else:
            loose.append(t)
    dm = re.match(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", date)
    norm_date = ("%04d-%02d-%02d" % (int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))) if dm else ""
    if full and norm_date:
        lo, hi = min(full), max(full)
        if lo <= norm_date <= hi:
            return True
    if loose:
        low = (blob + " " + date).lower()
        if any(t in low for t in loose):
            return True
    return not full and not loose


def _pattern_urls(url, pages):
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    for key in list(query.keys()):
        if key.lower() in ("page", "p", "pn", "pageno", "page_no", "pagenum", "pagenumber") and query[key]:
            val = query[key][0]
            if val.isdigit():
                start = int(val)
                out = []
                for i in range(pages):
                    q2 = dict(query)
                    q2[key] = [str(start + i)]
                    out.append(urllib.parse.urlunsplit((
                        parsed.scheme, parsed.netloc, parsed.path,
                        urllib.parse.urlencode(q2, doseq=True), parsed.fragment)))
                return out
    m = re.search(r"(list[_-]?)(\d+)(\.(?:htm|html|psp|aspx|jsp|shtml))$", parsed.path, re.I)
    if m:
        num = int(m.group(2))
        ext = m.group(3) or ".htm"
        base = parsed.path[:m.start(2)]
        out = []
        for i in range(pages):
            path = "%s%d%s" % (base, num + i, ext)
            out.append(urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path,
                                               parsed.query, parsed.fragment)))
        return out
    return []


def _fetch_page(url, timeout=6.0):
    try:
        status, final, ctype, raw, err = dsh_fetch.fetch_any(url, timeout=timeout)
    except Exception as exc:                                       # noqa: BLE001
        return url, 0, "", "", str(exc), ""
    if status != 200 or not raw:
        return url, status or 0, "", final, err, ""
    if "pdf" in (ctype or "").lower():
        return url, status, "", final, "PDF not supported", ""
    page = dsh_fetch.decode(raw, ctype)
    text = dsh_fetch.to_text(page)
    return url, status, text, final, err, page


def _next_link(page, base_url):
    images, links = dsh_fetch.extract_media(page, base_url)
    for text, href in links:
        low = text.strip().lower()
        if any(low == w or low.startswith(w) for w in NEXT_WORDS):
            return href
    return ""


def _clean_title(value):
    value = TAG_RE.sub(" ", value or "")
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip(" -|·\t\n")


def _link_hints(page, base_url, focus_terms, limit=3):
    """给命中的焦点词找详情页链接（如月报列表里的「9月互动榜单」详情页）。"""
    if not page or not focus_terms:
        return []
    try:
        _imgs, links = dsh_fetch.extract_media(page, base_url)
    except Exception:                                              # noqa: BLE001
        return []
    scored = []
    for idx, (text, href) in enumerate(links):
        blob = (text + " " + href).lower()
        score = sum(1 for t in focus_terms if t in blob)
        if score > 0:
            scored.append((-score, idx, text, href))
    scored.sort(key=lambda x: (x[0], x[1]))
    out, seen = [], set()
    for _sc, _idx, text, href in scored:
        if href in seen:
            continue
        seen.add(href)
        # 截取命中焦点词附近的锚文本
        shown = text[:50]
        for t in focus_terms:
            pos = text.lower().find(t)
            if pos >= 0:
                shown = text[max(0, pos - 18):pos + 32].strip()
                break
        out.append("%s -> %s" % (shown, href))
        if len(out) >= limit:
            break
    return out


def _entries(text, focus_terms, page=""):
    """优先解析 <li> 条目（标题+日期），回退到正文中日期前 70 字。"""
    entries, seen = [], set()
    for li in re.findall(r"<li\b[^>]*>(.*?)</li>", page or "", flags=re.S | re.I):
        dm = DATE_RE.search(li)
        if not dm:
            continue
        date = dm.group(0)
        title = ""
        tm = re.search(r"\btitle\s*=\s*([\"'])(.*?)\1", li, flags=re.S | re.I)
        if tm:
            title = _clean_title(tm.group(2))
        if not title:
            am = re.search(r"<a\b[^>]*>(.*?)</a>", li, flags=re.S | re.I)
            title = _clean_title(am.group(1) if am else li[:dm.start()])
        title = title[:90]
        key = (title[-40:], date)
        if key in seen:
            continue
        seen.add(key)
        if focus_terms and not _date_match(title, date, focus_terms):
            continue
        entries.append(("%s  %s" % (title, date)).strip())
    if not entries:
        flat = re.sub(r"\s+", " ", text or "")
        for m in DATE_RE.finditer(flat):
            date = m.group(0)
            before = flat[max(0, m.start() - 90):m.start()].strip(" -|·\n\t")
            before = re.sub(r"^(?:[-–—|·]\s*)+", "", before)[-70:].strip()
            key = (before[-35:], date)
            if key in seen:
                continue
            seen.add(key)
            if focus_terms and not _date_match(before, date, focus_terms):
                continue
            entries.append(("%s  %s" % (before, date)).strip())
    if not entries and not focus_terms:
        entries.append(re.sub(r"\s+", " ", text or "")[:300])
    return entries[:16]


def main(argv):
    if len(argv) < 1:
        print("用法: python3 dsh_paginate.py <URL> [页数] [focus]", file=sys.stderr)
        return 2
    url = argv[0]
    pages = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 9
    pages = max(2, min(pages, 12))
    focus = argv[2] if len(argv) > 2 else ""
    terms = [t.strip().lower() for t in re.split(r"[\s,，、]+", focus) if t.strip()]

    # 先抓起始页，判断能否按 URL 规则并行扩展。
    _u0, status, first_text, final_url, err, first_page = _fetch_page(url, timeout=7.0)
    if status != 200 or not first_text:
        print("分页抓取失败：HTTP %s %s" % (status or "无响应", err or final_url))
        return 1
    outputs = [(url, first_text, first_page)]
    urls = _pattern_urls(final_url or url, pages)
    if len(urls) >= 2:
        rest = urls[1:]
        with ThreadPoolExecutor(max_workers=min(6, len(rest))) as pool:
            results = list(pool.map(lambda u: _fetch_page(u, timeout=7.0), rest))
        for u, st, text, fu, er, pg in results:
            if st == 200 and text:
                outputs.append((u, text, pg))
    else:
        cur_url = final_url or url
        cur_page = first_page
        for _ in range(pages - 1):
            nxt = _next_link(cur_page, cur_url)
            if not nxt or any(o[0] == nxt for o in outputs):
                break
            u, st, text, fu, er, pg = _fetch_page(nxt, timeout=6.0)
            if st == 200 and text:
                outputs.append((u, text, pg))
                cur_url = fu or nxt
                cur_page = pg
            else:
                break

    parsed = []
    for idx, (page_url, text, page) in enumerate(outputs, 1):
        parsed.append((idx, page_url, page, _entries(text, terms, page)))
    in_range = sum(len(entries) for _i, _u, _p, entries in parsed)
    prefix = ""
    if terms:
        prefix = "【区间内共 %d 条，来自 %d 页】\n" % (in_range, len(parsed))
    printed, total = [], len(prefix)
    for idx, page_url, page, entries in parsed:
        if terms and not entries:
            block = ["--- 第%d页 无区间内条目 ---" % idx]
        else:
            block = ["--- 第%d页 %s ---" % (idx, page_url)]
            block.extend("- " + e for e in entries)
        hints = _link_hints(page, page_url, terms) if terms else []
        if hints:
            block.append("  详情链接：" + " ; ".join(hints))
        chunk = "\n".join(block)
        if total + len(chunk) > MAX_OUTPUT:
            break
        printed.append(chunk)
        total += len(chunk) + 1
    print(prefix + "\n".join(printed))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))