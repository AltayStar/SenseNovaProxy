# -*- coding: utf-8 -*-
"""双端真实界面对比截图：Web(playwright/Edge) + WinForms(ctypes PrintWindow)。

对当前正在运行的实例截 dark / light 两态，最后用 finally 恢复原主题。
不新增/删除配置，不启停服务，不改其它设置。
产物：SenseNovaProxy/界面对比/{web,exe}_{dark,light}.png
"""
import ctypes
import ctypes.wintypes as wt
import io
import json
import os
import sys
import time

from playwright.sync_api import sync_playwright

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dark_e2e import capture_window  # noqa: E402

_user32 = ctypes.windll.user32

OUT = r"D:\迅雷下载\Workbuddy\SenseNovaProxy\界面对比"
SETTINGS = r"D:\迅雷下载\Workbuddy\SenseNovaProxy\程序\settings.json"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
URL = "http://127.0.0.1:8790/"


def window_size(hwnd):
    r = wt.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    return (r.right - r.left, r.bottom - r.top)


def native_hwnd():
    wins = []
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)

    def _enum(hwnd, _):
        if not _user32.IsWindowVisible(hwnd):
            return True
        n = _user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 1)
        _user32.GetWindowTextW(hwnd, buf, n + 1)
        cls = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, cls, 256)
        r = wt.RECT()
        _user32.GetWindowRect(hwnd, ctypes.byref(r))
        area = (r.right - r.left) * (r.bottom - r.top)
        wins.append((hwnd, buf.value, cls.value, area))
        return True

    _user32.EnumWindows(proto(_enum), 0)
    cands = [w for w in wins if "WindowsForms" in w[2] and w[1]]
    for w in cands:
        print("  候选窗口: %r / %s / area=%d" % (w[1], w[2], w[3]))
    if not cands:
        raise RuntimeError("未找到 WinForms 窗口")
    cands.sort(key=lambda x: x[3], reverse=True)
    return cands[0][0]


def main():
    os.makedirs(OUT, exist_ok=True)
    orig = json.load(io.open(SETTINGS, encoding="utf-8")).get("theme", "light")
    print("原主题:", orig)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=EDGE, headless=True,
            args=["--no-sandbox", "--disable-gpu"])
        page = browser.new_page(
            viewport={"width": 1180, "height": 860}, device_scale_factor=1)
        page.goto(URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_function(
            "document.getElementById('list') && "
            "document.getElementById('list').children.length > 0",
            timeout=15000)
        token = page.evaluate("() => (typeof MGR !== 'undefined' ? MGR : '')")
        print("manager token:", (token[:8] + "...") if token else "<空>")
        hwnd = native_hwnd()
        was_min = bool(_user32.IsIconic(hwnd))
        if was_min:
            print("  主窗口处于最小化 → 临时还原用于截图（结束后重新最小化）")
            _user32.ShowWindow(hwnd, 9)   # SW_RESTORE
            time.sleep(1.5)
        print("  选定窗口 hwnd=%s 尺寸=%s" % (hwnd, window_size(hwnd)))

        def set_theme(v):
            r = page.evaluate("""async (arg) => {
                const [v, t] = arg;
                const res = await fetch('/__setting_set', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json',
                              'X-TradeProxy-Manager': t},
                    body: JSON.stringify({key: 'theme', value: v})});
                return await res.json();
            }""", [v, token])
            print("  切换主题 ->", v, "ok=", r.get("ok"))
            time.sleep(2.4)  # 双端 1500ms 轮询 + 重绘余量

        def shot(tag):
            page.screenshot(path=os.path.join(OUT, "web_%s.png" % tag))
            img = capture_window(hwnd)
            img.save(os.path.join(OUT, "exe_%s.png" % tag))
            print("  已保存 web_%s.png / exe_%s.png  exe尺寸=%s"
                  % (tag, tag, img.size))

        try:
            set_theme("dark")
            shot("dark")
            set_theme("light")
            shot("light")
        finally:
            set_theme(orig)
            if was_min:
                _user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
                print("  已恢复最小化状态")
        browser.close()

    now = json.load(io.open(SETTINGS, encoding="utf-8")).get("theme")
    print("恢复校验: settings.json theme =", now,
          "(%s)" % ("OK" if now == orig else "未恢复，请手动改回"))
    print("DONE ->", OUT)
    return 0 if now == orig else 1


if __name__ == "__main__":
    sys.exit(main())
