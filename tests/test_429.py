# -*- coding: utf-8 -*-
"""本地模拟上游 429，验证 Retry-After / X-RateLimit-* 透传与日志（不消耗真实积分）"""
import json, os, sys, threading, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import trade_proxy_app as app

UP_PORT = 18997
PX_PORT = 18998
BODY = b'{"error":{"message":"inference exceeds tpm/tpm limit","request_id":"mock-429"}}'


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("Retry-After", "7")
        self.send_header("X-RateLimit-Remaining-Tokens", "0")
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)


up = HTTPServer(("127.0.0.1", UP_PORT), Upstream)
threading.Thread(target=up.serve_forever, daemon=True).start()

profile = {
    "name": "429TEST", "port": PX_PORT, "endpoint_type": "chat",
    "upstream": "http://127.0.0.1:%d/v1/chat/completions" % UP_PORT,
    "model": "mock", "api_key": "k", "timeout": 1,
    "retry_timeout": 1,  # 重试预算 1s，避免测试客户端超时
}
handler = app.make_proxy_handler(profile)
px = app.Server(("127.0.0.1", PX_PORT), handler)
threading.Thread(target=px.serve_forever, daemon=True).start()

req = urllib.request.Request(
    "http://127.0.0.1:%d/v1/chat/completions" % PX_PORT,
    data=json.dumps({"model": "x", "messages": [{"role": "user", "content": "hi"}],
                     "stream": False}).encode("utf-8"),
    method="POST", headers={"Content-Type": "application/json",
                            "Authorization": "Bearer dummy"})
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    r = op.open(req, timeout=15)
    code, hdrs, body = r.status, r.headers, r.read()
except urllib.error.HTTPError as e:
    code, hdrs, body = e.code, e.headers, e.read()

print("status      =", code)
print("Retry-After =", hdrs.get("Retry-After"))
print("RateLimit   =", hdrs.get("X-RateLimit-Remaining-Tokens"))
print("body_match  =", body == BODY)
hits = [x for x in app.LOGS if "上游 429" in x]
print("log_lines   =", len(hits))
for x in hits:
    print("  ", x[:200])

ok = (code == 429 and hdrs.get("Retry-After") == "7"
      and hdrs.get("X-RateLimit-Remaining-Tokens") == "0"
      and body == BODY and len(hits) >= 1)
print("RESULT =", "PASS" if ok else "FAIL")

px.shutdown(); up.shutdown()
raise SystemExit(0 if ok else 1)
