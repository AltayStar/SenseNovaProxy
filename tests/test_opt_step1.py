# -*- coding: utf-8 -*-
"""第 1 步优化的针对性回归（本地 HTTP / 纯函数，不连接真实上游）。

运行：python -m tests.test_opt_step1
"""
import io
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import trade_proxy_app as app

BASE_PORT = 18905
results = {}

# ① DEFAULTS 不再内置明文 Key
results["no_plaintext_key"] = (app.DEFAULTS.get("api_key") == "")

# ② 模型表补上官方文档的 glm-5.3
results["glm53_in_models"] = ("glm-5.3" in app.ENDPOINTS["chat"]["models"])

# ③ normalize 拒绝空 api_key、接受非空
base = {"name": "T", "upstream": "https://token.sensenova.cn/v1/chat/completions",
        "model": "glm-5.3", "api_key": "k", "port": 18910,
        "endpoint_type": "chat", "timeout": 30, "retry_timeout": 30,
        "test_prompt": "", "test_image_url": "", "test_options": "{}"}
rejected = accepted = False
try:
    d = dict(base); d["api_key"] = ""
    app.normalize(d)
except ValueError as e:
    # 提示文案改为可读的「API Key 不能为空」，断言同时兼容旧写法
    rejected = ("api_key" in str(e)) or ("API Key" in str(e))
try:
    app.normalize(dict(base))
    accepted = True
except Exception:
    pass
results["api_key_required"] = rejected and accepted

# ④ state().url 使用 upstream 的真实 path（自定义路径）
app.cfg.HOME_OVERRIDE = tempfile.mkdtemp(prefix="opt1_")
app.PROFILES[:] = [dict(base, id="opt1", port=18910,
                     upstream="https://example.invalid/custom/v2/chat")]
app.INSTANCES.clear()
app.SETTINGS.clear()
app.SETTINGS.update({"auto_restore": False, "running": []})
srv = app.Server(("127.0.0.1", BASE_PORT), app.ConsoleHandler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(path, raw, ctype="application/json"):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (BASE_PORT, path),
                                 data=raw, method="POST",
                                 headers={"Content-Type": ctype,
                                          "Content-Length": str(len(raw)),
                                          "X-TradeProxy-Manager": app.MANAGER_VALUE})
    try:
        r = op.open(req, timeout=10)
        return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


state_req = urllib.request.Request(
    "http://127.0.0.1:%d/__state" % BASE_PORT,
    headers={"X-TradeProxy-Manager": app.MANAGER_VALUE})
state = json.loads(op.open(state_req, timeout=10).read().decode("utf-8"))
urls = [q.get("url") for q in state.get("profiles", [])]
results["state_url_real_path"] = bool(
    urls and urls[0].endswith("/custom/v2/chat"))
print("state url =", urls, flush=True)

# ⑤ 控制台请求体上限 → 413
code_big, body_big = post("/__log", b"x" * (1024 * 1024 + 10))
results["body_limit_413"] = (code_big == 413 and "请求体过大" in body_big)
print("big body →", code_big, body_big[:80], flush=True)

# ⑥ 控制台统一异常兜底 → 500 结构化响应，而不是断连
import sn_console as console
_orig = console.start_profiles


def _boom(*a, **kw):
    raise RuntimeError("mock endpoint failure")


console.start_profiles = _boom
try:
    code_err, body_err = post("/__start", json.dumps({"ids": []}).encode())
finally:
    console.start_profiles = _orig
results["endpoint_error_500"] = (code_err == 500 and
                                 '"ok": false' in body_err.replace('"ok":false', '"ok": false'))
print("endpoint error →", code_err, body_err[:90], flush=True)

# ⑦ 更新包 PE 校验代码存在（端到端替换涉及进程重启，本用例只做静态存在性检查）
src = io.open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "sn_updater.py"), encoding="utf-8").read()
results["pkg_pe_check_present"] = ('head != b"MZ"' in src and
                                   "更新包无效，跳过" in src)

for k, v in results.items():
    print("%s=%s" % (k, v), flush=True)
ok = all(results.values())
print("RESULT =", "PASS" if ok else "FAIL", flush=True)
srv.shutdown()
raise SystemExit(0 if ok else 1)
