# -*- coding: utf-8 -*-
"""验证 timeout（网络超时）与 retry_timeout（429 重试预算）已解耦。

mock 永远返回 429，用「总耗时」判断代理用的是哪个字段：
  A timeout=1,  retry_timeout=6 → 应重试约 6 秒（不是 1 秒）
  B timeout=6,  retry_timeout=1 → 应约 1 秒结束（不是 6 秒）
不连接真实上游、不消耗积分。运行：python -m tests.test_timeout_split
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import trade_proxy_app as app

UP_PORT = 18996
BODY_429 = b'{"error":{"message":"rpm exhausted","code":"8"}}'


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(BODY_429)))
        self.end_headers()
        self.wfile.write(BODY_429)


up = HTTPServer(("127.0.0.1", UP_PORT), Upstream)
threading.Thread(target=up.serve_forever, daemon=True).start()


def run(port, timeout, retry_timeout):
    profile = {
        "name": "SPLIT", "port": port, "endpoint_type": "chat",
        "upstream": "http://127.0.0.1:%d/v1/chat/completions" % UP_PORT,
        "model": "mock", "api_key": "k",
        "timeout": timeout, "retry_timeout": retry_timeout,
    }
    px = app.Server(("127.0.0.1", port), app.make_proxy_handler(profile))
    threading.Thread(target=px.serve_forever, daemon=True).start()
    req = urllib.request.Request(
        "http://127.0.0.1:%d/v1/chat/completions" % port,
        data=json.dumps({"messages": [{"role": "user", "content": "hi"}]})
        .encode("utf-8"),
        method="POST", headers={"Content-Type": "application/json"})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.monotonic()
    try:
        code = op.open(req, timeout=30).status
    except urllib.error.HTTPError as e:
        code = e.code
    elapsed = time.monotonic() - t0
    px.shutdown()
    return code, elapsed


code_a, t_a = run(18997, timeout=1, retry_timeout=6)
print("A timeout=1 / retry_timeout=6 → code=%s 耗时=%.1fs（应≈6s，不是1s）" %
      (code_a, t_a), flush=True)
code_b, t_b = run(18998, timeout=6, retry_timeout=1)
print("B timeout=6 / retry_timeout=1 → code=%s 耗时=%.1fs（应≈1s，不是6s）" %
      (code_b, t_b), flush=True)

ok = (code_a == 429 and t_a >= 4.0 and code_b == 429 and t_b <= 2.5)
print("RESULT =", "PASS" if ok else "FAIL", flush=True)
up.shutdown()
raise SystemExit(0 if ok else 1)
