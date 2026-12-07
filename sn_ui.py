# -*- coding: utf-8 -*-
"""桌面外壳层（ui）。

单实例互斥、系统托盘、把本地控制台装进 WebView2 窗口，以及「无 WebView2
时降级为系统浏览器」。所有 .NET 交互（pythonnet/clr）都收敛在本模块内，
且只在函数内部按需导入，保证无桌面会话时也能 import 成功。
"""
import ctypes
import os
import sys
import threading
import time

from sn_config import *          # noqa: F401,F403
import sn_config as cfg          # noqa: F401
import sn_updater as upd         # noqa: F401
from sn_proxy import stop_all    # 托盘退出时要停掉全部代理实例

SINGLE_INSTANCE_MUTEX = None
SHOW_EVENT_NAME = "Global\\TradeProxy_ShowWindow_v1"
TRAY_QUIT = False


def signal_show_existing():
    """通知已在运行的实例把窗口从托盘恢复到前台（仅发信号，不改写任何文件）。"""
    try:
        k = ctypes.windll.kernel32
        ev = k.CreateEventW(None, True, False, SHOW_EVENT_NAME)
        if ev:
            k.SetEvent(ev)
            k.CloseHandle(ev)
    except Exception:
        pass


def ensure_single_instance():
    """返回 True 表示可继续；False 表示已有实例在运行（已提示并让其恢复窗口）。
    自动更新后的重启会短暂与旧进程重叠，此时等待旧互斥体释放，不立即判死。"""
    global SINGLE_INSTANCE_MUTEX
    # 自动化 UI 回归专用：测试实例放在隔离目录 + 独立端口，需与线上实例并存。
    # 仅在显式设置 SN_E2E_ISOLATED=1 时生效，正常启动路径完全不变。
    if os.environ.get("SN_E2E_ISOLATED") == "1":
        return True
    attempts = 4 if upd.after_update() else 1
    for i in range(attempts):
        try:
            kernel32 = ctypes.windll.kernel32
            mutex = kernel32.CreateMutexW(None, False, "Global\\TradeProxy_SingleInstance_v1")
            if ctypes.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
                if i < attempts - 1:
                    time.sleep(1)
                    continue
                signal_show_existing()
                ctypes.windll.user32.MessageBoxW(None, "程序已在运行", "Trade Proxy", 0x40)
                return False
            SINGLE_INSTANCE_MUTEX = mutex
            return True
        except Exception as e:
            log("[app] 单实例检测异常，已放行: %s" % e)
            return True
    return True


def restore_main_window(form, winforms=None):
    """把托盘中的主窗口恢复到前台（后台信号 / 托盘菜单两处共用）。"""
    try:
        if winforms is None:
            import System.Windows.Forms as winforms
        form.Show()
        form.WindowState = winforms.FormWindowState.Normal
        form.Activate()
    except Exception as ex:
        log("[ui] 恢复窗口失败: %s" % ex)


def start_show_watcher(form):
    """后台线程：等待其它实例发来的“显示窗口”信号，把托盘中的窗口恢复到前台。"""
    try:
        import clr
        from System import Action
        import System.Windows.Forms as WinForms
        k = ctypes.windll.kernel32
        ev = k.CreateEventW(None, True, False, SHOW_EVENT_NAME)
        if not ev:
            return

        def restore():
            restore_main_window(form, WinForms)

        def loop():
            while True:
                r = k.WaitForSingleObject(ev, 500)
                if r == 0:
                    try:
                        form.Invoke(Action(restore))
                    except Exception:
                        pass
                    try:
                        k.ResetEvent(ev)
                    except Exception:
                        pass

        threading.Thread(target=loop, daemon=True).start()
    except Exception:
        pass


