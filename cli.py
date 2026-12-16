#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DSH Agent 终端聊天界面（只用 Python 标准库，支持 VSCode / SSH 终端）。

启动：
    python3 cli.py

单次提问：
    python3 cli.py --once "问题"

可选环境变量：
    AGENT_BASE_URL   模型网关地址，默认 https://api.deepseek.com/v1
    AGENT_API_KEY    网关密钥；未设置时自动读取 ~/.ds_key 或 /root/.ds_key
    AGENT_MODEL      模型名，默认 deepseek-flash
    PROXY_URL        可选，为子进程设置 HTTP(S)_PROXY
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata

AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.path.join(AGENT_DIR, "dsh_agent.py")
RESULT_RE = re.compile(r"<hb_result>(.*?)</hb_result>", re.S)

C = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "cyan": "\033[96m",
    "blue": "\033[94m",
    "green": "\033[92m",
    "yellow": "\033[93m",
    "gray": "\033[90m",
    "red": "\033[91m",
    "white": "\033[97m",
}

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
MAX_BOX_WIDTH = 96


def paint(text, code, color_enabled):
    return f"{code}{text}{C['reset']}" if color_enabled else text


def char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def disp_width(text):
    return sum(char_width(ch) for ch in text)


def wrap_line(line, width):
    if not line:
        return [""]
    wrapped, current, used = [], "", 0
    for ch in line:
        w = char_width(ch)
        if used + w > width and current:
            wrapped.append(current)
            current, used = "", 0
        current += ch
        used += w
    if current or not wrapped:
        wrapped.append(current)
    return wrapped


def wrap_text(text, width):
    lines = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        lines.extend(wrap_line(raw.rstrip(), width))
    return lines or [""]


def terminal_width():
    return max(48, shutil.get_terminal_size((100, 30)).columns)


def box_lines(title, body, width, border_color, show_color):
    inner = max(12, width - 4)
    label = f" {title} "
    fill = max(0, width - 3 - disp_width(label))
    top = (
        paint("╭─", border_color, show_color)
        + paint(label, C["bold"] + border_color, show_color)
        + paint("─" * fill + "╮", border_color, show_color)
    )
    rows = []
    for raw in wrap_text(body, inner):
        gap = max(0, inner - disp_width(raw))
        rows.append(
            paint("│", border_color, show_color)
            + " "
            + raw
            + " " * gap
            + " "
            + paint("│", border_color, show_color)
        )
    bottom = paint("╰" + "─" * (width - 2) + "╯", border_color, show_color)
    return [top] + rows + [bottom]


def print_box(title, body, width, border_color, show_color, indent=0):
    prefix = " " * indent
    for line in box_lines(title, body, width, border_color, show_color):
        print(prefix + line)


def print_header(cfg, show_color, clear_screen=True):
    if clear_screen and sys.stdout.isatty():
        sys.stdout.write("\033[2J\033[H")
    tw = terminal_width()
    width = min(tw - 4, MAX_BOX_WIDTH)
    base = cfg["baseurl"].replace("https://", "").replace("http://", "")
    if len(base) > width - 26:
        base = base[: max(8, width - 29)] + "..."
    title = "◈ DSH AGENT  ·  Web Search + Web Fetch"
    detail = f"model: {cfg['model']}   gateway: {base}"
    inner = max(12, width - 4)
    label = " DSH AGENT "
    fill = max(0, width - 3 - disp_width(label))
    top = (
        paint("╭─", C["cyan"], show_color)
        + paint(label, C["bold"] + C["cyan"], show_color)
        + paint("─" * fill + "╮", C["cyan"], show_color)
    )
    row1_gap = max(0, inner - disp_width(title))
    row2_gap = max(0, inner - disp_width(detail))
    rows = [
        top,
        paint("│", C["cyan"], show_color)
        + " "
        + paint(title, C["bold"] + C["white"], show_color)
        + " " * row1_gap
        + " "
        + paint("│", C["cyan"], show_color),
        paint("│", C["cyan"], show_color)
        + " "
        + paint(detail, C["gray"], show_color)
        + " " * row2_gap
        + " "
        + paint("│", C["cyan"], show_color),
        paint("╰" + "─" * (width - 2) + "╯", C["cyan"], show_color),
    ]
    print()
    for row in rows:
        print("  " + row)
    hint = "/help 查看命令  ·  /clear 清屏  ·  /exit 退出"
    print("  " + paint(hint, C["gray"], show_color))
    print()


