# -*- coding: utf-8 -*-
"""一次性脚本：把 trade_proxy_app.py 的单文件按行区间切成 5 个模块。

切完即冻结，不再参与构建（构建只以 trade_proxy_app.py 为入口）。
"""
import io
import os
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "trade_proxy_app.py")
VERS = os.path.join(HERE, "versions")

lines = io.open(SRC, encoding="utf-8").read().splitlines(True)


def cut(ranges):
    out = []
    for a, b in ranges:
        out.extend(lines[a - 1:b])
        out.append("\n")
    return "".join(out)


# ---------------- 各模块头部 ----------------
HEAD_CONFIG = '''# -*- coding: utf-8 -*-
"""配置与运行时状态层（config）。

本模块是唯一的全局状态持有者：
  * 路径解析与保存位置（settings.json / profiles.json 落在哪）
  * 两份配置文件的读写、校验、迁移
  * API Key 的 DPAPI 加密（落盘密文 / 内存明文）
  * 日志缓冲与落盘
  * 全进程共享的运行时对象：PROFILES / SETTINGS / INSTANCES / CONSOLE_PORT

其它模块用 `from sn_config import *` 拿到的是**同一批对象**：容器一律就地
修改、不重新绑定，因此无需层层传参也不会出现副本漂移。唯一会被重新绑定的
标量是 CONSOLE_PORT 与 HOME_OVERRIDE，跨模块读取时必须走 `cfg.XXX`。
"""
import base64
import ctypes
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
from collections import deque

import ui_theme  # 网页 CSS 与 WinForms GDI 共用的设计令牌（唯一配色来源）

'''

HEAD_PROXY = '''# -*- coding: utf-8 -*-
"""本地代理层（proxy）。

把上游 LLM 端点包装成本机 HTTP 端口：请求转发、模型名改写、本地滑动窗口
限流、429 重试、流式转发，以及实例的启停管理。不含任何界面代码。
"""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sn_config import *          # noqa: F401,F403  共享常量与运行时对象
import sn_config as cfg          # noqa: F401  CONSOLE_PORT 等会被重新绑定的标量

'''

HEAD_CONSOLE = '''# -*- coding: utf-8 -*-
"""管理控制台层（console）。

在 127.0.0.1 上提供管理面板 HTML 与一组 /__xxx 管理端点，负责界面与后端之间
唯一的通信面。PANEL 是单页应用的全部前端代码（HTML+CSS+JS），设计令牌
由 ui_theme 注入，管理端随机令牌由本模块生成并校验。
"""
import ctypes
import json
import os
import threading
import urllib.parse

import ui_theme

from sn_config import *          # noqa: F401,F403
import sn_config as cfg          # noqa: F401
from sn_proxy import *           # noqa: F401,F403  启停/连接性测试由代理层提供

'''

HEAD_UI = '''# -*- coding: utf-8 -*-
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

'''

HEAD_UPDATER = '''# -*- coding: utf-8 -*-
"""自动更新层（updater）。

约定「更新/version.json + 更新/SenseNovaProxy.exe」的投放格式：启动时比对
版本、校验 PE 头与体积、替换自身（先改名让出路径）、清掉 _PYI_*/_MEIPASS*
环境变量后拉起重启，失败自动回滚。更新记录落盘到 更新历史/update.log。
"""
import json
import os
import re
import shutil
import sys
import time

from sn_config import *          # noqa: F401,F403
import sn_config as cfg          # noqa: F401

'''

HEAD_ENTRY = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Trade Proxy —— 程序入口与自检。

分层（自下而上，箭头为静态导入方向，无循环依赖）：

    sn_config  配置 + 运行时状态（唯一的全局状态持有者）
        ^
    sn_proxy   本地代理与实例管理
        ^
    sn_console 管理面板 HTML + 管理端点
        ^
    sn_updater 自动更新          sn_ui  桌面外壳（托盘 / WebView2 / 单实例）

本文件只做三件事：装配各层、提供 main() 入口、实现 --selftest 无界面自检。

运行：
    SenseNovaProxy.exe              打开独立程序窗口
    SenseNovaProxy.exe --selftest   无界面自检（用本地 mock 上游，不真实计费）
    SenseNovaProxy.exe --version-out <file>  构建期版本探针
"""
import json
import os
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler

from sn_config import *          # noqa: F401,F403
import sn_config as cfg          # noqa: F401
from sn_proxy import *           # noqa: F401,F403
from sn_console import *         # noqa: F401,F403
from sn_ui import *              # noqa: F401,F403
import sn_updater as upd         # noqa: F401

'''

MODULES = {
    "sn_config.py": (HEAD_CONFIG, [(43, 140), (144, 227), (230, 630), (633, 660),
                                   (663, 809), (812, 906), (909, 1061), (1384, 1470)]),
    "sn_proxy.py": (HEAD_PROXY, [(1065, 1381), (1474, 1553)]),
    "sn_console.py": (HEAD_CONSOLE, [(1557, 2000), (2002, 2250)]),
    "sn_ui.py": (HEAD_UI, [(2643, 2889)]),
    "sn_updater.py": (HEAD_UPDATER, [(2894, 3019)]),
    "trade_proxy_app.py": (HEAD_ENTRY, [(2255, 2284), (2287, 2639),
                                        (3022, 3086), (3089, 3090)]),
}

if __name__ == "__main__":
    os.makedirs(VERS, exist_ok=True)
    backup = os.path.join(VERS, "trade_proxy_app_V11.62_monolith.py")
    if not os.path.isfile(backup):
        shutil.copy2(SRC, backup)
        print("[backup]", backup)
    for name, (head, ranges) in MODULES.items():
        body = cut(ranges)
        text = head + body
        io.open(os.path.join(HERE, name), "w", encoding="utf-8", newline="\n").write(text)
        print("%-22s %5d 行" % (name, text.count("\n")))