def setup_tray(form, on_show=None):
    """在 GUI 线程中创建系统托盘图标与右键菜单（显示主界面 / 退出程序）。

    on_show：单 UI 宿主可传入自定义「显示主界面」回调（老系统降级时重开浏览器）。
    """
    try:
        import clr
        clr.AddReference('System.Windows.Forms')
        clr.AddReference('System.Drawing')
        import System.Windows.Forms as WinForms
        from System.Drawing import Icon

        notify = WinForms.NotifyIcon()
        try:
            notify.Icon = Icon.ExtractAssociatedIcon(sys.executable)
        except Exception:
            try:
                notify.Icon = form.Icon
            except Exception:
                return None
        notify.Text = APP["app_name"]
        notify.Visible = True

        def show_main(s=None, e=None):
            if on_show is not None:
                on_show()
            else:
                restore_main_window(form, WinForms)

        def tray_exit(s=None, e=None):
            global TRAY_QUIT
            try:
                stop_all()
            except Exception:
                pass
            try:
                notify.Visible = False
            except Exception:
                pass
            TRAY_QUIT = True
            os._exit(0)

        def _safe_tray(fn):
            # 托盘菜单项点击复用统一异常处理（写日志 + 弹提示）
            def _w(s=None, e=None):
                try:
                    return fn()
                except Exception as ex:
                    report_error(ex)
            return _w

        menu = WinForms.ContextMenuStrip()
        item_show = WinForms.ToolStripMenuItem("显示主界面")
        item_show.Click += _safe_tray(show_main)
        item_exit = WinForms.ToolStripMenuItem("退出程序")
        item_exit.Click += _safe_tray(tray_exit)
        menu.Items.Add(item_show)
        menu.Items.Add(item_exit)
        notify.ContextMenuStrip = menu
        notify.MouseDoubleClick += lambda s, e: show_main()
        log("[app] 系统托盘已就绪")
        return notify
    except Exception as ex:
        log("[app] 托盘初始化失败：%s" % ex)
        return None


# ---------------------------------------------------------------- 单 UI 宿主（WebView2）
# 原约 1180 行 WinForms GDI 自绘界面已退役：配色/布局/交互全部由 PANEL 单一来源提供。
# main() / run_native_ui_host() / 托盘 / 单实例 / 自动更新一行都不用改 ——
# setup_tray() 与 start_show_watcher() 只要求一个 WinForms Form。
def run_native_ui():
    import clr
    clr.AddReference('System.Windows.Forms')
    clr.AddReference('System.Drawing')
    import System.Windows.Forms as WF
    from System.Drawing import Size, Icon
    from System import Uri

    url = "http://127.0.0.1:%d/" % cfg.CONSOLE_PORT
    form = WF.Form()
    form.Text = APP.get("app_name", "Trade Proxy")
    form.Size = Size(1180, 860)
    form.MinimumSize = Size(900, 600)
    form.StartPosition = WF.FormStartPosition.CenterScreen
    try:
        form.Icon = Icon.ExtractAssociatedIcon(sys.executable)
    except Exception:
        pass

    degraded = [False]
    try:
        vdir = os.path.join(getattr(sys, "_MEIPASS", None) or real_dir(),
                            "vendor", "webview2")
        if vdir not in sys.path:
            sys.path.append(vdir)
        clr.AddReference("Microsoft.Web.WebView2.WinForms")
        clr.AddReference("Microsoft.Web.WebView2.Core")
        from Microsoft.Web.WebView2.WinForms import WebView2
        from Microsoft.Web.WebView2.Core import CoreWebView2Environment
        # 无 WebView2 Runtime 的老系统：此调用抛错 → 降级到系统浏览器
        CoreWebView2Environment.GetAvailableBrowserVersionString()
        wv = WebView2()
        wv.Dock = WF.DockStyle.Fill
        form.Controls.Add(wv)
        wv.Source = Uri(url)   # 设 Source 会自动完成 CoreWebView2 初始化
        log("[ui] WebView2 单 UI 已就绪 %s" % url)
    except Exception as e:
        degraded[0] = True
        log("[ui] WebView2 不可用，降级为系统浏览器: %s" % e)
        try:
            os.startfile(url)
        except Exception:
            pass
        form.ShowInTaskbar = False
        form.WindowState = WF.FormWindowState.Minimized
        form.Opacity = 0

    def _show_main():
        if degraded[0]:
            try:
                os.startfile(url)
            except Exception:
                pass
        else:
            restore_main_window(form, WF)

    def _on_closing(s, e):
        # 关闭 = 最小化到托盘；退出走托盘菜单（沿用原行为）
        e.Cancel = True
        try:
            form.Hide()
        except Exception:
            pass

    form.FormClosing += _on_closing
    setup_tray(form, on_show=_show_main)
    if not degraded[0]:
        start_show_watcher(form)
    WF.Application.Run(form)


def run_native_ui_host():
    """在 STA 线程中启动原生 UI（pythonnet 的 WinForms.Application.Run 要求 STA 单元）。"""
    import clr
    clr.AddReference('System.Windows.Forms')
    from System.Threading import Thread, ThreadStart, ApartmentState

    def _host():
        run_native_ui()

    t = Thread(ThreadStart(_host))
    try:
        t.SetApartmentState(ApartmentState.STA)
    except Exception:
        pass
    t.Start()
    t.Join()

