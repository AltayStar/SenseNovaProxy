# -*- coding: utf-8 -*-
"""端到端验证（修复后）：V11.22 → 自动更新 V11.23 → 自动重启"""
import hashlib, io, json, os, re, subprocess, time, urllib.request

_SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 源码/
BASE = os.path.dirname(_SRC)                                        # SenseNovaProxy/
PROG = os.path.join(BASE, "程序")
UPD = os.path.join(BASE, "更新")
HIST = os.path.join(BASE, "更新历史")
EXE = os.path.join(PROG, "SenseNovaProxy.exe")
PKG = os.path.join(_SRC, "dist", "SenseNovaProxy.exe")
_m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"',
               io.open(os.path.join(_SRC, "sn_config.py"),
                       encoding="utf-8").read())
EXPECT_VER = _m.group(1) if _m else "V11.29"


def md5(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


before = md5(EXE)
print("before md5   =", before, flush=True)
print("pkg md5      =", md5(PKG), flush=True)
subprocess.call(["taskkill", "/F", "/IM", "SenseNovaProxy.exe"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(0.6)
subprocess.Popen([EXE], cwd=PROG)

op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _manager_token():
    # 管理令牌每次启动随机生成并注入 Web 面板；同源子进程的服务端也用同一值，
    # 从 / 提取 const MGR='...' 即可（无需硬编码，也不依赖进程外共享）。
    try:
        html = op.open(urllib.request.Request("http://127.0.0.1:8790/"),
                       timeout=2).read().decode("utf-8", "replace")
        m = re.search(r"const MGR='([0-9a-fA-F]+)'", html)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


ver, after = None, None
t0 = time.time()
while time.time() - t0 < 35:
    after = md5(EXE) if os.path.isfile(EXE) else None
    tok = _manager_token()
    if not tok:
        time.sleep(1)
        continue
    try:
        req = urllib.request.Request("http://127.0.0.1:8790/__state",
                                     headers={"X-TradeProxy-Manager": tok})
        d = json.loads(op.open(req, timeout=2).read())
        ver = (d.get("build") or {}).get("version")
        if ver == EXPECT_VER:
            break
    except Exception:
        pass
    time.sleep(1)

print("after md5    =", after, flush=True)
print("version      =", ver, flush=True)
print(".old cleaned =", not os.path.isfile(EXE + ".old"), flush=True)
print("更新/ 剩余   =", os.listdir(UPD), flush=True)
print("更新历史/    =", os.listdir(HIST), flush=True)
logp = os.path.join(HIST, "update.log")
print("update.log   =", open(logp, encoding="utf-8").read().strip().replace("\n", " | ")
      if os.path.isfile(logp) else "(缺失)", flush=True)
print("配置仍在     =", sorted(f for f in os.listdir(PROG) if f.endswith(".json")), flush=True)
err = os.path.join(PROG, "native_error.txt")
print("native_error.txt 新增 =", os.path.isfile(err), flush=True)

ok = (ver == EXPECT_VER and after == md5(PKG)
      and not os.path.isfile(EXE + ".old")
      and not os.path.isfile(os.path.join(UPD, "version.json")))
print("RESULT =", "PASS" if ok else "FAIL", flush=True)
subprocess.call(["taskkill", "/F", "/IM", "SenseNovaProxy.exe"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
raise SystemExit(0 if ok else 1)
