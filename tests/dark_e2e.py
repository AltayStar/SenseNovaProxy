# -*- coding: utf-8 -*-
"""深色主题实跑回归：启动真实 exe，用 /__setting_set 切换主题，
ctypes 定位单 UI 宿主窗口 + Pillow 截图，像素级验证网页外观实时套用。

隔离（可与用户正在运行的线上实例并存，不干扰它）：
  1. 复制 exe 到临时目录 + APPDATA 指向临时目录 → 配置/日志隔离；
  2. 在 exe 同目录预写 console_port.json 分配独立端口 → 不会误连线上 8790；
  3. SN_E2E_ISOLATED=1 让测试实例跳过全局单实例互斥锁；
  4. 按「启动前后窗口集合差集」定位本实例窗口，结束只按 PID 清理，
     绝不 taskkill /IM 掉用户的程序。

另含回归断言：深色态主体区近白像素占比必须 < 15%，
防止任何局部被刷成白块（整体亮度断言抓不到局部缺陷）。

运行：python -m tests.dark_e2e
依赖：Pillow（截图）、ctypes（Windows 标准库，定位窗口）
"""
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

try:
    import PIL.Image as Image
except Exception as e:  # pragma: no cover
    sys.stderr.write("需要 Pillow：pip install Pillow （%s）\n" % e)
    sys.exit(2)

import ctypes.wintypes as wt

HERE = os.path.dirname(os.path.abspath(__file__))
MANAGER_HEADER = "X-TradeProxy-Manager"
CONSOLE_PORT = 8790
WINDOW_TITLE = "Trade Proxy"
CONSOLE_PORT_FILE = "SenseNovaProxy.console_port.json"
# 卡片第三行操作按钮区域（相对 1180x860 主窗口），按实际截图尺寸等比缩放。
# 深色态若按钮被刷成白底，该区近白像素占比约 0.76；修复后应接近 0（只剩文字）。
# 单 UI 收敛后截图是网页：改为校验整个主体区，防止任何局部被刷成白块。
# 旧值 (30,226,212,258) 是 WinForms GDI 卡片按钮区，随 GDI 退役已失效。
DARK_WHITE_BOX = (0, 150, 1180, 780)
WHITE_RATIO_LIMIT = 0.15


# ----------------------------- ctypes 窗口/截图 -----------------------------
class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_uint32 * 3)]


_user32 = ctypes.windll.user32
_gdi32 = ctypes.windll.gdi32


def find_native_window(substr, want_pid=None):
    """定位 WinForms 原生窗口：优先按窗口类 WindowsForms* 选中，
    避免误选同名的网页浏览器标签页（其标题也含应用名）。"""
    wins = []

    def _enum(hwnd, _):
        if not _user32.IsWindowVisible(hwnd):
            return True
        length = _user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        cls = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, cls, 256)
        wins.append((hwnd, buf.value, cls.value))
        return True

    EnumWindowsProto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)
    _user32.EnumWindows(EnumWindowsProto(_enum), 0)
    for hwnd, title, cls in wins:
        if "WindowsForms" in cls:
            return hwnd, title, cls, None
    for hwnd, title, cls in wins:
        if substr in title:
            return hwnd, title, cls, None
    return None, None, None, None