def load_key():
    key = os.getenv("AGENT_API_KEY", "").strip()
    if key:
        return key
    candidates = [
        os.path.join(os.path.expanduser("~"), ".ds_key"),
        "/root/.ds_key",
    ]
    for path in candidates:
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as fh:
                    value = fh.read().strip()
                if value:
                    return value
        except OSError:
            continue
    return ""


def parse_args(argv):
    cfg = {
        "baseurl": os.getenv("AGENT_BASE_URL", "").strip()
        or "https://api.deepseek.com/v1",
        "key": load_key(),
        "model": os.getenv("AGENT_MODEL", "").strip() or "deepseek-flash",
        "once": None,
        "plain": False,
    }
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--once":
            cfg["once"] = " ".join(argv[i + 1 :]).strip()
            break
        if arg in ("--baseurl", "--base-url") and i + 1 < len(argv):
            cfg["baseurl"] = argv[i + 1]
            i += 2
            continue
        if arg in ("--key",) and i + 1 < len(argv):
            cfg["key"] = argv[i + 1]
            i += 2
            continue
        if arg == "--model" and i + 1 < len(argv):
            cfg["model"] = argv[i + 1]
            i += 2
            continue
        if arg == "--plain":
            cfg["plain"] = True
            i += 1
            continue
        if arg in ("-h", "--help"):
            print(__doc__.strip())
            raise SystemExit(0)
        i += 1
    return cfg


def trace_tool_counts(trace_path):
    counts = {}
    if not trace_path or not os.path.isfile(trace_path):
        return counts
    try:
        with open(trace_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                name = row.get("name")
                if name:
                    counts[name] = counts.get(name, 0) + 1
    except OSError:
        pass
    return counts


def run_agent(question, cfg, show_spinner=True):
    """运行一次无头 Agent，返回 (answer, trace_path, elapsed_seconds)。"""
    cmd = [
        sys.executable,
        RUNNER,
        "--baseurl",
        cfg["baseurl"],
        "--key",
        cfg["key"],
        "--model",
        cfg["model"],
        "prompt",
        question,
    ]
    env = os.environ.copy()
    proxy = os.getenv("PROXY_URL", "").strip()
    if proxy:
        env["HTTP_PROXY"] = env["HTTPS_PROXY"] = proxy
    started = time.monotonic()
    color_enabled = sys.stdout.isatty() and not cfg.get("plain")

    if show_spinner and sys.stdout.isatty() and not cfg.get("plain"):
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
        )
        frame_idx = 0
        try:
            while proc.poll() is None:
                elapsed = time.monotonic() - started
                if elapsed > 180:
                    proc.kill()
                    break
                frame = SPINNER_FRAMES[frame_idx % len(SPINNER_FRAMES)]
                frame_idx += 1
                line = (
                    f"  {paint('●', C['cyan'], True)} "
                    f"{paint('DSH 正在联网搜索并核对资料', C['gray'], True)} "
                    f"{paint(frame, C['yellow'], True)} "
                    f"{paint(f'{elapsed:.1f}s', C['gray'], True)}"
                )
                sys.stdout.write("\r\033[2K" + line)
                sys.stdout.flush()
                time.sleep(0.1)
        except KeyboardInterrupt:
            proc.kill()
            proc.communicate()
            sys.stdout.write("\r\033[2K")
            raise
        out_bytes, err_bytes = proc.communicate()
        sys.stdout.write("\r\033[2K")
        sys.stdout.flush()
    else:
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=180, env=env)
        except subprocess.TimeoutExpired:
            return "（执行超时，已放弃本次提问）", "", time.monotonic() - started
        out_bytes, err_bytes = proc.stdout, proc.stderr

    elapsed = time.monotonic() - started
    out = out_bytes.decode("utf-8", "replace")
    err = err_bytes.decode("utf-8", "replace")
    match = RESULT_RE.search(out)
    if not match:
        detail = (err or out).strip().splitlines()
        tail = detail[-1] if detail else "未返回 <hb_result>"
        return f"（本次执行没有返回结果：{tail[:160]}）", "", elapsed
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return "（返回结果无法解析）", "", elapsed
    return payload.get("answer", "") or "（空答案）", payload.get("trace", ""), elapsed


