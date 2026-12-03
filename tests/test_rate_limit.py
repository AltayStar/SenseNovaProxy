# -*- coding: utf-8 -*-
"""本地 mock 验证：429 按配置 timeout 超时重试 + 正常路径。

不连接真实上游，不消耗积分。从项目根目录运行：
    python -m tests.test_rate_limit
"""
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import trade_proxy_app as app

UP_PORT = 18991
BODY_429 = b'{"error":{"message":"rpm exhausted","type":"quota_exceeded_error","code":"8"}}'
BODY_OK = b'{"choices":[{"message":{"content":"ok"}}]}'


class Upstream(BaseHTTPRequestHandler):
    mode = "ok"
    count = 0

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        Upstream.count += 1
        if Upstream.mode == "always_429":
            code, body = 429, BODY_429
        elif Upstream.mode == "429_once" and Upstream.count == 1:
            code, body = 429, BODY_429
        else:
            code, body = 200, BODY_OK
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def call(port, timeout=30):
    req = urllib.request.Request(
        "http://127.0.0.1:%d/v1/chat/completions" % port,
        data=json.dumps({"model": "x", "messages": [{"role": "user", "content": "hi"}]})
        .encode("utf-8"),
        method="POST", headers={"Content-Type": "application/json",
                                "Authorization": "Bearer dummy"})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        r = op.open(req, timeout=timeout)
        return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def make_proxy(port, timeout=5, retry_timeout=5):
    profile = {
        "name": "RETRYTEST", "port": port, "endpoint_type": "chat",
        "upstream": "http://127.0.0.1:%d/v1/chat/completions" % UP_PORT,
        "model": "mock", "api_key": "k", "timeout": timeout,
        "retry_timeout": retry_timeout,
    }
    px = app.Server(("127.0.0.1", port), app.make_proxy_handler(profile))
    threading.Thread(target=px.serve_forever, daemon=True).start()
    return px


up = HTTPServer(("127.0.0.1", UP_PORT), Upstream)
threading.Thread(target=up.serve_forever, daemon=True).start()

# --- 场景 A：首次 429 → 按 timeout 重试 → 最终 200 ---
Upstream.mode, Upstream.count = "429_once", 0
px_a = make_proxy(18992, timeout=5)
code_a, _h, body_a = call(18992, timeout=30)
print("A 首次 429 后重试：最终 =", code_a,
      "body_ok =", body_a == BODY_OK,
      "上游被打次数 =", Upstream.count, flush=True)
ok_a = (code_a == 200 and body_a == BODY_OK and Upstream.count >= 2)

# --- 场景 B：正常 200 路径不受影响 ---
Upstream.mode, Upstream.count = "ok", 0
px_b = make_proxy(18993, timeout=5)
res_b = [call(18993) for _ in range(3)]
print("B 三次正常请求:", [(c, b == BODY_OK) for c, _h, b in res_b], flush=True)
ok_b = all(c == 200 and b == BODY_OK for c, _h, b in res_b)

# --- 场景 C：一直 429，预算耗尽后返回最后的 429 ---
Upstream.mode, Upstream.count = "always_429", 0
px_c = make_proxy(18994, timeout=2, retry_timeout=2)
code_c, hdr_c, body_c = call(18994, timeout=30)
print("C 预算耗尽：", code_c, "body_ok =", body_c == BODY_429,
      "Retry-After =", hdr_c.get("Retry-After"),
      "上游被打次数 =", Upstream.count, flush=True)
ok_c = (code_c == 429 and body_c == BODY_429
        and hdr_c.get("Retry-After") is not None and Upstream.count >= 1)

print("RESULT =", "PASS" if (ok_a and ok_b and ok_c) else "FAIL", flush=True)
px_a.shutdown()
px_b.shutdown()
px_c.shutdown()
up.shutdown()
raise SystemExit(0 if (ok_a and ok_b and ok_c) else 1)
