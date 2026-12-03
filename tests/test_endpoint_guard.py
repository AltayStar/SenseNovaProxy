# -*- coding: utf-8 -*-
"""第 2 步：管理端点访问控制与非法输入回归（本地 HTTP，不碰真实上游）。

运行：python -m tests.test_endpoint_guard
注意：绝不发送带标记的 /__exit —— 那会真的退出进程。
"""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import trade_proxy_app as app

HDR = "X-TradeProxy-Manager"
VAL = app.MANAGER_VALUE
app.cfg.HOME_OVERRIDE = tempfile.mkdtemp(prefix="guard2_")
app.PROFILES[:] = []
app.INSTANCES.clear()
app.SETTINGS.clear()
app.SETTINGS.update({"auto_restore": False, "running": []})

# 端口交给系统分配：固定端口在多轮连续跑时会撞上 TIME_WAIT，
# 导致 ConnectionAbortedError 这种与被测逻辑无关的偶发失败。
srv = app.Server(("127.0.0.1", 0), app.ConsoleHandler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def req(path, obj=None, marked=True, raw=None):
    body = raw if raw is not None else (
        json.dumps(obj).encode("utf-8") if obj is not None else None)
    headers = {"Content-Type": "application/json"}
    if marked:
        headers[HDR] = VAL
    r = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path),
                               data=body, method="POST" if body is not None else "GET",
                               headers=headers)
    # Windows 回环短连接在连续串行跑时偶发 TIME_WAIT/RST（WinError 10053），
    # 与被测逻辑无关：仅对连接层异常重试，业务响应与断言语义完全不变。
    transient = (ConnectionAbortedError, ConnectionResetError, TimeoutError)
    last = None
    for attempt in range(3):
        try:
            resp = op.open(r, timeout=10)
            return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except transient as e:
            last = e
            time.sleep(0.05 * (attempt + 1))
    raise last


r = {}
# 无标记请求必须被拒（含最危险的 /__exit）
r["no_mark_state_403"] = req("/__state", marked=False)[0] == 403
r["no_mark_save_403"] = req("/__save", {"name": "X"}, marked=False)[0] == 403
r["no_mark_exit_403"] = req("/__exit", {}, marked=False)[0] == 403
r["no_mark_delete_403"] = req("/__delete", {"id": "x"}, marked=False)[0] == 403
print("no_mark_exit =", req("/__exit", {}, marked=False), flush=True)

# 开放入口仍可用
r["panel_open"] = req("/")[0] == 200
r["health_open"] = req("/health")[0] == 200
c_state, b_state = req("/__state")
r["marked_state_200"] = (c_state == 200 and "profiles" in json.loads(b_state))

# 带标记但非法输入 → 结构化错误，不崩
c_bad, b_bad = req("/__save", {"name": "", "upstream": "",
                               "model": "", "api_key": ""})
r["bad_save_400"] = (c_bad == 400 and "ok" in b_bad)
print("bad_save =", c_bad, b_bad[:100], flush=True)

c_ids, b_ids = req("/__start", {"ids": "notalist"})
r["bad_ids_no_crash"] = (c_ids == 200 and "results" in b_ids)
c_del, _ = req("/__delete", {"id": "nonexistent"})
r["bad_delete_no_crash"] = (c_del == 200)
c_log, _ = req("/__log", {"message": "guard-test"})
r["marked_log_ok"] = (c_log == 200)

for k, v in r.items():
    print("%s=%s" % (k, v), flush=True)
ok = all(r.values())
print("RESULT =", "PASS" if ok else "FAIL", flush=True)
srv.shutdown()
srv.server_close()   # 显式释放端口，避免串行跑时 TIME_WAIT 撞车导致 ConnectionAbortedError
raise SystemExit(0 if ok else 1)
