# -*- coding: utf-8 -*-
"""启动源码，枚举 Win32 控件几何，验证：1) 首卡不被 header 遮挡 2) 一行两个配置项"""
import ctypes, subprocess, sys, time, os
from ctypes import wintypes
user32 = ctypes.windll.user32
EnumWindows = user32.EnumWindows
EnumChildWindows = user32.EnumChildWindows
GetWindowTextW = user32.GetWindowTextW
GetClassNameW = user32.GetClassNameW
GetWindowRect = user32.GetWindowRect
IsWindowVisible = user32.IsWindowVisible
GetWindowThreadProcessId = user32.GetWindowThreadProcessId
GetParent = user32.GetParent
WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
CHILDPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.dirname(HERE)
BASE = os.path.dirname(_SRC)
EXE = os.path.join(BASE, "程序", "SenseNovaProxy.exe")
USE_EXE = "--exe" in sys.argv

subprocess.call(["taskkill", "/F", "/IM", "SenseNovaProxy.exe"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def exe_pids():
    out = subprocess.check_output(
        ["tasklist", "/FI", "IMAGENAME eq SenseNovaProxy.exe", "/FO", "CSV", "/NH"]
    ).decode("gbk", "ignore")
    s = set()
    for line in out.strip().splitlines():
        q = line.split('","')
        if len(q) >= 2:
            try: s.add(int(q[1].strip('"')))
            except Exception: pass
    return s

log = open(os.path.join(HERE, "src_v1111.log"), "w", encoding="utf-8", buffering=1)
if USE_EXE:
    p = subprocess.Popen([EXE], cwd=os.path.dirname(EXE))
else:
    p = subprocess.Popen([sys.executable, "trade_proxy_app.py"], cwd=HERE,
                         stdout=log, stderr=subprocess.STDOUT)
print("%s pid = %s" % ("exe" if USE_EXE else "src", p.pid), flush=True)

def find_main():
    found = []
    # onefile 模式下窗口属于解压后的子进程，必须用全部同名 PID 匹配
    pids = exe_pids() if USE_EXE else {p.pid}
    @WNDENUMPROC
    def cb(hwnd, lp):
        pid = wintypes.DWORD()
        GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and IsWindowVisible(hwnd):
            b = ctypes.create_unicode_buffer(256)
            GetWindowTextW(hwnd, b, 256)
            if b.value.strip() == "Trade Proxy":
                r = wintypes.RECT(); GetWindowRect(hwnd, ctypes.byref(r))
                found.append((hwnd, r))
        return True
    EnumWindows(cb, 0)
    return found[0] if found else None

main = None
t0 = time.time()
while time.time() - t0 < 20:
    main = find_main()
    if main: break
    time.sleep(0.3)
if not main:
    print("NO WINDOW (src still alive=%s)" % (p.poll() is None), flush=True)
    raise SystemExit(2)
time.sleep(2.0)   # 等 refresh 建卡片
hwnd, wr = main
print("MAIN scr=(%d,%d,%d,%d)" % (wr.left, wr.top, wr.right, wr.bottom), flush=True)

rows = []
@CHILDPROC
def cb2(h, lp):
    t = ctypes.create_unicode_buffer(512); GetWindowTextW(h, t, 512)
    c = ctypes.create_unicode_buffer(256); GetClassNameW(h, c, 256)
    r = wintypes.RECT(); GetWindowRect(h, ctypes.byref(r))
    rows.append(dict(h=h, par=GetParent(h), cls=c.value, text=t.value,
                     L=r.left, T=r.top, R=r.right, B=r.bottom,
                     w=r.right-r.left, ht=r.bottom-r.top))
    return True
EnumChildWindows(hwnd, cb2, 0)

panels = [x for x in rows if x["cls"].startswith("WindowsForms10.Window.8")
          and x["par"] == hwnd]
print("\n--- 顶层面板 (parent=MAIN) ---", flush=True)
for x in sorted(panels, key=lambda z: z["T"]):
    print("  scr=(%4d,%4d,%4d,%4d) %4dx%-4d" % (x["L"],x["T"],x["R"],x["B"],x["w"],x["ht"]), flush=True)

cards = [x for x in rows if x["cls"].startswith("WindowsForms10.Window.8")
         and 400 <= x["w"] <= 700 and 88 <= x["ht"] <= 130]
print("\n--- 卡片容器 (共 %d) ---" % len(cards), flush=True)
for x in sorted(cards, key=lambda z: (z["T"], z["L"])):
    print("  hwnd=%s scr=(%4d,%4d,%4d,%4d) %dx%d" %
          (x["h"],x["L"],x["T"],x["R"],x["B"],x["w"],x["ht"]), flush=True)

# 判定 1：一行两个
buckets = {}
for x in cards:
    buckets.setdefault(x["T"], []).append(x)
print("\n--- 行分布 ---", flush=True)
two_per_row = True
for t in sorted(buckets):
    n = len(buckets[t])
    print("  y=%d : %d 张卡片, x=%s" % (t, n, [c["L"] for c in sorted(buckets[t],key=lambda z:z["L"])]), flush=True)
    if n != 2: two_per_row = False

# 工具栏按钮（验证只剩 添加配置 / 启动全部 / 齿轮图标，且齿轮贴右）
bars = [x for x in panels if x["ht"] == 52]
if bars:
    bh = bars[0]["h"]
    btns = [x for x in rows if x["par"] == bh and
            x["cls"].startswith("WindowsForms10.")]
    print("\n--- 工具栏控件 ---", flush=True)
    for x in sorted(btns, key=lambda z: z["L"]):
        kind = x["cls"].split(".")[1] if "." in x["cls"] else x["cls"]
        print("  %-8s text=%-18s scr_x=%4d..%-4d" %
              (kind[:8], (x["text"] or "")[:18], x["L"], x["R"]), flush=True)

# 判定 2：首卡是否被顶部区遮挡（标题行 + 工具栏）
tops = [x for x in panels if x["ht"] in (52, 54)]
hb = max([x["B"] for x in tops], default=wr.top)
first_t = min([x["T"] for x in cards], default=0)
print("\n--- 遮挡判定 ---", flush=True)
print("  顶部区底缘 screen y = %d ; 首卡顶缘 screen y = %d ; 差值 = %d px" %
      (hb, first_t, first_t - hb), flush=True)
clear = first_t >= hb

# 判定 3：第一张卡片内部（端口 / cboType 8px 间隙保留）
if cards:
    c0 = sorted(cards, key=lambda z:(z["T"],z["L"]))[0]
    inner = [x for x in rows if x["par"] == c0["h"]]
    print("\n--- 首卡内部控件 (card 相对 x) ---", flush=True)
    for x in sorted(inner, key=lambda z:(z["T"], z["L"])):
        print("   %-10s text=%-16s relx=%4d..%-4d rely=%3d  (scr %4d,%4d)" %
              (x["cls"].split(".")[1][:10], (x["text"] or "")[:16],
               x["L"]-c0["L"], x["R"]-c0["L"], x["T"]-c0["T"], x["L"], x["T"]), flush=True)

print("\n=== RESULT ===", flush=True)
print("TWO_PER_ROW =", two_per_row, flush=True)
print("FIRST_CARD_CLEAR_OF_HEADER =", clear, flush=True)
print("PASS =", two_per_row and clear and len(cards) >= 2, flush=True)
raise SystemExit(0)
