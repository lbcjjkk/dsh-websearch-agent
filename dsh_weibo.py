#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微博站内搜索：访客 Cookie + /ajax/statuses/search，返回可抓取的详情页链接。

很多榜单/抽奖/互动榜只发在微博里，普通搜索引擎不一定收录；这里直接用微博
自己的搜索接口，结果里带 mid，之后用 web_fetch 打开 weibo.com/2/detail/{mid}
即可读到正文和配图（web_fetch 会自动 OCR 榜单图）。

用法：
    python3 dsh_weibo.py "比乐 9月互动榜单" [focus]
"""
import html
import http.cookiejar
import json
import os
import random
import re
import sys
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TAG_RE = re.compile(r"<[^>]{1,200}>")
SPACE_RE = re.compile(r"\s+")
DATE_RE = re.compile(r"([A-Z][a-z]{2}) ([A-Z][a-z]{2}) (\d{1,2}) (\d{2}):(\d{2}):(\d{2}) ([+-]\d{4}) (\d{4})")
MONTHS = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
          "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}


def build_opener():
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [("User-Agent", UA), ("Accept-Language", "zh-CN,zh;q=0.9")]
    return opener, jar


def bootstrap_visitor(opener, uid=""):
    """获取微博访客 Cookie（SUB/SUBP）及 XSRF-TOKEN；失败时静默返回。"""
    try:
        fp = {"os": "1", "browser": "Chrome131,0,0,0", "fonts": "undefined",
              "screenInfo": "1920*1080*24", "plugins": ""}
        data = urllib.parse.urlencode({
            "cb": "gen_callback",
            "fp": json.dumps(fp, separators=(",", ":")),
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://passport.weibo.com/visitor/genvisitor", data=data,
            headers={"Referer": "https://passport.weibo.com/visitor/visitor"})
        txt = opener.open(req, timeout=5).read().decode("utf-8", "replace")
        m = re.search(r'"tid":"([^"]+)"', txt)
        if not m:
            return
        params = {"a": "incarnate", "t": m.group(1), "w": "2", "c": "095",
                  "gc": "", "cb": "cross_domain", "from": "weibo",
                  "_rand": str(random.random())}
        opener.open("https://passport.weibo.com/visitor/visitor?" +
                    urllib.parse.urlencode(params), timeout=5).read()
        # 拿 XSRF-TOKEN（没有它 /ajax 接口会 403）
        opener.open("https://weibo.com/" if not uid else "https://weibo.com/u/" + str(uid),
                    timeout=5).read()
    except Exception:                                              # noqa: BLE001
        pass


def clean_text(text):
    text = TAG_RE.sub(" ", text or "")
    text = html.unescape(text)
    return SPACE_RE.sub(" ", text).strip()


def parse_created(raw):
    m = DATE_RE.search(raw or "")
    if not m:
        return ""
    _w, mon, day, hh, mm, _ss, _tz, year = m.groups()
    month = MONTHS.get(mon)
    if not month:
        return ""
    return "%s-%02d-%02d %s:%s" % (year, month, int(day), hh, mm)


def extract_images(status):
    urls = []
    def add(u):
        if isinstance(u, str) and u.startswith("http") and u not in urls:
            urls.append(u)
    for pic in status.get("pics") or []:
        if not isinstance(pic, dict):
            continue
        large = pic.get("large") or pic.get("original") or {}
        if isinstance(large, dict):
            add(large.get("url"))
        add(pic.get("url"))
    infos = status.get("pic_infos") or {}
    if isinstance(infos, dict):
        for v in infos.values():
            if not isinstance(v, dict):
                continue
            for key in ("largest", "large", "original", "bmiddle"):
                obj = v.get(key)
                if isinstance(obj, dict):
                    add(obj.get("url"))
                    break
    for item in status.get("pic_ids") or []:
        if isinstance(item, str) and item.startswith("http"):
            add(item)
    return urls


def search(query, uid="", page=1, focus="", limit=6, timeout=8):
    opener, _jar = build_opener()
    bootstrap_visitor(opener, uid)
    params = {"q": query, "page": str(max(1, int(page)))}
    if uid:
        params["uid"] = str(uid)
    url = "https://weibo.com/ajax/statuses/search?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://weibo.com/u/" + (str(uid) if uid else "1"),
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://weibo.com",
    })
    try:
        with opener.open(req, timeout=max(3.0, float(timeout))) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:                                              # noqa: BLE001
        return []
    rows = data.get("statuses") or []
    if not isinstance(rows, list):
        return []
    year_need = ""
    month_need = 0
    ym = re.search(r"(20\d{2})", focus or "")
    if ym:
        year_need = ym.group(1)
    mm = re.search(r"(?:^|\D)(1[0-2]|0?[1-9])\s*月", focus or "")
    if mm:
        month_need = int(mm.group(1))
    out = []
    for st in rows:
        if not isinstance(st, dict):
            continue
        mid = str(st.get("mid") or st.get("idstr") or st.get("id") or "")
        if not mid:
            continue
        text = clean_text(st.get("text") or st.get("longTextContent") or "")
        created = parse_created(st.get("created_at") or "")
        user = st.get("user") or {}
        item = {
            "mid": mid,
            "mblogid": st.get("mblogid") or "",
            "url": "https://weibo.com/2/detail/" + mid,
            "created_at": created,
            "text": text,
            "images": extract_images(st),
            "user": user.get("screen_name") or "",
            "reposts": st.get("reposts_count") or 0,
            "comments": st.get("comments_count") or 0,
            "likes": st.get("attitudes_count") or 0,
        }
        out.append(item)
    exact = []
    for it in out:
        y = it["created_at"][:4]
        m = it["created_at"][5:7]
        if year_need and y != year_need:
            continue
        if month_need and m != "%02d" % month_need:
            continue
        exact.append(it)
    picked = exact or out
    # 有 focus 时按关键词命中数排序（同分保持原顺序）
    terms = [t.lower() for t in re.split(r"[\s,，、]+", focus or "") if t.strip()]
    if terms:
        picked.sort(key=lambda it: -sum(1 for t in terms if t in (it["text"] + " " + it["user"]).lower()))
    return picked[:max(1, int(limit))]


def main(argv):
    if len(argv) < 2 or not argv[1].strip():
        print("用法：python3 dsh_weibo.py \"搜索词\" [uid] [focus] [limit]")
        return 2
    query = argv[1].strip()
    uid = argv[2].strip() if len(argv) > 2 else ""
    focus = argv[3].strip() if len(argv) > 3 else ""
    try:
        limit = int(argv[4]) if len(argv) > 4 else 6
    except Exception:
        limit = 6
    rows = search(query, uid=uid, focus=focus, limit=limit)
    if not rows:
        print("未搜到相关微博（可换更短的关键词，如品牌简称 + 月份 + 关键词）。")
        return 0
    for idx, it in enumerate(rows, 1):
        text = it["text"][:180]
        extra = " | 配图%d张" % len(it["images"]) if it["images"] else ""
        print("%d. %s | %s | %s | %s%s" % (
            idx, it["created_at"] or "时间未知", it["user"] or "未知用户",
            it["url"], text, extra))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))