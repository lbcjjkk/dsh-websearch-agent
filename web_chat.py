#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地网页聊天界面：在浏览器里和 DSH 联网搜索 Agent 对话。

启动：
    python3 web_chat.py
默认监听 127.0.0.1:7860。在 VSCode Remote-SSH 中运行后，
把端口 7860 转发到本地，浏览器打开 http://localhost:7860 即可。

环境变量：
    AGENT_BASE_URL  模型网关地址，默认 https://api.deepseek.com/v1
    AGENT_API_KEY   模型密钥；未设置时自动读取 /root/.ds_key 或 ~/.ds_key
    AGENT_MODEL     模型名，默认 deepseek-flash
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "dsh_agent.py")
HTML_FILE = os.path.join(HERE, "web_chat.html")
RESULT_RE = re.compile(r"<hb_result>(.*?)</hb_result>", re.S)
RUN_LOCK = threading.Lock()
MAX_QUESTION = 4000


def load_key():
    key = os.environ.get("AGENT_API_KEY", "").strip()
    if key:
        return key
    candidates = [os.environ.get("AGENT_KEY_FILE", ""), "/root/.ds_key",
                  os.path.expanduser("~/.ds_key")]
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    value = fh.read().strip()
                if value:
                    return value
            except OSError:
                continue
    return ""


def run_agent(question, baseurl, key, model):
    """调用一次无头 Agent，返回给前端展示的 JSON 字典。"""
    cmd = [sys.executable, AGENT, "--baseurl", baseurl, "--key", key,
           "--model", model, "prompt", question]
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    started = time.time()
    try:
        with RUN_LOCK:
            proc = subprocess.run(cmd, capture_output=True, timeout=180,
                                  env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"ok": False, "answer": "这次查询超过 180 秒被中止了，请换个问法再试。",
                "elapsed": round(time.time() - started, 1)}
    except Exception:                                              # noqa: BLE001
        return {"ok": False, "answer": "启动 Agent 进程失败，请检查服务器终端里的报错。",
                "elapsed": round(time.time() - started, 1)}

    out = proc.stdout.decode("utf-8", "replace")
    match = RESULT_RE.search(out)
    if not match:
        return {"ok": False, "answer": "Agent 这次没有返回结果，请稍后重试或查看终端日志。",
                "elapsed": round(time.time() - started, 1)}
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {"ok": False, "answer": "Agent 返回的结果无法解析，请稍后重试。",
                "elapsed": round(time.time() - started, 1)}
    answer = (payload.get("answer") or "").strip() or "（空答案）"
    trace = os.path.basename(payload.get("trace") or "")
    return {"ok": True, "answer": answer,
            "elapsed": round(time.time() - started, 1), "trace": trace}


class ChatHandler(BaseHTTPRequestHandler):
    server_version = "DSHWebChat/1.0"

    def log_message(self, fmt, *args):                             # noqa: N802
        pass

    def send_body(self, code, body, content_type):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):                                              # noqa: N802
        if self.path.split("?", 1)[0] in ("/", "/index.html"):
            try:
                with open(HTML_FILE, "rb") as fh:
                    page = fh.read()
            except OSError:
                self.send_body(500, "web_chat.html not found", "text/plain; charset=utf-8")
                return
            self.send_body(200, page, "text/html; charset=utf-8")
            return
        if self.path.split("?", 1)[0] == "/health":
            self.send_body(200, json.dumps({"ok": True}), "application/json; charset=utf-8")
            return
        self.send_body(404, "Not Found", "text/plain; charset=utf-8")

    def do_POST(self):                                             # noqa: N802
        if self.path.split("?", 1)[0] != "/api/chat":
            self.send_body(404, json.dumps({"error": "Not Found"}, ensure_ascii=False),
                           "application/json; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 100_000:
                self.send_body(413, json.dumps({"error": "问题太长了"}, ensure_ascii=False),
                               "application/json; charset=utf-8")
                return
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            question = str(data.get("message") or "").strip()
        except Exception:                                          # noqa: BLE001
            self.send_body(400, json.dumps({"error": "请求格式不正确"}, ensure_ascii=False),
                           "application/json; charset=utf-8")
            return
        if not question:
            self.send_body(400, json.dumps({"error": "问题不能为空"}, ensure_ascii=False),
                           "application/json; charset=utf-8")
            return
        if len(question) > MAX_QUESTION:
            self.send_body(400, json.dumps({"error": "问题请控制在 4000 字以内"}, ensure_ascii=False),
                           "application/json; charset=utf-8")
            return
        if not self.server.api_key:
            self.send_body(500, json.dumps({"error": "未配置模型密钥，请设置 AGENT_API_KEY 或 /root/.ds_key"},
                                           ensure_ascii=False),
                           "application/json; charset=utf-8")
            return
        result = run_agent(question, self.server.baseurl, self.server.api_key, self.server.model)
        self.send_body(200, json.dumps(result, ensure_ascii=False),
                       "application/json; charset=utf-8")


class ChatServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser(description="DSH WebSearch Agent 网页聊天界面")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7860)
    parser.add_argument("--baseurl", default=os.environ.get("AGENT_BASE_URL", "https://api.deepseek.com/v1"))
    parser.add_argument("--model", default=os.environ.get("AGENT_MODEL", "deepseek-flash"))
    args = parser.parse_args()

    key = load_key()
    if not key:
        print("未找到模型密钥：请设置 AGENT_API_KEY，或把密钥放到 /root/.ds_key", file=sys.stderr)
        return 2
    if not os.path.isfile(AGENT):
        print("找不到 dsh_agent.py：%s" % AGENT, file=sys.stderr)
        return 2

    httpd = ChatServer((args.host, args.port), ChatHandler)
    httpd.baseurl = args.baseurl.rstrip("/")
    httpd.api_key = key
    httpd.model = args.model
    print("DSH 网页聊天已启动：http://%s:%d  （模型 %s）" % (args.host, args.port, args.model))
    print("在 VSCode Remote-SSH 中会自动转发端口；也可手动转发后浏览器打开。按 Ctrl+C 退出。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())