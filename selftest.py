#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线自测脚本：逐题调用 dsh_agent.py，检查答案是否包含预期关键词。

用法：
    python3 selftest.py                      # 跑同目录 selftest_questions.jsonl
    python3 selftest.py my_questions.jsonl   # 跑自定义题库
    python3 selftest.py --id chem2026        # 只跑某一题

题库为 JSONL，每行：
    {"id":"...", "question":"...", "must":["关键词"], "any":[["同义词1","同义词2"]], "image":"test_assets/xxx.png"}
must：全部命中才算通过（英文不区分大小写）；
any：每个子数组至少命中一个，所有子数组都满足才通过；
image：可选，自动通过本地临时 HTTP 服务以 Markdown 附件形式附在题干后。
"""
import argparse
import http.server
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "dsh_agent.py")
DEFAULT_QUESTIONS = os.path.join(HERE, "selftest_questions.jsonl")


def start_static_server(directory):
    handler = lambda *a, **kw: http.server.SimpleHTTPRequestHandler(*a, directory=directory, **kw)
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def run_one(agent, baseurl, key, prompt, timeout):
    t0 = time.time()
    proc = subprocess.run(
        [sys.executable, agent, "--baseurl", baseurl, "--key", key, "prompt", prompt],
        capture_output=True, timeout=timeout,
    )
    elapsed = time.time() - t0
    out = proc.stdout.decode("utf-8", "replace")
    match = re.search(r"<hb_result>(.*?)</hb_result>", out, re.S)
    if not match:
        return "", elapsed, proc.stderr.decode("utf-8", "replace")[-200:]
    try:
        return json.loads(match.group(1)).get("answer", ""), elapsed, ""
    except Exception as exc:                                       # noqa: BLE001
        return "", elapsed, "result parse error: %s" % exc


def check(answer, item):
    text = answer.lower()
    missing = [kw for kw in item.get("must", []) if kw.lower() not in text]
    for group in item.get("any", []):
        if not any(kw.lower() in text for kw in group):
            missing.append(" / ".join(group))
    forbidden = [kw for kw in item.get("forbid", []) if kw.lower() in text]
    return missing, forbidden


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("questions", nargs="?", default=DEFAULT_QUESTIONS)
    parser.add_argument("--id", default="", help="只跑指定 id")
    parser.add_argument("--agent", default=os.environ.get("DSH_AGENT", AGENT))
    parser.add_argument("--baseurl", default=os.environ.get("DSH_BASEURL", "https://api.deepseek.com/v1"))
    parser.add_argument("--key-file", default=os.environ.get("DSH_KEY_FILE", "/root/.ds_key"))
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()

    key = os.environ.get("DSH_API_KEY") or open(args.key_file, encoding="utf-8").read().strip()
    with open(args.questions, encoding="utf-8") as fh:
        items = [json.loads(line) for line in fh if line.strip()]
    if args.id:
        items = [it for it in items if it.get("id") == args.id]

    need_server = any(it.get("image") for it in items)
    httpd = port = None
    if need_server:
        httpd, port = start_static_server(HERE)

    passed = 0
    total_time = 0.0
    try:
        for it in items:
            prompt = it["question"]
            if it.get("image"):
                url = "http://127.0.0.1:%d/%s" % (port, it["image"].lstrip("/"))
                prompt += " ![附件](%s)" % url
            try:
                answer, elapsed, err = run_one(args.agent, args.baseurl, key, prompt, args.timeout)
            except subprocess.TimeoutExpired:
                answer, elapsed, err = "", float(args.timeout), "timeout"
            total_time += elapsed
            missing, forbidden = check(answer, it)
            ok = bool(answer) and not missing and not forbidden
            passed += int(ok)
            flag = "PASS" if ok else "FAIL"
            note = ""
            if missing:
                note += " 缺: " + "; ".join(missing)
            if forbidden:
                note += " 含禁用词: " + "; ".join(forbidden)
            if err:
                note += " 错误: " + err
            print("[%s] %-11s %5.1fs%s" % (flag, it["id"], elapsed, note))
            print("      答: %s" % answer.replace("\n", " ")[:260])
    finally:
        if httpd:
            httpd.shutdown()

    n = len(items)
    print("\n自测结果: %d/%d 通过，总耗时 %.1fs，平均 %.1fs/题" % (
        passed, n, total_time, (total_time / n if n else 0.0)))
    return 0 if passed == n else 1


if __name__ == "__main__":
    sys.exit(main())