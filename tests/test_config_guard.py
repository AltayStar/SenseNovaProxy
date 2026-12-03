# -*- coding: utf-8 -*-
"""验证：自动恢复恒为 False（永不自动启动）＋ 运行时禁止修改/删除配置。

不连接真实上游，配置读写全部重定向到临时目录。从项目根目录运行：
    python -m tests.test_config_guard
"""
import io
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import trade_proxy_app as app

app.cfg.HOME_OVERRIDE = tempfile.mkdtemp(prefix="snproxy_guard_")
pid = "guard01"
profile = {
    "id": pid, "name": "GUARD", "port": 18995,
    "endpoint_type": "chat",
    "upstream": "https://token.sensenova.cn/v1/chat/completions",
    "model": "glm-5.3", "api_key": "k", "timeout": 30,
    "retry_timeout": 30,
    "test_prompt": "", "test_image_url": "", "test_options": "{}",
}

# 故意在文件里写 auto_restore=true / running=[pid]，程序必须忽略
store = os.path.join(app.cfg.HOME_OVERRIDE, "SenseNovaProxy.profiles.json")
with io.open(store, "w", encoding="utf-8") as f:
    f.write(json.dumps({"profiles": [profile],
                        "auto_restore": True, "running": [pid]},
                       ensure_ascii=False))

app.load_store()
print("1 load_store 后 auto_restore =", app.SETTINGS["auto_restore"],
      "(应为 False)", flush=True)
ok1 = app.SETTINGS["auto_restore"] is False

app.save_store()
with io.open(store, encoding="utf-8") as f:
    written = json.load(f)
print("2 save_store 写回 auto_restore =", written["auto_restore"],
      "(应为 False)", flush=True)
ok2 = written["auto_restore"] is False

# 模拟「配置正在运行」
class _Inst:
    def stop(self):
        pass

app.INSTANCES[pid] = _Inst()
err_save = err_del = ""
try:
    app.save_profile({"id": pid, "name": "改名", "port": 18995,
                      "endpoint_type": "chat",
                      "upstream": profile["upstream"], "model": "glm-5.3",
                      "api_key": "k", "timeout": 30,
                      "test_prompt": "", "test_image_url": "",
                      "test_options": "{}"})
except Exception as e:
    err_save = str(e)
try:
    app.delete_profile(pid)
except Exception as e:
    err_del = str(e)
print("3 运行中修改被拒:", err_save, flush=True)
print("4 运行中删除被拒:", err_del, flush=True)
ok3 = "请先停止" in err_save
ok4 = "请先停止" in err_del

# 停止后应放行
app.INSTANCES.pop(pid, None)
ok5 = ok6 = False
try:
    app.save_profile({"id": pid, "name": "改名OK", "port": 18995,
                      "endpoint_type": "chat",
                      "upstream": profile["upstream"], "model": "glm-5.3",
                      "api_key": "k", "timeout": 30,
                      "test_prompt": "", "test_image_url": "",
                      "test_options": "{}"})
    ok5 = True
except Exception as e:
    print("5 停止后修改仍失败:", e, flush=True)
try:
    app.delete_profile(pid)
    ok6 = True
except Exception as e:
    print("6 停止后删除仍失败:", e, flush=True)
print("5 停止后修改放行 =", ok5, " 6 停止后删除放行 =", ok6, flush=True)

ok = ok1 and ok2 and ok3 and ok4 and ok5 and ok6
print("RESULT =", "PASS" if ok else "FAIL", flush=True)
raise SystemExit(0 if ok else 1)
