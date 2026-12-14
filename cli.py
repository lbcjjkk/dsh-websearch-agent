#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交互式入口：在终端里和人对话一样地提问，背后走 DSH Agent。

启动方式：
    python3 cli.py
    > 输入 ai 启动交互式聊天     ← 回车后进入问答循环
    > 你: 4D 庞加莱猜想被 OpenAI 宣布破解的时间
    > Agent: 2026 年 12 月 5 日前后 ...

也可以直接单次提问：
    python3 cli.py --once "问题"

依赖环境变量：
    AGENT_BASE_URL   模型网关地址（OpenAI Chat Completions 兼容）
    AGENT_API_KEY    网关密钥
    AGENT_MODEL      模型名，默认 deepseek-flash
    PROXY_URL        可选，http 代理，例如 http://127.0.0.1:7897
"""
import json
import os
import re
import subprocess
import sys

AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.path.join(AGENT_DIR, "my_dsh_runner.py")
RESULT_RE = re.compile(r"<hb_result>(.*?)</hb_result>", re.S)

BANNER = """
=================================================
  DSH WebSearch Agent · 交互式命令行
=================================================
  输入 ai   启动交互式聊天
  输入 q    退出
-------------------------------------------------
"""


def run_agent(question, baseurl, key, model):
    """调用一次无头 Agent，返回 (answer, trace_path)。"""
    cmd = [sys.executable, RUNNER, "--baseurl", baseurl, "--key", key,
           "--model", model, "prompt", question]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=180)
    except subprocess.TimeoutExpired:
        return "（执行超时，已放弃本次提问）", ""
    out = proc.stdout.decode("utf-8", "replace")
    match = RESULT_RE.search(out)
    if not match:
        return "（本次执行没有返回结果，详情见日志目录）", ""
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return "（返回结果无法解析）", ""
    return payload.get("answer", "") or "（空答案）", payload.get("trace", "")


def chat(baseurl, key, model):
    print("\n进入交互式聊天，输入 exit 或 Ctrl-D 退出。\n")
    while True:
        try:
            question = input("你 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            return
        if not question:
            continue
        if question.lower() in ("exit", "quit", "q"):
            print("已退出。")
            return
        answer, trace = run_agent(question, baseurl, key, model)
        print("\nAgent > %s\n" % answer)
        if trace:
            print("        (trace: %s)\n" % trace)


def main(argv):
    baseurl = os.getenv("AGENT_BASE_URL", "").strip()
    key = os.getenv("AGENT_API_KEY", "").strip()
    model = os.getenv("AGENT_MODEL", "deepseek-flash").strip()

    if argv and argv[0] == "--once":
        question = " ".join(argv[1:]).strip()
        if not question:
            print("用法: python3 cli.py --once \"你的问题\"", file=sys.stderr)
            return 2
        answer, _ = run_agent(question, baseurl, key, model)
        print(answer)
        return 0

    print(BANNER)
    if not baseurl or not key:
        print("提示: 未检测到 AGENT_BASE_URL / AGENT_API_KEY，")
        print("     请先 export 这两个环境变量（用法见 README）。\n")

    while True:
        try:
            choice = input("> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            return 0
        if choice in ("q", "exit", "quit"):
            print("已退出。")
            return 0
        if choice == "ai":
            chat(baseurl, key, model)
            print(BANNER)
            continue
        print("  未知命令。输入 ai 启动聊天，输入 q 退出。")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
