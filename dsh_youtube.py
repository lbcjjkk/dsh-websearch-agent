#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YouTube 频道视频播放量排行：解析 ytInitialData + 续页，按播放量排序取最高。"""
import json
import os
import re
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import dsh_fetch  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _open(url, timeout=10, data=None, headers=None):
    hdr = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        hdr.update(headers)
    last = None
    for use_proxy in (True, False):
        try:
            opener = dsh_fetch.build_opener(use_proxy=use_proxy)
            req = urllib.request.Request(url, data=data, headers=hdr)
            with opener.open(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:                                  # noqa: BLE001
            last = exc
    raise last


def _extract_json(html, name):
    m = re.search(r"var %s = (\{.*?\});\s*</script>" % re.escape(name), html, re.S)
    if not m:
        m = re.search(r"window\[\"%s\"\]\s*=\s*(\{.*?\});" % re.escape(name), html, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:                                             # noqa: BLE001
        return None


def _walk_find_cont(obj):
    if isinstance(obj, dict):
        cc = obj.get("continuationCommand")
        if isinstance(cc, dict) and cc.get("token"):
            return cc["token"]
        for v in obj.values():
            got = _walk_find_cont(v)
            if got:
                return got
    elif isinstance(obj, list):
        for v in obj:
            got = _walk_find_cont(v)
            if got:
                return got
    return ""


def _parse_items(obj, out):
    if isinstance(obj, dict):
        lv = obj.get("lockupViewModel")
        if isinstance(lv, dict):
            vid = str(lv.get("contentId") or "")
            md = (lv.get("metadata") or {}).get("lockupMetadataViewModel") or {}
            title = (md.get("title") or {}).get("content") or ""
            rows = ((md.get("metadata") or {}).get("contentMetadataViewModel") or {}).get("metadataRows") or []
            vc = ""
            if rows:
                parts = rows[0].get("metadataParts") or []
                if parts:
                    vc = ((parts[0].get("text") or {}).get("content") or "")
            if vid and title:
                out.append((vid, vc, title))
        for v in obj.values():
            _parse_items(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _parse_items(v, out)


def _views_num(text):
    t = (text or "").replace(",", "")
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([KMB]?)", t, re.I)
    if not m:
        return 0.0
    mul = {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9}.get(m.group(2).upper(), 1.0)
    return float(m.group(1)) * mul


def _norm_url(url):
    url = (url or "").strip()
    if not re.match(r"https?://", url):
        url = "https://" + url
    url = url.split("#", 1)[0]
    base, sep, query = url.partition("?")
    base = base.rstrip("/")
    if "/videos" not in base:
        base = base + "/videos"
    return base, query


def main():
    url = sys.argv[1] if len(sys.argv) > 1 else ""
    max_pages = int(sys.argv[2]) if len(sys.argv) > 2 else 90
    max_seconds = float(sys.argv[3]) if len(sys.argv) > 3 else 45.0
    t0 = time.time()
    page_url, _q = _norm_url(url)
    try:
        raw = _open(page_url, timeout=10)
    except Exception as exc:                                      # noqa: BLE001
        print("YouTube 频道抓取失败：%s" % exc)
        return 0
    html = raw.decode("utf-8", "replace")
    if "ytInitialData" not in html:
        print("YouTube 频道页未返回视频数据（可能被地区/人机验证拦截）")
        return 0
    key_m = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
    ver_m = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', html)
    key = key_m.group(1) if key_m else ""
    ver = ver_m.group(1) if ver_m else "2.20241201.00.00"
    data = _extract_json(html, "ytInitialData")
    items = []
    if data:
        _parse_items(data, items)
    token = _walk_find_cont(data) if data else ""
    pages = 1
    seen = {x[0] for x in items}
    while token and key and pages < max_pages and time.time() - t0 < max_seconds:
        body = {
            "context": {"client": {"clientName": "WEB", "clientVersion": ver,
                                   "hl": "en", "gl": "US"}},
            "continuation": token,
        }
        dd = None
        for attempt in range(3):
            try:
                req_data = json.dumps(body).encode("utf-8")
                raw2 = _open("https://www.youtube.com/youtubei/v1/browse?key=%s&prettyPrint=false" % key,
                             timeout=10, data=req_data,
                             headers={"Content-Type": "application/json"})
                dd = json.loads(raw2.decode("utf-8", "replace"))
                break
            except Exception:                                     # noqa: BLE001
                if attempt < 2 and time.time() - t0 < max_seconds - 3:
                    time.sleep(0.8 * (attempt + 1))
        if dd is None:
            break
        before = len(items)
        _parse_items(dd, items)
        pages += 1
        for x in items[before:]:
            seen.add(x[0])
        token = _walk_find_cont(dd)
        if len(items) == before:
            break
    # 按 videoId 去重
    uniq = {}
    for vid, vc, title in items:
        if vid not in uniq:
            uniq[vid] = (vid, vc, title)
    ranked = sorted(uniq.values(), key=lambda x: _views_num(x[1]), reverse=True)
    if not ranked:
        print("未解析到频道视频列表")
        return 0
    lines = ["YouTube 频道视频播放量排行（共扫描 %d 个视频，%d 页；%s；按播放量从高到低）：" % (
        len(ranked), pages, "已完整扫描" if not token else "扫描因限制提前结束，可能仍有未列出的视频")]
    for i, (vid, vc, title) in enumerate(ranked[:12], 1):
        lines.append("%d. %s | %s | https://www.youtube.com/watch?v=%s" % (i, vc or "播放量未知", title[:120], vid))
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:                                      # noqa: BLE001
        print("YouTube 排行解析失败：%s" % exc)
        sys.exit(0)