def capture_window(hwnd):
    """优先 PrintWindow（不受遮挡影响），失败/全黑则回退 ImageGrab。"""
    r = wt.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    w = r.right - r.left
    h = r.bottom - r.top
    if w <= 0 or h <= 0:
        raise RuntimeError("窗口尺寸异常 %dx%d" % (w, h))
    try:
        hwndDC = _user32.GetWindowDC(hwnd)
        mfcDC = _gdi32.CreateCompatibleDC(hwndDC)
        bmp = _gdi32.CreateCompatibleBitmap(hwndDC, w, h)
        _gdi32.SelectObject(mfcDC, bmp)
        _user32.PrintWindow(hwnd, mfcDC, 2)
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        buf = ctypes.create_string_buffer(w * h * 4)
        _gdi32.GetDIBits(mfcDC, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
        _gdi32.DeleteObject(bmp)
        _gdi32.DeleteDC(mfcDC)
        _user32.ReleaseDC(hwnd, hwndDC)
        if _avg(img) < 4:  # PrintWindow 在某些环境返回全黑，回退
            raise RuntimeError("PrintWindow 返回全黑")
        return img
    except Exception as e:
        from PIL import ImageGrab
        box = (r.left, r.top, r.right, r.bottom)
        return ImageGrab.grab(box).convert("RGB")


def _avg(img):
    px = img.convert("RGB")
    w, h = px.size
    s = 0.0
    n = 0
    step = max(1, w // 120)
    for y in range(0, h, max(1, h // 80)):
        for x in range(0, w, step):
            rr, gg, bb = px.getpixel((x, y))
            s += 0.299 * rr + 0.587 * gg + 0.114 * bb
            n += 1
    return s / max(1, n)


def _diff(a, b):
    pa = a.convert("RGB")
    pb = b.convert("RGB").resize(pa.size)
    w, h = pa.size
    changed = 0
    n = 0
    step = max(1, w // 100)
    for y in range(0, h, max(1, h // 60)):
        for x in range(0, w, step):
            ra, ga, ba = pa.getpixel((x, y))
            rb, gb, bb = pb.getpixel((x, y))
            la = 0.299 * ra + 0.587 * ga + 0.114 * ba
            lb = 0.299 * rb + 0.587 * gb + 0.114 * bb
            if abs(la - lb) > 24:
                changed += 1
            n += 1
    return changed / max(1, n)


def _white_ratio(img):
    """深色态主体区「近白像素」占比。

    防止任何局部被刷成白块（原 GDI 时代是卡片按钮区，单 UI 收敛后覆盖整个主体）。
    整体亮度/像素变化率抓不到这种局部缺陷。
    """
    w, h = img.size
    sx, sy = w / 1180.0, h / 860.0
    box = tuple(int(v * (sx if i % 2 == 0 else sy))
                for i, v in enumerate(DARK_WHITE_BOX))
    crop = img.convert("RGB").crop(box)
    raw = crop.tobytes()          # RGB，兼容 Pillow 11/13，避免 getdata 弃用警告
    near_white = sum(1 for i in range(0, len(raw), 3)
                     if raw[i] >= 235 and raw[i + 1] >= 235 and raw[i + 2] >= 235)
    return near_white / max(1, len(raw) // 3)


def port_owner_pid(port):
    """由监听端口反查进程 PID（Windows netstat -ano，无新增依赖）。

    PyInstaller onefile 的 UI 跑在 launcher 的子进程里，Popen 返回的 PID 不是
    窗口 PID；但控制台端口是本测试实例独占的，端口属主 PID 必定等于窗口 PID。
    """
    try:
        out = subprocess.check_output(["netstat", "-ano", "-p", "TCP"],
                                      stderr=subprocess.DEVNULL, timeout=10)
        for line in out.decode("utf-8", "replace").splitlines():
            parts = line.split()
            if (len(parts) >= 5 and parts[3].upper() == "LISTENING"
                    and parts[1].endswith(":%d" % port)):
                return int(parts[4])
    except Exception:
        pass
    return None


def list_winforms_windows():
    """枚举当前可见的 WinForms 窗口，返回 {hwnd: pid}。

    窗口归属由 port_owner_pid() 给出的 PID 精确判定，不用「启动前后差集」：
    另一个实例若在采集基线之后才显示窗口，差集会把它误判成新窗口。
    """
    out = {}
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)

    def _cb(hwnd, _):
        if _user32.IsWindowVisible(hwnd):
            cls = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(hwnd, cls, 256)
            if "WindowsForms" in cls.value:
                pid = wt.DWORD()
                _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                out[hwnd] = pid.value
        return True

    _user32.EnumWindows(proto(_cb), 0)
    return out


# ----------------------------- HTTP 助手 -----------------------------
def _get(url, token="", timeout=10):
    req = urllib.request.Request(url, headers={MANAGER_HEADER: token} if token else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _post(url, token, data, timeout=10):
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers={"Content-Type": "application/json", MANAGER_HEADER: token},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _fetch_token(base):
    html = _get(base + "/")
    m = re.search(r"const\s+MGR\s*=\s*'([0-9a-fA-F]+)'", html)
    if not m:
        raise RuntimeError("未能从页面提取 manager token")
    return m.group(1)


def _wait_root(base, timeout=10):
    """探测控制台是否就绪：根路径 / 不受 manager 限制，可直接 GET。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            html = _get(base + "/")
            if "MGR" in html or "Trade" in html:
                return True
        except Exception:
            time.sleep(0.5)
    return False


# ----------------------------- 主流程 -----------------------------
def locate_exe():
    cands = [
        os.environ.get("SN_EXE"),
        os.path.join(HERE, "..", "..", "程序", "SenseNovaProxy.exe"),
        os.path.join(HERE, "..", "程序", "SenseNovaProxy.exe"),
        r"D:\迅雷下载\Workbuddy\SenseNovaProxy\程序\SenseNovaProxy.exe",
    ]
    for c in cands:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    raise RuntimeError("找不到 SenseNovaProxy.exe，请用 SN_EXE 环境变量指定")


def main():
    results = []
    run_dir = tempfile.mkdtemp(prefix="sn_dark_e2e_")
    shots_dir = os.path.join(HERE, "dark_e2e_shots")
    os.makedirs(shots_dir, exist_ok=True)
    appdata = os.path.join(run_dir, "appdata")
    os.makedirs(appdata, exist_ok=True)
    exe_src = locate_exe()
    exe_dst = os.path.join(run_dir, "SenseNovaProxy.exe")
    shutil.copy2(exe_src, exe_dst)

    # 隔离三件套：独立端口 + APPDATA + 单实例隔离开关。
    # 测试实例由此能与用户正在运行的线上实例并存：既不能 taskkill /IM 掉
    # 用户程序，也不能连到线上 8790 误改它的设置（端口文件落在 exe 同目录）。
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    e2e_port = sock.getsockname()[1]
    sock.close()
    with open(os.path.join(run_dir, CONSOLE_PORT_FILE), "w", encoding="utf-8") as f:
        json.dump({"console_port": e2e_port}, f)

    env = os.environ.copy()
    env["APPDATA"] = appdata
    env["SN_E2E_ISOLATED"] = "1"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"

    proc = subprocess.Popen([exe_dst], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # 1) 先等本实例独占的独立端口就绪（绝不回退到线上 8790）
        base = "http://127.0.0.1:%d" % e2e_port
        port_ok = _wait_root(base, 20)
        results.append(("独立控制台端口就绪 (%s)" % base, port_ok))
        if not port_ok:
            raise RuntimeError("测试实例独立端口未就绪：%s" % base)

        # 2) 由端口属主 PID 精确定位本实例窗口。线上实例与浏览器标签页同名，
        #    按标题/类先到先得或按差集都会抓错；端口属主是唯一可靠判据。
        owner_pid, hwnd, wcls = None, None, ""
        for _ in range(120):
            if owner_pid is None:
                owner_pid = port_owner_pid(e2e_port)
            if owner_pid:
                cur = list_winforms_windows()
                own = [h for h, p in cur.items() if p == owner_pid]
                if own:
                    sized = []
                    for h in own:
                        r = wt.RECT()
                        _user32.GetWindowRect(h, ctypes.byref(r))
                        sized.append(((r.right - r.left) *
                                      (r.bottom - r.top), h))
                    sized.sort(reverse=True)
                    hwnd, wcls = sized[0][1], "WindowsForms*"
                    break
            time.sleep(0.5)
        results.append(("测试实例 WinForms 窗口出现 (class=%s pid=%s)"
                        % (wcls, owner_pid), hwnd is not None))
        if not hwnd:
            cur = list_winforms_windows()
            raise RuntimeError(
                "未检测到本测试实例(端口=%s 属主PID=%s)的窗口；当前窗口PID=%s"
                % (e2e_port, owner_pid, sorted(set(cur.values()))))

        token = _fetch_token(base)
        results.append(("提取 manager token", bool(token)))

        def bring_shot(name):
            _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            _user32.SetForegroundWindow(hwnd)
            time.sleep(0.8)
            img = capture_window(hwnd)
            path = os.path.join(shots_dir, name)
            img.save(path)
            return img, path

        def set_theme(theme, accent=None, scale=None):
            _post(base + "/__setting_set", token, {"key": "theme", "value": theme})
            if accent:
                _post(base + "/__setting_set", token, {"key": "accent_color", "value": accent})
            if scale:
                _post(base + "/__setting_set", token, {"key": "font_scale", "value": scale})
            # 等至少两个刷新周期（1.5s/次）让网页 refresh() 触发 applyAppearance()
            time.sleep(3.5)
            st = json.loads(_get(base + "/__state?sel=", token))
            return st.get("settings", {})

        # 3) 默认应为浅色
        img_light, p_light = bring_shot("shot_light.png")
        lum_light = _avg(img_light)
        results.append(("浅色启动亮度>=170 (实际 %.1f)" % lum_light, lum_light >= 170))

        # 4) 切深色，实时套用
        s_dark = set_theme("dark", accent="#FF3B30", scale=120)
        img_dark, p_dark = bring_shot("shot_dark.png")
        lum_dark = _avg(img_dark)
        results.append(("服务侧 theme=dark 已生效", s_dark.get("theme") == "dark"))
        results.append(("服务侧 accent=#FF3B30 已生效", s_dark.get("accent_color") == "#FF3B30"))
        results.append(("服务侧 font_scale=120 已生效", s_dark.get("font_scale") == 120))
        results.append(("深色亮度<=90 (实际 %.1f)" % lum_dark, lum_dark <= 90))
        # 深色态主体区不得出现大面积白块（整体亮度/像素变化率抓不到局部缺陷）
        white_dark = _white_ratio(img_dark)
        results.append(("深色态主体区无白块 (近白占比 %.1f%% < %.0f%%)"
                        % (white_dark * 100, WHITE_RATIO_LIMIT * 100),
                        white_dark < WHITE_RATIO_LIMIT))
        diff_ld = _diff(img_light, img_dark)
        results.append(("浅->深 像素变化>=25%% (实际 %.1f%%)" % (diff_ld * 100), diff_ld >= 0.25))

        # 5) 切回浅色，验证双向实时套用
        s_back = set_theme("light", accent="#5B6FED", scale=100)
        img_back, p_back = bring_shot("shot_revert.png")
        lum_back = _avg(img_back)
        results.append(("服务侧 theme=light 已回退", s_back.get("theme") == "light"))
        results.append(("回退后亮度>=170 (实际 %.1f)" % lum_back, lum_back >= 170))
        diff_dl = _diff(img_dark, img_back)
        results.append(("深->浅 像素变化>=25%% (实际 %.1f%%)" % (diff_dl * 100), diff_dl >= 0.25))

        print("截图已保存：")
        for p in (p_light, p_dark, p_back):
            print("  - %s" % p)
    finally:
        try:
            proc.terminate()
        except Exception:
            pass
        # 仅按 PID 精确清理本测试进程树，绝不 taskkill /IM 掉用户正在运行的线上实例
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(proc.pid), "/T"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        try:
            shutil.rmtree(run_dir, ignore_errors=True)
        except Exception:
            pass

    print("\n=== 深色主题实跑回归结果 ===")
    ok = True
    for name, passed in results:
        print("%s %s" % ("[PASS]" if passed else "[FAIL]", name))
        ok = ok and passed
    print("\n总计 %d 项，%s" % (len(results), "全部通过" if ok else "存在失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
