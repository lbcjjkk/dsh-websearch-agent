#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抖音公开主页资料抓取：签名请求 /user/profile/other/，只抄录页面字段。

用法：
    python3 dsh_douyin.py "https://www.douyin.com/user/<sec_uid>" [max_seconds]
"""
import json
import os
import random
import re
import ssl
import sys
import time
import urllib.error as urlerror
import urllib.request as urlrequest
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from signing import USERAGENT, DouYinParams  # noqa: E402

DOMAIN = "https://www.douyin.com/"
PROFILE_API = DOMAIN + "aweme/v1/web/user/profile/other/"
TTWID_API = "https://ttwid.bytedance.com/ttwid/union/register/"
TTWID_BODY = (
    b'{"region":"cn","aid":1768,"needFid":false,"service":"www.douyin.com",'
    b'"migrate_info":{"ticket":"","source":"node"},'
    b'"cbUrlProtocol":"https","union":true}'
)
UA = USERAGENT
ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

BASE_PARAMS = {
    "device_platform": "webapp",
    "aid": "6383",
    "channel": "channel_pc_web",
    "update_version_code": "170400",
    "pc_client_type": "1",
    "pc_libra_divert": "Mac",
    "support_h265": "1",
    "support_dash": "1",
    "version_code": "290100",
    "version_name": "29.1.0",
    "cookie_enabled": "true",
    "screen_width": "1536",
    "screen_height": "864",
    "browser_language": "zh-CN",
    "browser_platform": "MacIntel",
    "browser_name": "Chrome",
    "browser_version": "146.0.0.0",
    "browser_online": "true",
    "engine_name": "Blink",
    "engine_version": "146.0.0.0",
    "os_name": "Mac OS",
    "os_version": "10.15.7",
    "cpu_core_num": "16",
    "device_memory": "8",
    "platform": "PC",
    "downlink": "10",
    "effective_type": "4g",
    "round_trip_time": "200",
}


def extract_sec_uid(text):
    text = (text or "").strip()
    if re.fullmatch(r"MS4wLjABAAAA[A-Za-z0-9_-]+", text):
        return text
    m = re.search(r"douyin\.com/user/(MS4wLjABAAAA[A-Za-z0-9_-]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"iesdouyin\.com/(?:share/)?user/(MS4wLjABAAAA[A-Za-z0-9_-]+)", text)
    if m:
        return m.group(1)
    return ""


class ProfileClient:
    def __init__(self, timeout=10.0):
        self.timeout = timeout
        self.signer = DouYinParams()
        self.uifid = "".join(random.choice("0123456789ABCDEF") for _ in range(44))
        self.ms_token = "".join(random.choice(ALNUM) for _ in range(156))
        self.ttwid = ""
        self.opener = urlrequest.build_opener(
            urlrequest.ProxyHandler({}),
            urlrequest.HTTPSHandler(context=ssl.create_default_context()),
        )

    def bootstrap(self):
        """取 ttwid（失败也继续尝试，主页接口有时不强制要求）。"""
        req = urlrequest.Request(
            TTWID_API, data=TTWID_BODY, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": UA,
                     "Referer": DOMAIN})
        try:
            with self.opener.open(req, timeout=min(4.0, self.timeout)) as resp:
                for raw in resp.headers.get_all("Set-Cookie") or []:
                    if "ttwid=" in raw:
                        self.ttwid = raw.split("ttwid=", 1)[1].split(";")[0]
                        return
        except Exception:  # noqa: BLE001
            pass

    def profile(self, sec_uid):
        params = {**BASE_PARAMS, "uifid": self.uifid, "msToken": self.ms_token,
                  "sec_user_id": sec_uid, "publish_video_strategy_type": "2"}
        query = self.signer.sign_url(PROFILE_API, params, None, "GET", user_agent=UA)
        cookie = "uifid=" + self.uifid + ("; ttwid=" + self.ttwid if self.ttwid else "")
        req = urlrequest.Request(
            PROFILE_API + "?" + query,
            headers={"User-Agent": UA, "Accept": "application/json, text/plain, */*",
                     "Accept-Language": "zh-CN,zh;q=0.9", "Referer": DOMAIN + "user/" + sec_uid,
                     "Cookie": cookie})
        with self.opener.open(req, timeout=self.timeout) as resp:
            raw = resp.read()
        if not raw:
            raise RuntimeError("响应体为空（可能被风控，稍后重试）")
        data = json.loads(raw.decode("utf-8", "replace"))
        if not isinstance(data, dict) or not data.get("user"):
            raise RuntimeError("status_code=%s %s" % (data.get("status_code"), data.get("status_msg", "")))
        return data["user"]


def _age_text(user):
    for key in ("user_age", "age"):
        value = user.get(key)
        if isinstance(value, int) and value > 0:
            return "%d岁" % value
    return "未标注"


def _region_text(user):
    province = str(user.get("province") or "").strip()
    city = str(user.get("city") or "").strip()
    district = str(user.get("district") or "").strip()
    if province and city:
        return province if city == province else province + city
    if province:
        return province
    if city:
        return city
    if district:
        return district
    return "未标注"


def format_profile(user):
    nick = str(user.get("nickname") or "").strip()
    uid = str(user.get("unique_id") or user.get("short_id") or "").strip()
    age = _age_text(user)
    region = _region_text(user)
    ip = str(user.get("ip_location") or "").strip()
    ip = re.sub(r"^IP属地[：:]\s*", "", ip)
    sig = re.sub(r"\s+", " ", str(user.get("signature") or "")).strip()
    lines = [
        "【抖音公开主页资料】",
        "昵称：%s" % (nick or "未知"),
        "抖音号：%s" % (uid or "未显示"),
        "主页标注年龄：%s" % age,
        "主页标注所在地：%s" % region,
        "IP属地：%s" % (ip or "未显示"),
    ]
    if sig:
        lines.append("简介：%s" % sig[:260])
    if age == "未标注" or region == "未标注":
        lines.append("注意：以上“未标注”表示主页公开字段为空；不要用出生年份自行推算年龄，也不要拿简介职业当所在地。")
    return "\n".join(lines)


def main():
    if len(sys.argv) < 2:
        print("用法：dsh_douyin.py <抖音主页 URL 或 sec_uid> [max_seconds]")
        return 2
    sec_uid = extract_sec_uid(sys.argv[1])
    if not sec_uid:
        print("抖音主页抓取失败：链接中未找到 sec_uid")
        return 2
    try:
        limit = max(4.0, min(16.0, float(sys.argv[2]))) if len(sys.argv) > 2 else 12.0
    except Exception:  # noqa: BLE001
        limit = 12.0
    started = time.time()
    client = ProfileClient(timeout=max(4.0, limit - 3.0))
    client.bootstrap()
    last = None
    for attempt in range(2):
        if time.time() - started > limit - 2.0:
            break
        try:
            user = client.profile(sec_uid)
            print(format_profile(user))
            return 0
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt == 0 and time.time() - started < limit - 3.5:
                time.sleep(0.8)
    print("抖音主页抓取失败：%s" % last)
    return 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main())