def print_user_message(text, show_color):
    tw = terminal_width()
    max_width = min(tw - 4, MAX_BOX_WIDTH)
    inner_text = max(disp_width(line) for line in (text.splitlines() or [text]))
    width = min(max_width, max(32, inner_text + 4))
    indent = max(2, tw - width - 2)
    print_box("YOU", text, width, C["blue"], show_color, indent=indent)


def print_agent_message(answer, trace, elapsed, show_color):
    tw = terminal_width()
    width = min(tw - 4, MAX_BOX_WIDTH)
    print()
    print_box("DSH AGENT", answer, width, C["green"], show_color, indent=2)
    counts = trace_tool_counts(trace)
    parts = []
    order = ["web_search", "web_fetch", "image_read"]
    for name in order + sorted(k for k in counts if k not in order):
        if counts.get(name):
            parts.append(f"{name} × {counts[name]}")
    parts.append(f"用时 {elapsed:.1f}s")
    meta = "  " + paint(" · ".join(parts), C["gray"], show_color)
    print(meta)
    if trace:
        print("  " + paint(f"trace: {trace}", C["dim"] + C["gray"], show_color))
    print()


def print_help(show_color):
    text = (
        "/help    显示命令列表\n"
        "/clear   清空屏幕并回到欢迎页\n"
        "/status  查看当前模型与网关\n"
        "/exit    退出聊天（Ctrl-D 也可以）"
    )
    tw = terminal_width()
    width = min(tw - 4, 62)
    print_box("HELP", text, width, C["yellow"], show_color, indent=2)
    print()


def print_status(cfg, show_color):
    key_state = "已配置" if cfg["key"] else "未配置"
    text = f"model: {cfg['model']}\ngateway: {cfg['baseurl']}\napi key: {key_state}"
    tw = terminal_width()
    width = min(tw - 4, 72)
    print_box("STATUS", text, width, C["yellow"], show_color, indent=2)
    print()


def interactive_chat(cfg, show_color):
    print_header(cfg, show_color, clear_screen=True)
    while True:
        sys.stdout.write(paint("  ❯ ", C["cyan"], show_color))
        sys.stdout.flush()
        try:
            question = input().strip()
        except EOFError:
            print("\n  已退出 DSH Agent。")
            return 0
        except KeyboardInterrupt:
            print("\n  已退出 DSH Agent。")
            return 0

        if not question:
            continue
        lowered = question.lower()
        if lowered in ("/exit", "/quit", "/q", "exit", "quit", "q"):
            print("  已退出 DSH Agent。")
            return 0
        if lowered == "/help":
            print_help(show_color)
            continue
        if lowered == "/clear":
            print_header(cfg, show_color, clear_screen=True)
            continue
        if lowered == "/status":
            print_status(cfg, show_color)
            continue

        print()
        print_user_message(question, show_color)
        try:
            answer, trace, elapsed = run_agent(question, cfg)
        except KeyboardInterrupt:
            print("  已取消本次提问。\n")
            continue
        print_agent_message(answer, trace, elapsed, show_color)


def main(argv):
    cfg = parse_args(argv)
    if not cfg["key"]:
        print(
            "错误：未找到模型密钥。请设置 AGENT_API_KEY，或写入 ~/.ds_key / /root/.ds_key。",
            file=sys.stderr,
        )
        return 2

    if cfg["once"] is not None:
        if not cfg["once"]:
            print('用法: python3 cli.py --once "你的问题"', file=sys.stderr)
            return 2
        answer, _, _ = run_agent(cfg["once"], cfg, show_spinner=False)
        print(answer)
        return 0

    show_color = sys.stdout.isatty() and not cfg["plain"] and not os.getenv("NO_COLOR")
    if not sys.stdout.isatty():
        # 非交互管道场景退化为普通问答
        print("DSH Agent 交互模式请在终端中运行：python3 cli.py")
        return 0
    return interactive_chat(cfg, show_color)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))