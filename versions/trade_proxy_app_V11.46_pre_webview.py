#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Trade Proxy v10 —— 独立窗口的单文件 Windows 程序（预设默认 + 手动覆盖 / 可指定文件）

依据 platform.sensenova.cn/docs 与已确认的 8 项结论：
  * 单套配置（无备用模型/Key/超时，无降级逻辑）
  * 覆盖三类端点：/v1/chat/completions、/v1/images/generations、/v1/images/edits
  * 上游地址是完整端点 URL；Model ID 按接口给候选
  * 连接性测试：手动单次、真实计费请求、按文档响应结构判定、失败仅通用提示
  * 外观组（名称 / 图标样式 / 主题 / 主色 / 字号）与三个 JSON 的独立保存位置
    每项可单独修改；缺失或非法时明确提示并回退，不影响启动

运行：
    SenseNovaProxy.exe              打开独立程序窗口
    SenseNovaProxy.exe --selftest   无界面自检（用本地 mock 上游，不真实计费）
    SenseNovaProxy.exe --wintest    原生窗口自检
"""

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
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ui_theme  # 网页 CSS 与 WinForms GDI 共用的设计令牌（唯一配色来源）

# ---------------------------------------------------------------- 文档常量
ENDPOINTS = {
    "chat": {
        "label": "对话 /v1/chat/completions",
        "url": "https://token.sensenova.cn/v1/chat/completions",
        "path": "/v1/chat/completions",
        "models": ["sensenova-6.8-flash", "sensenova-6.8-flash-lite",
                   "deepseek-v4-flash", "deepseek-flash", "glm-5.2",
                   "glm-5.3", "kimi-k3"],
    },
    "generations": {
        "label": "文生图 /v1/images/generations",
        "url": "https://token.sensenova.cn/v1/images/generations",
        "path": "/v1/images/generations",
        "models": ["sensenova-u1.5-lite", "sensenova-u1.5-fast"],
    },
    "edits": {
        "label": "图片编辑 /v1/images/edits",
        "url": "https://token.sensenova.cn/v1/images/edits",
        "path": "/v1/images/edits",
        "models": ["sensenova-u1.5-lite", "sensenova-u1.5-fast"],
    },
}

DEFAULTS = {
    "name": "SenseNova 中转",
    "port": 8787,
    "endpoint_type": "chat",
    "upstream": ENDPOINTS["chat"]["url"],
    "model": "sensenova-6.8-flash-lite",
    "api_key": "",              # 不内置任何密钥；新增配置须由用户填写
    "timeout": 30,          # 单次上游请求 / 连接性测试的网络超时（秒）
    "retry_timeout": 30,    # 429 超时重试的总预算（秒），与上面独立
    "test_prompt": "你好",
    "test_image_url": "",
    "test_options": "{}",
}
INT_FIELDS = ("port", "timeout", "retry_timeout")
LEGACY_FIELDS = ("primary_model", "fallback_model", "primary_key", "fallback_key",
                 "primary_timeout", "fallback_timeout")

APP_DEFAULTS = {
    "app_name": "Trade Proxy",
    "icon_style": "default",
    "theme": "light",
    "accent_color": "#5B6FED",
    "font_scale": 100,
    "profiles_location": "auto",
    "settings_location": "auto",
    "main_settings_location": "auto",
}
APPEARANCE_KEYS = ("app_name", "icon_style", "theme", "accent_color", "font_scale")
LOCATION_KEYS = ("profiles_location", "settings_location", "main_settings_location")
LOCATION_CHOICES = ("auto", "exe_dir", "appdata")
PRESET_LOCATION_DEFAULTS = {k: "auto" for k in LOCATION_KEYS}
ANCHOR_NAME = "TradeProxy.locations.json"
SETTINGS_NAME = "settings.json"
MAIN_SETTINGS_NAME = "SenseNovaProxy.settings.json"
PROFILES_NAME = "SenseNovaProxy.profiles.json"
# 版本号：每次改动 +0.1（v10 起），显示仅取此常量
APP_VERSION = "V11.46"
LOCATION_FILENAMES = {
    "profiles_location": PROFILES_NAME,
    "settings_location": SETTINGS_NAME,
    "main_settings_location": MAIN_SETTINGS_NAME,
}
SETTING_LABELS = {
    "app_name": "软件名称", "icon_style": "图标样式", "theme": "主题",
    "accent_color": "主色", "font_scale": "字号(%)",
    "profiles_location": PROFILES_NAME,
    "settings_location": SETTINGS_NAME,
    "main_settings_location": MAIN_SETTINGS_NAME,
}
APP = dict(APP_DEFAULTS)
DEFAULTS_MAP = dict(PRESET_LOCATION_DEFAULTS)
OVERRIDES = {k: None for k in LOCATION_KEYS}
LOCATIONS = {k: "auto" for k in LOCATION_KEYS}
SOURCE = {k: "default" for k in LOCATION_KEYS}
RESOLVED_DIRS = {}
LOCATION_OK = {k: True for k in LOCATION_KEYS}
LOCATION_ISSUES = {k: "" for k in LOCATION_KEYS}
TARGET_PATHS = {}
TARGET_MODE = {k: "dir" for k in LOCATION_KEYS}


def exe_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def appdata_dir():
    return os.path.join(os.environ.get("APPDATA") or tempfile.gettempdir(), "TradeProxy")


def data_root():
    if HOME_OVERRIDE:
        return HOME_OVERRIDE
    base = exe_dir()
    if os.access(base, os.W_OK):
        return base
    d = appdata_dir()
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = tempfile.gettempdir()
    return d


def anchor_path():
    return os.path.join(data_root(), ANCHOR_NAME)


def normalize_location(v):
    if not isinstance(v, str):
        return None
    v = v.strip()
    if not v:
        return None
    if v in LOCATION_CHOICES:
        return v
    if os.path.isabs(v) and len(v) <= 300:
        return v
    return None


def _writable(d):
    return os.path.isdir(d) and os.access(d, os.W_OK)


def resolve_location(value):
    """返回 (目录, 说明, 可用, 问题)。不可用时绝不偷偷改用别的目录。"""
    v = normalize_location(value)
    if v is None:
        return data_root(), "取值非法", False, "取值非法：%r" % (value,)
    if v == "exe_dir":
        d = data_root()
        return (d, "固定程序目录", True, "") if _writable(d) else (
            d, "程序目录不可写", False, "程序目录不存在或不可写：%s" % d)
    if v == "appdata":
        d = appdata_dir()
        try:
            os.makedirs(d, exist_ok=True)
        except Exception as e:
            return d, "APPDATA 创建失败", False, "系统 APPDATA 无法创建：%s" % e
        return (d, "系统 APPDATA", True, "") if _writable(d) else (
            d, "APPDATA 不可写", False, "系统 APPDATA 不可写：%s" % d)
    if v != "auto":
        return (v, "自定义目录", True, "") if _writable(v) else (
            v, "自定义目录不可用", False, "目录不存在或不可写：%s" % v)
    base = data_root()
    if _writable(base):
        return base, "跟随系统：程序目录可写", True, ""
    d = appdata_dir()
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = tempfile.gettempdir()
    return (d, "跟随系统：程序目录不可写，改用系统 APPDATA", True, "") if _writable(d) else (
        d, "跟随系统失败", False, "程序目录与系统 APPDATA 均不可写")


def is_file_target(v):
    """绝对路径且以 .json 结尾 -> 用户手动指定的具体文件。"""
    return (isinstance(v, str) and os.path.isabs(v.strip()) and
            v.strip().lower().endswith(".json") and not os.path.isdir(v.strip()))


def target_for(key, value):
    """返回 (目录, 目标文件, 模式, 说明, 可用, 问题)。"""
    fname = LOCATION_FILENAMES[key]
    if is_file_target(value):
        p = os.path.abspath(value.strip())
        d = os.path.dirname(p) or data_root()
        if not _writable(d):
            return d, p, "file", "指定文件", False, "目标文件所在目录不存在或不可写：%s" % d
        return d, p, "file", "手动指定文件", True, ""
    d, note, ok, issue = resolve_location(value)
    return d, os.path.join(d, fname), "dir", note, ok, issue


def dir_for(key):
    return RESOLVED_DIRS.get(key) or data_root()


def target_path(key):
    return TARGET_PATHS.get(key) or os.path.join(dir_for(key), LOCATION_FILENAMES[key])


def profiles_path():
    return target_path("profiles_location")


def settings_json_path():
    return target_path("settings_location")


def main_settings_path():
    return target_path("main_settings_location")


def file_locations():
    out = []
    for k in LOCATION_KEYS:
        fname = LOCATION_FILENAMES[k]
        d = dir_for(k)
        p = target_path(k)
        out.append({"key": k, "file": fname, "dir": d, "path": p,
                    "mode": TARGET_MODE.get(k, "dir"),
                    "default": DEFAULTS_MAP.get(k, "auto"),
                    "value": LOCATIONS.get(k, "auto"),
                    "source": SOURCE.get(k, "default"),
                    "ok": bool(LOCATION_OK.get(k, False)),
                    "issue": LOCATION_ISSUES.get(k, ""),
                    "exists": os.path.isfile(p)})
    return out


def settings_meta():
    meta = {
        "app_name": {"type": "text", "default": "Trade Proxy", "group": "appearance", "label": SETTING_LABELS["app_name"]},
        "icon_style": {"type": "enum", "default": "default", "group": "appearance",
                       "label": SETTING_LABELS["icon_style"], "options": ["default", "minimal", "mono"]},
        "theme": {"type": "enum", "default": "light", "group": "appearance",
                  "label": SETTING_LABELS["theme"], "options": ["light", "dark", "system"]},
        "accent_color": {"type": "color", "default": "#5B6FED", "group": "appearance",
                         "label": SETTING_LABELS["accent_color"]},
        "font_scale": {"type": "int", "default": 100, "group": "appearance",
                       "label": SETTING_LABELS["font_scale"], "min": 80, "max": 140},
    }
    for k in LOCATION_KEYS:
        meta[k] = {"type": "location", "default": DEFAULTS_MAP.get(k, "auto"),
                   "group": "location", "label": SETTING_LABELS[k],
                   "options": list(LOCATION_CHOICES),
                   "source": SOURCE.get(k, "default"),
                   "mode": TARGET_MODE.get(k, "dir"),
                   "ok": bool(LOCATION_OK.get(k, False)),
                   "issue": LOCATION_ISSUES.get(k, "")}
    return meta


def validate_setting(key, value):
    if key not in APP_DEFAULTS:
        return None, "未知设置项"
    if key in LOCATION_KEYS:
        v = normalize_location(value)
        if v is None:
            return None, "可选 auto / exe_dir / appdata / 可写目录 / 本地 .json 文件绝对路径"
        if is_file_target(v):
            d = os.path.dirname(os.path.abspath(v.strip())) or data_root()
            return (v.strip(), None) if _writable(d) else (
                None, "目标文件所在目录不存在或不可写：%s" % d)
        if v not in LOCATION_CHOICES and not _writable(v):
            return None, "目录不存在或不可写：%s" % v
        return v, None
    if key == "app_name":
        v = str(value).strip()
        return (v, None) if v and len(v) <= 60 else (None, "名称长度需在 1-60 字符")
    if key == "icon_style":
        return (value, None) if value in ("default", "minimal", "mono") else (None, "可选 default / minimal / mono")
    if key == "theme":
        return (value, None) if value in ("light", "dark", "system") else (None, "可选 light / dark / system")
    if key == "accent_color":
        v = str(value).strip()
        return (v, None) if re.match(r"^#[0-9a-fA-F]{6}$", v) else (None, "需为 #RRGGBB 格式")
    if key == "font_scale":
        try:
            n = int(value)
        except Exception:
            return None, "需为整数"
        return (n, None) if 80 <= n <= 140 else (None, "范围 80-140")
    return None, "未支持的设置项"


def _write_json(path, obj):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        if not isinstance(obj, dict):
            raise ValueError("根节点不是 JSON 对象")
        return obj
    except FileNotFoundError:
        return None
    except Exception as e:
        log("[位置] %s 无法读取（%s），已按默认处理" % (os.path.basename(path), type(e).__name__))
        return None


def write_index():
    try:
        _write_json(anchor_path(), {"defaults": dict(DEFAULTS_MAP),
                                    "overrides": {k: OVERRIDES.get(k) for k in LOCATION_KEYS}})
        return True
    except Exception as e:
        log("[位置] 索引 %s 写入失败：%s（手动选择可能无法在重启后沿用）" % (ANCHOR_NAME, e))
        return False


def read_index():
    obj = _read_json(anchor_path())
    if obj is None:
        log("[位置] 索引 %s 缺失或无法读取，已使用预设默认保存位置" % ANCHOR_NAME)
        return {"defaults": dict(PRESET_LOCATION_DEFAULTS), "overrides": {}}
    if "defaults" not in obj and "overrides" not in obj:
        log("[位置] 检测到旧版索引格式，已转换为「预设默认 + 手动覆盖」结构")
        return {"defaults": dict(PRESET_LOCATION_DEFAULTS),
                "overrides": {k: obj.get(k) for k in LOCATION_KEYS
                              if obj.get(k) is not None and obj.get(k) != PRESET_LOCATION_DEFAULTS[k]}}
    raw_def = obj.get("defaults") if isinstance(obj.get("defaults"), dict) else {}
    raw_ov = obj.get("overrides") if isinstance(obj.get("overrides"), dict) else {}
    defaults = {}
    for k in LOCATION_KEYS:
        v = normalize_location(raw_def.get(k))
        if v is None:
            if k in raw_def:
                log("[位置] 预设默认 %s 取值非法（%r），已使用内置预设 auto" % (k, raw_def[k]))
            else:
                log("[位置] 预设默认 %s 缺失，已使用内置预设 auto" % k)
            v = PRESET_LOCATION_DEFAULTS[k]
        defaults[k] = v
    overrides = {}
    for k, v in raw_ov.items():
        if k not in LOCATION_KEYS or v is None:
            continue
        nv = normalize_location(v)
        if nv is None:
            log("[位置] 手动覆盖 %s 取值非法（%r），已忽略并回退预设默认" % (k, v))
        else:
            overrides[k] = nv
    return {"defaults": defaults, "overrides": overrides}


def guarded_write(key, path, obj):
    """位置不可用时绝不写入，避免文件保存到错误位置。"""
    if not LOCATION_OK.get(key, False):
        log("[位置] 跳过写入 %s：该保存位置不可用（%s），请手动选择保存位置" %
            (path, LOCATION_ISSUES.get(key, "")))
        return False
    try:
        _write_json(path, obj)
        return True
    except Exception as e:
        log("[位置] 写入 %s 失败：%s，请手动选择保存位置" % (path, e))
        return False


def apply_location_state():
    global LOCATIONS, SOURCE, RESOLVED_DIRS, LOCATION_OK, LOCATION_ISSUES, TARGET_PATHS, TARGET_MODE
    for k in LOCATION_KEYS:
        ov = OVERRIDES.get(k)
        if ov is not None:
            LOCATIONS[k], SOURCE[k] = ov, "manual"
        else:
            LOCATIONS[k], SOURCE[k] = DEFAULTS_MAP[k], "default"
        d, p, mode, note, ok, issue = target_for(k, LOCATIONS[k])
        RESOLVED_DIRS[k], TARGET_PATHS[k], TARGET_MODE[k] = d, p, mode
        LOCATION_OK[k], LOCATION_ISSUES[k] = ok, issue
        fname = LOCATION_FILENAMES[k]
        if ok:
            log("[位置] %s → %s（来源：%s；%s；%s）" %
                (fname, p, "手动覆盖" if SOURCE[k] == "manual" else "预设默认",
                 note, "指定文件" if mode == "file" else "目录"))
        else:
            log("[位置] %s 的%s保存位置「%s」无效：%s；未写入任何文件，请手动选择保存位置" %
                (fname, "手动" if SOURCE[k] == "manual" else "预设默认",
                 LOCATIONS[k], issue))
    seen = {}
    for k in LOCATION_KEYS:
        p = os.path.normcase(TARGET_PATHS[k])
        if p in seen:
            other = seen[p]
            LOCATION_OK[k] = False
            LOCATION_ISSUES[k] = ("目标文件与 %s 相同，为避免相互覆盖已停用，请改用其它文件"
                                  % LOCATION_FILENAMES[other])
            log("[位置] %s 与 %s 指向同一文件 %s，为避免相互覆盖已停用后者，请手动选择其它文件" %
                (LOCATION_FILENAMES[k], LOCATION_FILENAMES[other], TARGET_PATHS[k]))
        else:
            seen[p] = k


def load_runtime_settings():
    global APP, DEFAULTS_MAP, OVERRIDES
    idx = read_index()
    DEFAULTS_MAP = idx["defaults"]
    OVERRIDES = {k: idx["overrides"].get(k) for k in LOCATION_KEYS}
    apply_location_state()
    write_index()
    data = (_read_json(settings_json_path())
            if LOCATION_OK.get("settings_location", False) else None)
    if data is None:
        log("[设置] %s 缺失或无法读取，已使用默认外观设置" % SETTINGS_NAME)
        data = {}
    result = dict(APP_DEFAULTS)
    for k in APPEARANCE_KEYS:
        if k not in data:
            log("[设置] 缺少 %s，已使用默认值 %s" % (k, APP_DEFAULTS[k]))
            continue
        v, err = validate_setting(k, data[k])
        if err:
            log("[设置] %s 取值非法（%r）：%s，已回退默认值 %s" %
                (k, data[k], err, APP_DEFAULTS[k]))
        else:
            result[k] = v
    for k in LOCATION_KEYS:
        result[k] = LOCATIONS[k]
        if k in data and data[k] != LOCATIONS[k]:
            log("[设置] %s 中 %s 与位置索引不一致，已按索引同步" % (SETTINGS_NAME, k))
    APP = result
    main = (_read_json(main_settings_path())
            if LOCATION_OK.get("main_settings_location", False) else None)
    if main != APP:
        log("[设置] %s 缺失或与当前设置不一致，已同步" % MAIN_SETTINGS_NAME)
    guarded_write("settings_location", settings_json_path(), dict(APP))
    guarded_write("main_settings_location", main_settings_path(), dict(APP))
    return APP


def _sync_setting_files():
    guarded_write("settings_location", settings_json_path(), dict(APP))
    guarded_write("main_settings_location", main_settings_path(), dict(APP))


def update_setting(key, value):
    """只改一项；位置项写入手动覆盖并重启沿用。"""
    global APP, OVERRIDES, WINDOW
    if key not in APP_DEFAULTS:
        return {"ok": False, "problems": ["未知设置项：%s" % key]}
    v, err = validate_setting(key, value)
    if err:
        return {"ok": False, "problems": ["%s：%s" % (key, err)]}
    new_app = dict(APP)
    new_app[key] = v
    new_ov = dict(OVERRIDES)
    if key in LOCATION_KEYS:
        d, new_path, mode, note, ok, issue = target_for(key, v)
        if not ok:
            return {"ok": False,
                    "problems": ["%s 保存位置不可用（%s）；请改用其它可写位置" % (LOCATION_FILENAMES[key], issue)]}
        for other in LOCATION_KEYS:
            if other != key and os.path.normcase(target_path(other)) == os.path.normcase(new_path):
                return {"ok": False,
                        "problems": ["目标文件已被 %s 使用，为避免相互覆盖请改用其它文件"
                                     % LOCATION_FILENAMES[other]]}
        filename = LOCATION_FILENAMES[key]
        old_file = target_path(key)
        new_file = new_path
        if (os.path.normcase(old_file) != os.path.normcase(new_file) and
                os.path.isfile(old_file) and not os.path.isfile(new_file)):
            try:
                os.makedirs(d, exist_ok=True)
                shutil.copy2(old_file, new_file)
                log("[位置] 已将 %s 复制到新目标 %s（原文件保留，避免覆盖）" % (filename, new_file))
            except Exception as e:
                return {"ok": False, "problems": ["复制文件失败：%s" % e]}
        new_ov[key] = v
        OVERRIDES = new_ov
        apply_location_state()
        for k in LOCATION_KEYS:
            new_app[k] = LOCATIONS[k]
        if not write_index():
            log("[位置] 手动选择已在本次会话生效，但索引写入失败，重启后可能无法沿用")
        log("[位置] 手动选择已保存：%s → %s（%s；覆盖预设默认 %s），后续启动沿用" %
            (filename, new_file, "指定文件" if mode == "file" else "目录",
             DEFAULTS_MAP.get(key, "auto")))
    APP = new_app
    _sync_setting_files()
    if key == "app_name":
        try:
            if WINDOW is not None:
                WINDOW.set_title(v)
        except Exception:
            log("[设置] 窗口标题将在重启后更新")
    return {"ok": True, "problems": [], "key": key, "value": v}


def clear_location_override(key):
    """只对单个 JSON 恢复预设默认，不动其它文件位置。"""
    global APP, OVERRIDES
    if key not in LOCATION_KEYS:
        return {"ok": False, "problems": ["不是保存位置项：%s" % key]}
    new_ov = dict(OVERRIDES)
    new_ov[key] = None
    OVERRIDES = new_ov
    apply_location_state()
    write_index()
    APP = dict(APP)
    for k in LOCATION_KEYS:
        APP[k] = LOCATIONS[k]
    _sync_setting_files()
    log("[位置] %s 已恢复预设默认保存位置 %s → %s" %
        (LOCATION_FILENAMES[key], DEFAULTS_MAP.get(key, "auto"), target_path(key)))
    return {"ok": True, "problems": [], "key": key}


def update_runtime_settings(raw, reset=False):
    global APP, DEFAULTS_MAP, OVERRIDES
    if reset:
        return reset_settings()
    if not isinstance(raw, dict):
        raw = {}
    values = raw.get("values") if isinstance(raw.get("values"), dict) else raw
    snapshot = (dict(APP), dict(DEFAULTS_MAP), dict(OVERRIDES))
    problems = []
    for k, v in values.items():
        if k not in APP_DEFAULTS:
            continue
        res = update_setting(k, v)
        if not res["ok"]:
            problems.extend(res["problems"])
    if problems:
        APP, DEFAULTS_MAP, OVERRIDES = snapshot
        apply_location_state()
        return {"ok": False, "problems": problems}
    return {"ok": True, "problems": []}


def reset_settings():
    global APP, DEFAULTS_MAP, OVERRIDES, WINDOW
    APP = dict(APP_DEFAULTS)
    DEFAULTS_MAP = dict(PRESET_LOCATION_DEFAULTS)
    OVERRIDES = {k: None for k in LOCATION_KEYS}
    apply_location_state()
    write_index()
    _sync_setting_files()
    try:
        if WINDOW is not None:
            WINDOW.set_title(APP["app_name"])
    except Exception:
        pass
    return {"ok": True, "problems": []}


HOME_OVERRIDE = None
CONSOLE_PORT = 8790
import secrets  # 管理端点随机来源标记，避免硬编码被本机其他进程猜测
# 管理端点来源标记：模型调用方只连各配置的代理端口，不会带此头。
# 注意这是「来源标记」而非密码学鉴权：本机恶意进程仍可伪造，见交付说明。
MANAGER_HEADER = "X-TradeProxy-Manager"
# 每次进程启动随机生成：Web 面板与本地 API 同源同进程，共享同一令牌；
# 不同进程（含本机恶意进程）无法预知，缩小暴露面。旧版前端若不携带此令牌会被 403 拒绝。
MANAGER_VALUE = secrets.token_hex(16)
WINDOW = None
PROFILES = []
SETTINGS = {"auto_restore": False, "running": []}
INSTANCES = {}
STATE_LOCK = threading.RLock()
LOGS = deque(maxlen=600)
PROFILE_LOGS = {}  # name -> deque(maxlen=300)；每个配置独立的运行日志
LOG_LOCK = threading.Lock()

# ---- 运行日志持久化：热路径零磁盘 IO，后台按固定间隔合并刷盘 ----
LOG_STORE_NAME = "SenseNovaProxy.logs.json"
LOG_FLUSH_INTERVAL = 2.0        # 秒
_MAX_STORED_LOGS = 600
_MAX_STORED_PROFILE_LOGS = 300
_MAX_STORED_PROFILES = 32       # 最多保留的配置数，防止改名/删除后文件无限膨胀
_MAX_LINE_CHARS = 2000
LOG_SEQ = [0]                   # 每次 log() 递增，用于判断是否需要刷盘
LOG_FLUSHED_SEQ = [-1]
_LOG_FLUSH_LOCK = threading.Lock()  # 串行化「定时刷盘」与「退出前强制刷盘」


def real_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def store_path():
    return profiles_path()


CONSOLE_PORT_FILE = "SenseNovaProxy.console_port.json"


def console_port_path():
    return os.path.join(real_dir(), CONSOLE_PORT_FILE)


def read_console_port():
    """读取「设置 → 常规」里配置的控制台端口；缺失/非法回退 8790。"""
    try:
        with open(console_port_path(), "r", encoding="utf-8") as f:
            v = int(json.load(f).get("console_port", 8790))
        if 1024 <= v <= 65535:
            return v
    except Exception:
        pass
    return 8790


def write_console_port(v):
    v = int(v)
    if not (1024 <= v <= 65535):
        raise ValueError("端口需在 1024-65535 之间")
    with open(console_port_path(), "w", encoding="utf-8") as f:
        json.dump({"console_port": v}, f, ensure_ascii=False, indent=2)


def log(msg, profile=None):
    stamp = time.strftime("%H:%M:%S")
    with LOG_LOCK:
        LOG_SEQ[0] += 1
        if profile:
            tagged = "%s  [%s] %s" % (stamp, profile, msg)
            PROFILE_LOGS.setdefault(profile, deque(maxlen=300)).append(tagged)
            LOGS.append(tagged)
        else:
            LOGS.append("%s  %s" % (stamp, msg))


def logs_store_path():
    return os.path.join(data_root(), LOG_STORE_NAME)


def _log_snapshot():
    """在 LOG_LOCK 内取快照；截断后再序列化，保证落盘体积有上界。"""
    glob = [str(x)[:_MAX_LINE_CHARS] for x in LOGS][-_MAX_STORED_LOGS:]
    own = {}
    # 只保留最近 32 个配置（dict 保序，最后一个是最近写入的）
    for name, dq in list(PROFILE_LOGS.items())[-_MAX_STORED_PROFILES:]:
        own[str(name)] = [str(x)[:_MAX_LINE_CHARS] for x in dq][-_MAX_STORED_PROFILE_LOGS:]
    return {"version": 1, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "logs": glob, "profile_logs": own}


def flush_logs(force=False):
    """把内存日志原子落盘。无变化则跳过；任何异常静默降级，绝不影响代理转发。"""
    with _LOG_FLUSH_LOCK:
        if not force and LOG_SEQ[0] == LOG_FLUSHED_SEQ[0]:
            return False
        tmp = ""
        try:
            with LOG_LOCK:
                snap = _log_snapshot()
                seq = LOG_SEQ[0]
            path = logs_store_path()
            d = os.path.dirname(path) or "."
            fd, tmp = tempfile.mkstemp(prefix=".logs_", suffix=".tmp", dir=d)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False)
            os.replace(tmp, path)   # 原子替换，避免写一半被读到
            tmp = ""
            LOG_FLUSHED_SEQ[0] = seq
            return True
        except Exception:
            # 落盘失败只是丢历史，不允许冒泡到请求线程；也不再调用 log() 避免递归
            return False
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except Exception:
                    pass


def load_logs():
    """启动时恢复上次会话日志。文件缺失/损坏/字段非法一律静默降级为空。"""
    try:
        with open(logs_store_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        glob = [str(x)[:_MAX_LINE_CHARS] for x in (data.get("logs") or [])
                if isinstance(x, str)][-_MAX_STORED_LOGS:]
        raw = data.get("profile_logs") or {}
        with LOG_LOCK:
            LOGS.clear()
            LOGS.extend(glob)
            PROFILE_LOGS.clear()
            if isinstance(raw, dict):
                for name, lines in list(raw.items())[-_MAX_STORED_PROFILES:]:
                    if not isinstance(name, str) or not isinstance(lines, list):
                        continue
                    PROFILE_LOGS[name] = deque(
                        [str(x)[:_MAX_LINE_CHARS] for x in lines
                         if isinstance(x, str)][-_MAX_STORED_PROFILE_LOGS:],
                        maxlen=300)
        # 载入内容本身已是磁盘状态，标记为已刷盘，避免启动时无谓重写
        LOG_FLUSHED_SEQ[0] = LOG_SEQ[0]
    except Exception:
        pass


def start_log_persistence():
    """后台 daemon 线程：只在有变化时刷盘，日志热路径不产生任何磁盘 IO。"""
    def _loop():
        while True:
            time.sleep(LOG_FLUSH_INTERVAL)
            try:
                flush_logs()
            except Exception:
                pass
    t = threading.Thread(target=_loop, name="log-persist", daemon=True)
    t.start()
    return t


def report_error(ex, title="操作出错"):
    """统一异常处理：先写日志（便于排查静默失败），再尝试弹提示。"""
    try:
        log("[ui] %s: %s" % (title, ex))
    except Exception:
        pass
    try:
        import System.Windows.Forms as WinForms
        WinForms.MessageBox.Show(str(ex), title)
    except Exception:
        pass


def new_profile():
    p = dict(DEFAULTS)
    p["id"] = uuid.uuid4().hex[:8]
    return p


def migrate(p):
    """把 v2/v3 的主/备双份字段迁移为单套，保留用户原有名称、端口与 Key。"""
    if "model" not in p and p.get("primary_model"):
        p["model"] = p["primary_model"]
    if "api_key" not in p and p.get("primary_key"):
        p["api_key"] = p["primary_key"]
    if "timeout" not in p and p.get("primary_timeout"):
        p["timeout"] = p["primary_timeout"]
    # 旧配置没有 retry_timeout：继承原 timeout，保证拆分前后行为一致
    if "retry_timeout" not in p and p.get("timeout") not in (None, ""):
        p["retry_timeout"] = p["timeout"]
    for k in LEGACY_FIELDS:
        p.pop(k, None)
    for k, v in DEFAULTS.items():
        p.setdefault(k, v)
    if p.get("endpoint_type") not in ENDPOINTS:
        p["endpoint_type"] = "chat"
    return p


def load_store():
    global PROFILES, SETTINGS
    try:
        with open(store_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        plist = data.get("profiles") or []
        for p in plist:
            if not p.get("id"):
                p["id"] = uuid.uuid4().hex[:8]
        PROFILES = [migrate(p) for p in plist]
        SETTINGS = {
            "auto_restore": False,   # 永不自动启动，忽略文件里的历史值
            "running": list(data.get("running") or []),
        }
        save_store()
    except FileNotFoundError:
        PROFILES = [new_profile()]
        save_store()
    except Exception as e:
        log("[app] 配置读取失败，使用默认配置：%s" % e)
        PROFILES = [new_profile()]
    if not PROFILES:
        PROFILES = [new_profile()]


def save_store():
    data = {
        "profiles": PROFILES,
        "auto_restore": False,
        "running": list(INSTANCES.keys()),
    }
    try:
        with open(store_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log("[app] 配置保存失败：%s" % e)


def find_profile(pid):
    for p in PROFILES:
        if p.get("id") == pid:
            return p
    return None


def state():
    with STATE_LOCK:
        items = []
        for p in PROFILES:
            q = dict(p)
            q["running"] = p["id"] in INSTANCES
            _ep = ENDPOINTS.get(p["endpoint_type"], ENDPOINTS["chat"])
            try:
                _path = urllib.parse.urlparse(p["upstream"]).path or _ep["path"]
            except Exception:
                _path = _ep["path"]
            q["url"] = "http://127.0.0.1:%d%s" % (int(p["port"]), _path)
            q["endpoint_label"] = ENDPOINTS.get(p["endpoint_type"], ENDPOINTS["chat"])["label"]
            with LOG_LOCK:
                q["own_logs"] = list(PROFILE_LOGS.get(p["name"], deque()))
            items.append(q)
        auto = False
    with LOG_LOCK:
        lines = list(LOGS)
    return {"profiles": items, "logs": lines, "auto_restore": auto,
            "console_port": CONSOLE_PORT, "endpoints": ENDPOINTS,
            "settings": dict(APP), "settings_defaults": dict(APP_DEFAULTS),
            "settings_meta": settings_meta(), "settings_path": settings_json_path(),
            "main_settings_path": main_settings_path(), "anchor_path": anchor_path(),
            "profiles_path": profiles_path(), "locations": dict(RESOLVED_DIRS),
            "file_locations": file_locations(),
            "location_defaults": dict(DEFAULTS_MAP),
            "location_overrides": dict(OVERRIDES),
            "location_issues": {k: LOCATION_ISSUES[k] for k in LOCATION_KEYS if not LOCATION_OK.get(k, False)},
            "refresh_interval_ms": 1500,
            "pick_file_available": PICK_FILE_AVAILABLE,
            "build": {"version": APP_VERSION, "frozen": bool(getattr(sys, "frozen", False)),
                      "app_name": APP["app_name"]}}


def pick_log_lines(state_obj, profile_id):
    """选中联动的单一事实来源：按选中的配置 id 返回 (范围标题, 日志行)。

    profile_id 为空或指向的配置已被删除时，回落到「全部配置」的全局合并日志。
    配置存在但尚无独立日志时返回空列表（不回落全局，避免串日志）。
    返回的是副本，调用方无法反向污染 PROFILE_LOGS / LOGS。
    """
    profiles = state_obj.get("profiles") or []
    pf = None
    if profile_id:
        pf = next((p for p in profiles if p.get("id") == profile_id), None)
    if pf is None:
        return "全部配置", list(state_obj.get("logs") or [])
    return "正在查看：" + str(pf.get("name", "")), list(pf.get("own_logs") or [])


# ---------------------------------------------------------------- 共用视图契约
# 网页端与 WinForms 端渲染层无法合并（Server 2012 无 WebView2），但「视图数据」
# 可以由同一个函数计算，两端只做「字段 → 控件」绑定，不再各自复刻业务语义。
VIEW_VERSION = 1

# 卡片操作按钮的唯一定义：act 标识 + 文案。两端都从这里取，避免标签各写一份。
CARD_ACTION_DEFS = (
    ("test", "测试连接"),
    ("edit", "编辑"),
    ("copy", "复制地址"),
    ("del", "删除"),
)

# 接口类型的只读短标签，也由后端统一下发（WinForms 原 EP_SHORT 硬编码已删除）
ENDPOINT_SHORT = {
    "chat": "对话 chat",
    "generations": "文生图 generations",
    "edits": "图片编辑 edits",
}

# 功能基线严格以 WinForms 为准；网页端按此裁剪，不再出现 exe 没有的功能按钮。
# 值为 False 的项是「WinForms 明确没有」或「宿主无法提供」的能力。
VIEW_CAPABILITIES = {
    "multi_select": False,       # 无批量勾选
    "batch_start": False,        # 无「启动选中」
    "batch_stop": False,         # 无「停止选中」
    "start_all": True,           # 「启动全部」
    "exit_button": False,        # 退出走窗口 X 确认 / 托盘
    "auto_restore": False,       # 自动恢复永久禁用
    "url_display": False,        # 卡片不显示完整 URL
    "timeout_display": False,    # 卡片不显示 timeout
    "run_badge": False,          # 运行状态由单键按钮文字+颜色表达
    "edit_when_running": False,  # 运行中禁止编辑
    "password_mask": True,       # API Key 密码遮蔽
    "native_dialog": False,      # 原生文件/文件夹对话框（网页端无）
    "tray": False,               # 系统托盘（网页端无）
    "theme_live": True,          # 网页端外观实时渲染
}


def build_view(state_obj, ui_intent=None):
    """无状态视图契约：把 state() 加工成两端可直接绑定的视图数据。

    ui_intent 只携带「当前端自己的选中 id」，后端不保存任何 UI 状态，
    因此同一台机器同时打开 exe 和浏览器时不会互相抢选中态。
    输出字段只增不删，view_version 供两端做兼容判断。
    """
    intent = ui_intent or {}
    sel_id = intent.get("sel_id")
    profiles = state_obj.get("profiles") or []
    # 选中的配置被删除 → 自动回落到「全部配置」
    if sel_id and not any(p.get("id") == sel_id for p in profiles):
        sel_id = None

    cards = []
    for p in profiles:
        running = bool(p.get("running"))
        actions = []
        for act, label in CARD_ACTION_DEFS:
            # 运行中禁止编辑，与 WinForms 的编辑对话框守卫一致
            if act == "edit" and running and not VIEW_CAPABILITIES["edit_when_running"]:
                continue
            actions.append({"act": act, "label": label})
        _etype = p.get("endpoint_type", "chat")
        cards.append({
            "id": p.get("id"),
            "name": p.get("name", ""),
            "port": p.get("port", 0),
            "model": p.get("model", ""),
            "endpoint_type": _etype,
            "endpoint_label": p.get("endpoint_label", ""),
            "endpoint_short": ENDPOINT_SHORT.get(_etype, _etype),
            "timeout": p.get("timeout", 0),
            "url": p.get("url", ""),
            "running": running,
            "selected": (p.get("id") == sel_id),
            # 单键原位切换：文字与语义都由后端给出
            "toggle_act": "stop" if running else "start",
            "toggle_label": "停止" if running else "启动",
            "actions": actions,
        })

    scope, log_lines = pick_log_lines(state_obj, sel_id)
    b = state_obj.get("build") or {}
    return {
        "view_version": VIEW_VERSION,
        "cards": cards,
        "log_scope": scope,
        "log_lines": log_lines,
        "selected_id": sel_id,
        "stat": {"running": sum(1 for c in cards if c["running"]),
                 "total": len(cards)},
        "console_port": state_obj.get("console_port"),
        "build_version": b.get("version", ""),
        "capabilities": dict(VIEW_CAPABILITIES),
        "geometry": {"radius_card": ui_theme.RADIUS_CARD,
                     "radius_button": ui_theme.RADIUS_BUTTON,
                     "card_height": ui_theme.CARD_HEIGHT,
                     "log_height": ui_theme.LOG_PANEL_HEIGHT},
    }


# ---------------------------------------------------------------- 转发
MODEL_RX = re.compile(r'"model"\s*:\s*"[^"]*"')


def rewrite_model(text, model):
    if MODEL_RX.search(text):
        return MODEL_RX.sub('"model":"%s"' % model, text, count=1)
    stripped = text.lstrip()
    if stripped.startswith("{"):
        return '{"model":"%s",' % model + stripped[1:]
    return text


def upstream_request(text, p):
    body = rewrite_model(text, p["model"]).encode("utf-8")
    req = urllib.request.Request(
        p["upstream"], data=body, method="POST",
        headers={"Authorization": "Bearer %s" % p["api_key"],
                 "Content-Type": "application/json",
                 "Accept": "application/json"})
    return urllib.request.urlopen(req, timeout=int(p["timeout"]))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Instance:
    def __init__(self, profile, server, thread):
        self.profile = profile
        self.server = server
        self.thread = thread

    def stop(self):
        try:
            self.server.shutdown()
        except Exception:
            pass
        try:
            self.server.server_close()
        except Exception:
            pass


class _HTTPBase(BaseHTTPRequestHandler):
    """代理 Handler 与控制台 Handler 共用的 HTTP 响应样板。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, ctype, body, extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass
        self.close_connection = True

    def _json(self, code, obj):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def make_proxy_handler(profile):
    info = ENDPOINTS.get(profile["endpoint_type"], ENDPOINTS["chat"])
    try:
        allowed = urllib.parse.urlparse(profile["upstream"]).path or info["path"]
    except Exception:
        allowed = info["path"]

    # ---- 本地限流保护（每个配置实例独立）----
    # 滑动窗口节流：窗口内超过上限就本地排队等待，避免请求风暴打满上游 RPM。
    # 收到上游 429 后由 do_POST 按「配置 timeout」进入超时重试，不再直接返回错误。
    # 参数按上游实际配额调整；不改配置文件格式，避免影响已有配置。
    RATE_CAPACITY = 12          # 每 RATE_WINDOW 秒最多转发次数
    RATE_WINDOW = 60.0          # 滑动窗口（秒）
    _gate_lock = threading.Lock()
    _gate = {"times": []}

    def _acquire_slot():
        """返回 (状态, 建议等待秒数, 占位)。ok=可转发 / busy=排队超时。"""
        deadline = time.monotonic() + RATE_WINDOW
        while True:
            now = time.monotonic()
            with _gate_lock:
                g = _gate
                while g["times"] and now - g["times"][0] >= RATE_WINDOW:
                    g["times"].pop(0)
                if len(g["times"]) < RATE_CAPACITY:
                    g["times"].append(now)
                    return "ok", 0, b""
                wait = RATE_WINDOW - (now - g["times"][0]) + 0.01
            if time.monotonic() + wait > deadline:
                return "busy", int(RATE_WINDOW), b""
            time.sleep(min(wait, 1.0))

    class ProxyHandler(_HTTPBase):
        def do_GET(self):
            if self.path.split("?")[0] == "/health":
                self._json(200, {"ok": True, "profile": profile["name"],
                                 "port": profile["port"],
                                 "endpoint": info["path"]})
            else:
                self._json(404, {"error": {"message": "not found"}})

        def do_POST(self):
            path = self.path.split("?")[0]
            if path != allowed:
                self._json(404, {"error": {"message": "not found"}})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 8 * 1024 * 1024:
                    raise ValueError("payload too large")
                raw = self.rfile.read(n) if n > 0 else b""
            except Exception as e:
                self._json(413, {"error": {"message": str(e)}})
                return
            text = raw.decode("utf-8", "replace")
            try:
                payload = json.loads(text)
                if not isinstance(payload, dict):
                    raise ValueError("payload must be object")
            except Exception as e:
                self._json(400, {"error": {"message": "bad json: %s" % e}})
                return

            # 429 → 超时重试：总预算取独立的 retry_timeout（秒），与单次网络
            # 超时 timeout 解耦；预算耗尽仍失败才把最后一次 429 返回客户端。
            budget = float(int(profile.get("retry_timeout")
                               or profile.get("timeout") or 30))
            if budget <= 0:
                budget = 30.0
            deadline = time.monotonic() + budget
            attempt = 0
            while True:
                status, wait, _cached = _acquire_slot()
                if status != "ok":
                    remain = deadline - time.monotonic()
                    if remain <= 0:
                        body = json.dumps(
                            {"error": {"message":
                                       "local rate limit: retry budget exhausted",
                                       "type": "rate_limit_error"}},
                            ensure_ascii=False).encode("utf-8")
                        log("本地节流重试预算耗尽（%.0fs）" % budget,
                            profile=profile["name"])
                        self._send(429, "application/json; charset=utf-8", body,
                                   extra_headers={"Retry-After": str(int(budget))})
                        return
                    time.sleep(min(max(1.0, float(wait or 1.0)), remain))
                    continue
                attempt += 1
                try:
                    resp = upstream_request(text, profile)
                    break
                except urllib.error.HTTPError as e:
                    data = e.read()
                    # 上游限流头命名不固定，按前缀收集 Retry-After 与 X-RateLimit-*
                    extra = {}
                    try:
                        for h, v in e.headers.items():
                            hl = h.lower()
                            if hl == "retry-after" or hl.startswith("x-ratelimit-"):
                                extra[h] = v
                    except Exception:
                        pass
                    ra = next((v for k, v in extra.items()
                               if k.lower() == "retry-after"), None)
                    ra_f = None
                    if ra is not None:
                        try:
                            ra_f = float(ra)
                        except Exception:
                            ra_f = None
                    if e.code == 429:
                        remain = deadline - time.monotonic()
                        sleep_s = min(ra_f if ra_f and ra_f > 0
                                      else max(1.0, budget / 3.0), remain)
                        if sleep_s > 0:
                            log("上游 429 → 按配置超时 %.0fs 重试：等待 %.1fs（第 %d 次）" %
                                (budget, sleep_s, attempt), profile=profile["name"])
                            time.sleep(sleep_s)
                            continue
                        if ra is None:
                            extra["Retry-After"] = str(int(budget))
                            ra = extra["Retry-After"]
                    snippet = data[:300].decode("utf-8", "replace").replace("\n", " ")
                    log("上游 %d%s：%s" % (
                        e.code,
                        " Retry-After=%s" % ra if ra else "", snippet), profile=profile["name"])
                    self._send(e.code, "application/json; charset=utf-8", data,
                               extra_headers=extra)
                    return
                except Exception as e:
                    log("上游请求失败: %s" % e, profile=profile["name"])
                    self._json(502, {"error": {"message": "upstream error: %s" % e}})
                    return

            ctype = resp.headers.get("Content-Type", "application/json")
            tag = "[%s] " % profile["name"]
            is_stream = (profile["endpoint_type"] == "chat" and
                         bool(payload.get("stream")) and "text/event-stream" in ctype)
            try:
                if is_stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                else:
                    self._send(200, ctype, resp.read())
                log(tag + "转发完成 via %s" % ("stream" if is_stream else "buffer"))
            except Exception:
                log(tag + "响应中断")
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
                self.close_connection = True

    return ProxyHandler


# ---------------------------------------------------------------- 实例管理
def start_profiles(ids):
    results = {}
    with STATE_LOCK:
        for pid in ids:
            p = find_profile(pid)
            if p is None:
                results[pid] = "配置不存在"
                continue
            if pid in INSTANCES:
                results[pid] = "已在运行"
                continue
            conflict = None
            for q in PROFILES:
                if q["id"] != pid and q["id"] in INSTANCES and int(q["port"]) == int(p["port"]):
                    conflict = q["name"]
                    break
            if conflict:
                results[pid] = "端口 %d 已被「%s」占用" % (int(p["port"]), conflict)
                log("启动失败：端口 %d 已被「%s」占用" % (int(p["port"]), conflict), profile=p["name"])
                continue
            try:
                srv = Server(("127.0.0.1", int(p["port"])), make_proxy_handler(p))
                t = threading.Thread(target=srv.serve_forever,
                                     kwargs={"poll_interval": 0.2}, daemon=True)
                t.start()
                INSTANCES[pid] = Instance(p, srv, t)
                log("已启动 127.0.0.1:%d → %s（%s）" %
                    (int(p["port"]), p["upstream"], p["model"]), profile=p["name"])
                results[pid] = "ok"
            except OSError as e:
                results[pid] = "启动失败（端口被占用）：%s" % e
                log("启动失败：端口 %d 不可用" % int(p["port"]), profile=p["name"])
        save_store()
    return results


def stop_profiles(ids):
    with STATE_LOCK:
        for pid in ids:
            inst = INSTANCES.pop(pid, None)
            if inst:
                inst.stop()
                log("已停止", profile=inst.profile["name"])
        save_store()
    return {pid: "ok" for pid in ids}


def stop_all():
    with STATE_LOCK:
        ids = list(INSTANCES.keys())
    if ids:
        stop_profiles(ids)
    # 退出前强制刷盘：覆盖 GUI 关闭、/__exit、自检收尾等所有调用点
    try:
        flush_logs(force=True)
    except Exception:
        pass


def normalize(data):
    clean = {}
    for k in DEFAULTS:
        if k not in data:
            continue
        v = data[k]
        if k in INT_FIELDS:
            v = int(v)
            if k == "port" and not (0 < v < 65536):
                raise ValueError("端口必须在 1-65535")
            if k == "timeout" and v <= 0:
                raise ValueError("超时必须为正整数")
            if k == "retry_timeout" and v <= 0:
                raise ValueError("重试预算必须为正整数")
        else:
            v = str(v).strip()
            if k in ("name", "upstream", "model", "api_key") and not v:
                raise ValueError("%s 不能为空" % k)
            if k == "endpoint_type" and v not in ENDPOINTS:
                raise ValueError("接口类型无效")
            if k == "test_options":
                try:
                    extra = json.loads(v or "{}")
                    if not isinstance(extra, dict):
                        raise ValueError()
                except Exception:
                    raise ValueError("附加参数必须是 JSON 对象")
        clean[k] = v
    return clean


def save_profile(data):
    with STATE_LOCK:
        pid = str(data.get("id") or "").strip()
        if pid and pid in INSTANCES:
            raise ValueError("配置正在运行，请先停止后再修改")
        clean = normalize(data)
        p = find_profile(pid) if pid else None
        if p is None:
            p = new_profile()
            p.update(clean)
            PROFILES.append(p)
            log("[app] 已添加配置「%s」（%s，端口 %d）" %
                (p["name"], ENDPOINTS[p["endpoint_type"]]["path"], int(p["port"])))
        else:
            old_port = int(p["port"])
            p.update(clean)
            if int(p["port"]) != old_port and pid in INSTANCES:
                inst = INSTANCES.pop(pid)
                inst.stop()
                log("端口已改，需重新启动", profile=p["name"])
            else:
                log("[app] 已更新配置「%s」" % p["name"])
        save_store()
        return p["id"]


def delete_profile(pid):
    with STATE_LOCK:
        if str(pid) in INSTANCES:
            raise ValueError("配置正在运行，请先停止后再删除")
        target = find_profile(pid)
        inst = INSTANCES.pop(pid, None)
        if inst:
            inst.stop()
        PROFILES[:] = [p for p in PROFILES if p["id"] != pid]
        log("[app] 已删除配置「%s」" % (target["name"] if target else pid))
        save_store()
        return True


# ---------------------------------------------------------------- 连接性测试
GENERIC_HINT = "未能确认连接成功，请核对 API Key、Model ID 与账户用量（文档说明余额与扣减记录可在账户页查看）。"


def run_connection_test(pid):
    p = find_profile(pid)
    if p is None:
        return {"ok": False, "verdict": "blocked", "message": "配置不存在", "details": {}}
    et = p["endpoint_type"]
    body = {"model": p["model"]}
    try:
        extra = json.loads(p.get("test_options") or "{}")
        if not isinstance(extra, dict):
            raise ValueError()
    except Exception:
        return {"ok": False, "verdict": "blocked",
                "message": "附加参数不是合法的 JSON 对象", "details": {}}
    for k, v in extra.items():
        body.setdefault(k, v)

    if et == "chat":
        body.setdefault("messages", [{"role": "user",
                                      "content": p.get("test_prompt") or "你好"}])
    elif et == "generations":
        body.setdefault("prompt", p.get("test_prompt") or "一只小猫")
    elif et == "edits":
        img = (p.get("test_image_url") or "").strip()
        if not img:
            return {"ok": False, "verdict": "blocked",
                    "message": "文档要求图片编辑接口必须传入至少一张输入图片，请先填写测试用图片地址（公网 URL 或 Data URL）。",
                    "details": {}}
        body.setdefault("images", [{"image_url": img}])
        body.setdefault("prompt", p.get("test_prompt") or "保持主体不变")

    req = urllib.request.Request(
        p["upstream"], data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Authorization": "Bearer %s" % p["api_key"],
                 "Content-Type": "application/json", "Accept": "application/json"})
    try:
        resp = urllib.request.urlopen(req, timeout=int(p["timeout"]))
        raw = resp.read()
    except urllib.error.HTTPError:
        return {"ok": False, "verdict": "failure",
                "message": "未收到有效响应。" + GENERIC_HINT, "details": {}}
    except Exception as e:
        return {"ok": False, "verdict": "failure",
                "message": "未收到响应或请求超时。" + GENERIC_HINT, "details": {}}

    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return {"ok": False, "verdict": "failure",
                "message": "未收到符合文档结构的响应。" + GENERIC_HINT, "details": {}}

    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    details = {"model": data.get("model", p["model"]),
               "total_tokens": usage.get("total_tokens"),
               "request_id": data.get("request_id")}

    if et == "chat":
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(usage, dict):
            return {"ok": False, "verdict": "failure",
                    "message": "未收到符合文档结构的响应。" + GENERIC_HINT, "details": {}}
        first = choices[0] if isinstance(choices[0], dict) else {}
        reason = first.get("finish_reason")
        details["finish_reason"] = reason
        if reason in ("content_filter", "length"):
            return {"ok": False, "verdict": "failure",
                    "message": "请求已返回，但文档列出的结束原因为 %s。" % reason + GENERIC_HINT,
                    "details": details}
    else:
        if not isinstance(data.get("data"), list) or not data["data"] or not isinstance(usage, dict):
            return {"ok": False, "verdict": "failure",
                    "message": "未收到符合文档结构的响应。" + GENERIC_HINT, "details": {}}
        details["output_format"] = data.get("output_format")
        details["size"] = data.get("size")

    return {"ok": True, "verdict": "success",
            "message": "已收到符合文档响应结构的返回。", "details": details}


# ---------------------------------------------------------------- 管理面板
PANEL = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Trade Proxy</title>
<link id="favicon" rel="icon" href="data:image/svg+xml,">
<style>
__THEME_CSS__
body.dark .bar,body.dark .box,body.dark button{background:var(--card);color:var(--txt)}
body.dark .box input,body.dark .box select,body.dark pre{background:#1d2434;color:var(--txt)}
body.dark .stat{background:var(--brand-soft);color:var(--brand-ink)}
body.dark .port,body.dark .r2{color:var(--muted);background:#2a3247}
body.dark .url{background:#2a3247;border-color:#3a4663;color:var(--brand-ink)}
body.dark .badge.off{background:#333c52;color:#aeb7cc}
body.dark .logcard{background:var(--card)}
body.dark .hint,body.dark .foot{color:var(--muted)}
*{box-sizing:border-box}
html,body{height:100%;margin:0;overflow:hidden}
body{background:var(--bg);color:var(--txt);font-family:system-ui,-apple-system,"Segoe UI",sans-serif;font-size:1rem;line-height:1.6}
.wrap{max-width:1120px;margin:0 auto;padding:26px 20px;height:100vh;display:flex;flex-direction:column;overflow:hidden}
header{display:flex;align-items:center;gap:12px;margin-bottom:16px;flex-wrap:wrap;flex:0 0 auto}
h1{font-size:1.5rem;margin:0;font-weight:700}
.stat{font-size:12px;padding:4px 12px;border-radius:999px;background:var(--brand-soft);color:var(--brand-ink);font-weight:600}
.appicon{width:30px;height:30px;display:inline-flex;align-items:center;flex:none}
.appicon svg{display:block}
.console{margin-left:auto;font-size:12px;color:var(--muted)}
.bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;background:#fff;border:1px solid var(--line);border-radius:14px;padding:14px 16px;margin-bottom:16px;flex:0 0 auto}
button{font:inherit;font-size:.93rem;padding:8px 14px;border-radius:9px;border:1px solid var(--line);background:#fff;color:var(--txt);cursor:pointer;transition:.15s}
button:hover{border-color:var(--brand);color:var(--brand)}
button.primary{background:var(--brand);border-color:var(--brand);color:#fff}
button.primary:hover{background:var(--brand);color:#fff;filter:brightness(.92)}
button.danger{color:var(--warn)}
button.danger:hover{border-color:var(--warn)}
.bar label{margin-left:auto;font-size:12px;color:#586079;display:flex;align-items:center;gap:6px;cursor:pointer}
/* 主体左右分栏：左=单列配置列表，右=等高日志面板（选中联动，无需下拉） */
.main{display:grid;grid-template-columns:minmax(300px,.92fr) minmax(0,1.08fr);gap:16px;flex:1 1 auto;min-height:0}
.list{display:grid;grid-template-columns:minmax(0,1fr);gap:14px;min-height:0;overflow-y:auto;scrollbar-width:none;-ms-overflow-style:none;align-content:start}
.list::-webkit-scrollbar{width:0;height:0;display:none}
.item{position:relative;background:var(--card);border:1px solid var(--line);border-radius:var(--r-card,14px);padding:12px 16px;box-shadow:0 2px 10px rgba(30,40,90,.04);min-height:var(--card-h,116px);cursor:pointer}
.item.on{background:var(--running-card);border-color:var(--brand)}
.item.sel{border-color:var(--brand);background:var(--sel-card);box-shadow:0 0 0 3px rgba(91,111,237,.18)}
.item .r1{font-size:15px;font-weight:600;padding-right:78px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item .r2{display:flex;align-items:center;gap:8px;margin-top:8px;flex-wrap:wrap;padding-right:78px}
.item .pill{font-family:inherit;font-size:11px;color:var(--brand-ink);background:var(--brand-soft);border-radius:var(--r-pill,6px);padding:3px 9px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.item .pill.port{color:var(--sub);background:var(--port-bg)}
.item .r3{display:flex;gap:7px;margin-top:10px;flex-wrap:wrap;padding-right:78px}
.item .r3 button{padding:5px 10px;font-size:12px}
.item .toggle{position:absolute;right:14px;top:50%;transform:translateY(-50%);width:66px;padding:7px 0;font-size:12px;border:0;border-radius:var(--r-btn,9px);color:#fff;cursor:pointer}
.item .toggle.on{background:var(--warn)}
.item .toggle.off{background:var(--brand)}
.item .toggle:hover{filter:brightness(.92)}
.logbar{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.logbar #logScope{font-size:12px;color:var(--scope-fg)}
.linkbtn{background:none;border:1px solid #e3e6ef;border-radius:var(--r-link,8px);padding:3px 10px;font-size:12px;color:var(--brand);cursor:pointer}
.linkbtn:hover{background:rgba(91,111,237,.08)}
.tabs{display:flex;gap:6px;border-bottom:1px solid var(--line);margin-bottom:14px}
.tabs button{border:0;border-bottom:2px solid transparent;border-radius:0;background:none;color:var(--muted);padding:8px 14px}
.tabs button.active{color:var(--brand);border-bottom-color:var(--brand)}
.tabpane.hidden{display:none}
.logcard{margin-top:0;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;display:flex;flex-direction:column;min-height:0;flex:1 1 auto}
.logcard h2{font-size:14px;margin:0 0 12px;display:flex;align-items:center;gap:10px;flex:0 0 auto}
.logcard .logbar{flex:0 0 auto}
pre{margin:0;flex:1 1 auto;min-height:120px;overflow-y:auto;overflow-x:hidden;background:var(--log-bg);border:1px solid var(--line);border-radius:10px;padding:12px 14px;font-family:inherit;font-size:.86rem;line-height:1.7;color:var(--txt);white-space:pre;word-break:normal}
.foot{color:var(--muted);font-size:11px;margin-top:14px;text-align:center;line-height:1.9;flex:0 0 auto}
.foot .disclaimer{display:inline-block;max-width:760px;opacity:.85}
.modal{position:fixed;inset:0;background:rgba(28,34,54,.38);display:flex;align-items:center;justify-content:center;padding:20px;z-index:9}
.modal.hidden{display:none}
.box{background:#fff;border-radius:16px;padding:24px;width:min(760px,100%);max-height:90vh;overflow:auto;box-shadow:0 18px 50px rgba(20,30,70,.22)}
.box h2{margin:0 0 16px;font-size:17px}
.box h3{margin:18px 0 10px;font-size:13px;color:#4453b8;border-top:1px solid var(--line);padding-top:14px}
.box .row{display:flex;align-items:center;gap:10px;margin-bottom:9px}
.box label{width:150px;flex:none;text-align:right;font-size:12px;color:#586079}
.box button.apply{padding:6px 10px;font-size:12px;flex:none}
.box input,.box select{flex:1;min-width:0;padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-family:inherit;font-size:12px;background:#fcfdff}
.box input:focus,.box select:focus{outline:none;border-color:var(--brand);background:#fff}
.box .btns{display:flex;justify-content:flex-end;gap:8px;margin-top:18px}
.box .def{flex:none;width:96px;font-family:inherit;font-size:11px;color:#9aa1b3;word-break:break-all}
.locrow{border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:10px}
.locname{font-size:13px;font-weight:700;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.locpath{font-family:inherit;font-size:11px;color:var(--muted);margin:6px 0 10px;word-break:break-all}
.locrow .row{margin-bottom:0}
.src{font-size:11px;font-weight:400;padding:2px 8px;border-radius:999px;background:var(--brand-soft);color:var(--brand-ink)}
.src.manual{background:#fff2d8;color:#9a6a12}
.ok{font-size:11px;font-weight:400;color:var(--ok)}
.bad{font-size:11px;font-weight:400;color:var(--warn);word-break:break-all}
.resetloc,.browse{padding:6px 10px;font-size:12px;flex:none}
.box h3{margin:18px 0 10px;font-size:13px;color:var(--brand-ink);border-top:1px solid var(--line);padding-top:14px}
.hint{font-size:11px;color:var(--muted);margin-top:8px;line-height:1.8}
/* 窄窗口回退为上下堆叠，避免左右两栏被挤到不可用 */
@media(max-width:900px){.main{grid-template-columns:minmax(0,1fr);grid-template-rows:minmax(180px,1fr) minmax(220px,1fr);overflow-y:auto}.list,.logcard{min-height:0}}
</style></head><body>
<div class="wrap">
  <header><span class="appicon" id="appIcon"></span><h1 id="appName">Trade Proxy</h1><span class="stat" id="stat">读取中…</span><span class="console" id="console"></span></header>
  <div class="bar">
    <button class="primary" id="add">+ 添加配置</button>
    <button id="startAll">启动全部</button>
    <button id="openSettings">设置</button>
  </div>
  <div class="main">
    <div class="list" id="list"></div>
    <section class="logcard"><h2>运行日志（不记录密钥）</h2><div class="logbar"><span id="logScope">全部配置</span><button type="button" id="logAll" class="linkbtn">返回全部</button></div><pre id="log"></pre></section>
  </div>
  <div class="foot"><span class="disclaimer">免责说明：本软件仅供个人本地测试与学习使用，使用者须遵守所在地法律法规及相关服务条款，因不当使用造成的任何后果由使用者自行承担。</span><br><span id="buildinfo"></span></div>
</div>
<div class="modal hidden" id="modal"><div class="box">
  <h2 id="mtitle">添加配置</h2>
  <form id="form"><input type="hidden" name="id">
    <div class="row"><label>配置名称</label><input name="name" required></div>
    <div class="row"><label>端口</label><input name="port" type="number" required></div>
    <div class="row"><label>接口类型</label><select name="endpoint_type" id="eptype">
      <option value="chat">对话 /v1/chat/completions</option>
      <option value="generations">文生图 /v1/images/generations</option>
      <option value="edits">图片编辑 /v1/images/edits</option>
    </select></div>
    <div class="row"><label>上游地址</label><input name="upstream" required></div>
    <div class="row"><label>模型</label><input name="model" list="modellist" required><datalist id="modellist"></datalist></div>
    <div class="row"><label>API Key</label><input name="api_key" type="password" autocomplete="off"></div>
    <div class="row"><label>超时(秒)</label><input name="timeout" type="number" value="30"></div>
    <div class="row"><label>重试预算(秒)</label><input name="retry_timeout" type="number" value="30"></div>
    <h3>连接性测试设置（手动触发，一次真实请求会消耗积分）</h3>
    <div class="row"><label>测试 prompt</label><input name="test_prompt"></div>
    <div class="row" id="rowImage"><label>测试图片地址</label><input name="test_image_url" placeholder="仅图片编辑必填：公网 URL 或 data:image/...;base64,..."></div>
    <div class="row"><label>附加参数 JSON</label><input name="test_options" placeholder='例如 {"size":"1024x1024","watermark":false}'></div>
    <div class="hint">上游地址是完整端点 URL（非 Base URL）。接口类型切换会自动填入文档给出的端点与模型候选。图片接口的 prompt / images / size / watermark 等参数属请求体，由调用方提供；此处仅用于构造测试请求。</div>
    <div class="btns"><button type="button" id="cancel">取消</button><button class="primary" type="submit">保存配置</button></div>
  </form>
</div></div>
<div class="modal hidden" id="settingsModal"><div class="box">
  <h2>设置</h2>
  <div class="tabs">
    <button type="button" class="active" data-tab="tabA">外观</button>
    <button type="button" data-tab="tabL">保存位置</button>
    <button type="button" data-tab="tabG">常规</button>
  </div>
  <div class="tabpane" id="tabA"><div id="appearanceFields"></div></div>
  <div class="tabpane hidden" id="tabL"><div id="locationFields"></div></div>
  <div class="tabpane hidden" id="tabG">
    <div class="row"><label>控制台端口</label><input id="consolePort" type="number" min="1024" max="65535" value="8790">
      <button type="button" class="apply" id="consolePortSave">保存</button></div>
    <div class="hint" id="consolePortHint">修改后重启程序生效，端口被占用时自动顺延。</div>
  </div>
  <div class="btns"><button type="button" id="settingsClose">关闭</button></div>
  <div class="hint">初始化先读取预设默认位置；手动选择会覆盖默认并写入位置索引，重启后沿用。默认路径缺失、无效或不可写时会明确提示且不写入任何文件。三个文件各自独立，指向同一文件时会被拒绝以避免相互覆盖。</div>
</div></div>
<script>
var cache=[],EP={},lastState={},refreshTimer=null,curInterval=0,viewVersion=0,viewCaps={};
function mixHex(hex,withHex,ratio){
  function p(h){return [parseInt(h.slice(1,3),16),parseInt(h.slice(3,5),16),parseInt(h.slice(5,7),16)];}
  var a=p(hex),b=p(withHex),o=a.map(function(v,i){return Math.round(v*(1-ratio)+b[i]*ratio);});
  return '#'+o.map(function(v){return ('0'+v.toString(16)).slice(-2);}).join('').toUpperCase();
}
function iconSvg(style,color){
  var c=color||'#5B6FED';
  var head='<svg viewBox="0 0 32 32" width="30" height="30" xmlns="http://www.w3.org/2000/svg">';
  if(style==='minimal')return head+'<rect x="2" y="2" width="28" height="28" rx="8" fill="'+c+'"/><path d="M9 16h14M18 11l5 5-5 5" stroke="#fff" stroke-width="2.4" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  if(style==='mono')return head+'<rect x="2" y="2" width="28" height="28" rx="8" fill="#3b4256"/><path d="M8 12h14M17 8l5 4-5 4M24 20H10M15 16l-5 4 5 4" stroke="#fff" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  return head+'<rect x="2" y="2" width="28" height="28" rx="8" fill="'+c+'"/><path d="M7 12h13M16 8l4 4-4 4M25 20H12M16 16l-4 4 4 4" stroke="#fff" stroke-width="2.1" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>';
}
const MGR='__MANAGER_TOKEN__';
function applyAppearance(s){
  var st=s.settings||{},name=st.app_name||'Trade Proxy';
  document.title=name;
  document.getElementById('appName').textContent=name;
  var dark=st.theme==='dark'||(st.theme==='system'&&window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches);
  document.body.classList.toggle('dark',!!dark);
  var c=st.accent_color||'#5B6FED',root=document.documentElement;
  root.style.setProperty('--brand',c);
  root.style.setProperty('--brand-soft',mixHex(c,'#FFFFFF',.88));
  root.style.setProperty('--brand-ink',mixHex(c,'#1B2030',.25));
  root.style.fontSize=(14*Number(st.font_scale||100)/100)+'px';
  var svg=iconSvg(st.icon_style||'default',c);
  document.getElementById('appIcon').innerHTML=svg;
  document.getElementById('favicon').href='data:image/svg+xml,'+encodeURIComponent(svg);
}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
async function api(path,obj){try{return await (await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-TradeProxy-Manager':MGR},body:JSON.stringify(obj||{})})).json();}catch(e){return {ok:false,error:String(e)};}}
function syncEp(){
  var t=document.getElementById('eptype').value,e=EP[t]||EP.chat,f=document.getElementById('form');
  var ri=document.getElementById('rowImage');if(ri)ri.style.display=(t==='edits'?'':'none');
  f.elements['upstream'].value=e.url;
  document.getElementById('modellist').innerHTML=(e.models||[]).map(function(m){return '<option value="'+esc(m)+'">';}).join('');
  var cur=f.elements['model'].value;
  if(!cur||(e.models||[]).indexOf(cur)<0)f.elements['model'].value=(e.models||[])[0]||'';
}
function render(s){
  lastState=s;EP=s.endpoints||EP;
  var iv=Math.max(300,Math.min(60000,Number(s.refresh_interval_ms)||1500));
  if(iv!==curInterval){curInterval=iv;if(refreshTimer)clearInterval(refreshTimer);refreshTimer=setInterval(refresh,iv);}
  applyAppearance(s);
  // 视图数据全部来自后端 build_view() 契约；两端不再各自复刻日志范围/选中态逻辑
  var view=s.view||null;
  if(!view){document.getElementById('list').innerHTML='<div class="item">视图契约不可用，请升级程序</div>';return;}
  viewVersion=view.view_version||0;cache=view.cards||[];
  // 功能基线严格以契约为准：后端声明没有的能力，前端一律不渲染入口
  viewCaps=view.capabilities||{};
  var sa=document.getElementById('startAll');if(sa)sa.style.display=viewCaps.start_all?'':'none';
  var ak=document.querySelector('#form [name="api_key"]');
  if(ak)ak.type=viewCaps.password_mask?'password':'text';
  document.getElementById('buildinfo').textContent=view.build_version||'';
  var st=view.stat||{};
  document.getElementById('stat').textContent='运行中 '+(st.running||0)+' / 共 '+(st.total||0);
  document.getElementById('console').textContent='控制台端口:'+view.console_port;
  // 选中态回落由契约决定（配置被删除时后端会把 selected_id 置空）
  selProfile=view.selected_id||null;
  document.getElementById('list').innerHTML=cache.map(function(p){
    var acts=(p.actions||[]).map(function(a){
      return '<button type="button" data-act="'+esc(a.act)+'" data-id="'+esc(p.id)+'">'+esc(a.label)+'</button>';
    }).join('');
    return '<div class="item '+(p.running?'on':'')+' '+(p.selected?'sel':'')+'" data-id="'+esc(p.id)+'">'+
      '<div class="r1">'+esc(p.name)+'</div>'+
      '<div class="r2"><span class="pill">'+esc(p.model||'未设置模型')+'</span>'+
        '<span class="pill">'+esc(p.endpoint_short||p.endpoint_label)+'</span>'+
        '<span class="pill port">端口 :'+p.port+'</span></div>'+
      '<div class="r3">'+acts+'</div>'+
      '<button type="button" class="toggle '+(p.running?'on':'off')+'" data-act="'+esc(p.toggle_act)+'" data-id="'+esc(p.id)+'">'+esc(p.toggle_label)+'</button>'+
    '</div>';
  }).join('')||'<div class="item">还没有配置，点「+ 添加配置」新建一套。</div>';
  document.getElementById('logScope').textContent=view.log_scope||'全部配置';
  document.getElementById('logAll').style.display=view.selected_id?'inline-block':'none';
  var pre=document.getElementById('log');if(pre){pre.textContent=(view.log_lines||[]).join('\n');pre.scrollTop=pre.scrollHeight;}
  var cp=document.getElementById('consolePort');if(cp&&document.activeElement!==cp)cp.value=view.console_port||8790;
}
async function refresh(){try{render(await (await fetch('/__state?sel='+encodeURIComponent(selProfile||''),{headers:{'X-TradeProxy-Manager':MGR}})).json());}catch(e){}}
// 编辑表单需要完整配置（api_key / upstream / test_* 等），这些字段不下发到
// 视图契约里，必须从原始 profiles 取；cache 只用于渲染卡片。
function byId(id){var ps=(lastState&&lastState.profiles)||[];for(var i=0;i<ps.length;i++)if(ps[i].id===id)return ps[i];return null;}
async function note(msg){await api('/__log',{message:msg});refresh();}
function openForm(p){
  var f=document.getElementById('form');f.reset();
  document.getElementById('mtitle').textContent=p?'编辑配置':'添加配置';
  var d=lastState.settings||{};
  var src=p||{name:'新中转',port:d.default_port||8787,endpoint_type:d.default_endpoint_type||'chat',upstream:'',model:'',api_key:'',timeout:d.default_timeout||30,retry_timeout:30,test_prompt:d.default_test_prompt||'你好',test_image_url:'',test_options:'{}'};
  for(var k in src){if(f.elements[k]&&k!=='endpoint_type')f.elements[k].value=src[k];}
  f.elements['endpoint_type'].value=src.endpoint_type||'chat';
  if(!p){syncEp();}else{document.getElementById('modellist').innerHTML=((EP[src.endpoint_type]||{}).models||[]).map(function(m){return '<option value="'+esc(m)+'">';}).join('');}
  document.getElementById('modal').classList.remove('hidden');
}
function closeForm(){document.getElementById('modal').classList.add('hidden');}
var selProfile=null;
document.getElementById('eptype').onchange=syncEp;
document.getElementById('logAll').onclick=function(){selProfile=null;refresh();};
document.getElementById('list').addEventListener('click',async function(e){
  var t=e.target;
  if(t.tagName==='BUTTON'&&t.dataset.act){
    var id=t.dataset.id,act=t.dataset.act,p=byId(id);
    if(act==='start'||act==='toggle-start')await api('/__start',{ids:[id]});
    else if(act==='stop'||act==='toggle-stop')await api('/__stop',{ids:[id]});
    else if(act==='edit'){openForm(p);return;}
    else if(act==='test'){t.disabled=true;t.textContent='测试中…';await api('/__test',{id:id});t.disabled=false;t.textContent='测试连接';refresh();return;}
    else if(act==='copy'){try{await navigator.clipboard.writeText(p.url);await note('已复制接口地址：'+p.url);}catch(err){await note('复制失败，请手动复制：'+p.url);}return;}
    else if(act==='del'){await api('/__delete',{id:id});}
    refresh(); return;
  }
  // 点卡片正文 → 选中该配置；再点一次取消。视图由后端按 ui_intent 现算
  var el=t; while(el&&el!==document.getElementById('list')&&!(el.classList&&el.classList.contains('item')))el=el.parentNode;
  if(el&&el.dataset&&el.dataset.id){selProfile=(selProfile===el.dataset.id?null:el.dataset.id);refresh();}
});
function settingRow(k,m,cur){
  var v=cur[k],inp;
  if(m.type==='enum')inp='<select data-k="'+k+'">'+m.options.map(function(o){return '<option value="'+esc(o)+'" '+(o===v?'selected':'')+'>'+esc(o)+'</option>';}).join('')+'</select>';
  else if(m.type==='color')inp='<input data-k="'+k+'" type="color" value="'+esc(v)+'">';
  else if(m.type==='int')inp='<input data-k="'+k+'" type="number" min="'+m.min+'" max="'+m.max+'" value="'+esc(v)+'">';
  else inp='<input data-k="'+k+'" value="'+esc(v)+'">';
  return '<div class="row"><label title="'+esc(k)+'">'+esc(m.label||k)+'</label>'+inp+
    '<button type="button" class="apply" data-key="'+k+'">应用</button><span class="def">默认 '+esc(m.default)+'</span></div>';
}
function locationRow(f){
  var status=f.ok?'<span class="ok">正常</span>':'<span class="bad">'+esc(f.issue||'不可用')+' · 请手动选择</span>';
  var mode=f.mode==='file'?'<span class="src manual">指定文件</span>':'<span class="src">目录</span>';
  return '<div class="locrow"><div class="locname">'+esc(f.file)+mode+
    '<span class="src '+(f.source==='manual'?'manual':'')+'">'+(f.source==='manual'?'手动覆盖':'预设默认')+'</span>'+status+'</div>'+
    '<div class="locpath">'+esc(f.path)+(f.exists?'':'（文件尚未生成）')+'</div>'+
    '<div class="row"><label>保存位置</label>'+
    '<input data-k="'+f.key+'" list="loc_'+f.key+'" value="'+esc(f.value)+'">'+
    '<datalist id="loc_'+f.key+'"><option value="auto"><option value="exe_dir"><option value="appdata"></datalist>'+
    '<button type="button" class="apply" data-key="'+f.key+'">应用</button>'+
    '<button type="button" class="browse" data-key="'+f.key+'">浏览…</button>'+
    '<button type="button" class="resetloc" data-key="'+f.key+'">恢复默认</button></div>'+
    '<div class="def" style="width:auto;text-align:left;margin-top:6px">预设默认 '+esc(f.default)+'</div></div>';
}
function openSettings(){
  var s=lastState,meta=s.settings_meta||{},cur=s.settings||{},a=[],fl=s.file_locations||[];
  Object.keys(meta).forEach(function(k){if(meta[k].group!=='location')a.push(settingRow(k,meta[k],cur));});
  document.getElementById('appearanceFields').innerHTML=a.join('');
  document.getElementById('locationFields').innerHTML=fl.map(locationRow).join('');
  document.getElementById('settingsModal').classList.remove('hidden');
}
document.getElementById('openSettings').onclick=function(){openSettings();};
document.getElementById('settingsClose').onclick=function(){document.getElementById('settingsModal').classList.add('hidden');};
document.querySelector('.tabs').addEventListener('click',function(e){
  var b=e.target.closest('button[data-tab]');if(!b)return;
  document.querySelectorAll('.tabs button').forEach(function(x){x.classList.toggle('active',x===b);});
  document.querySelectorAll('.tabpane').forEach(function(p){p.classList.toggle('hidden',p.id!==b.dataset.tab);});
});
document.getElementById('consolePortSave').onclick=async function(){
  var v=document.getElementById('consolePort').value;
  var r=await api('/__console_port',{port:v});
  await note(r.ok?('控制台端口已保存为 '+v+'，重启后生效'):('保存失败：'+(r.error||'未知错误')));
  refresh();
};
document.getElementById('settingsModal').addEventListener('click',async function(e){
  var t=e.target;
  if(!t.classList)return;
  if(t.classList.contains('apply')){
    var k=t.dataset.key,row=t.parentNode,input=row.querySelector('[data-k="'+k+'"]');
    if(!input)return;
    var r=await api('/__setting_set',{key:k,value:input.value});
    await note(r.ok?('已单独更新 '+k+' = '+input.value):'设置修改被拒绝：'+((r.problems||[]).join('；')||'未知原因'));
    await refresh();openSettings();
  }else if(t.classList.contains('browse')){
    var kb=t.dataset.key;
    t.disabled=true;
    try{
      var rb=await api('/__pick_file',{suggested:'config.json'});
      if(rb.ok&&rb.path){
        var rs=await api('/__setting_set',{key:kb,value:rb.path});
        await note(rs.ok?('已选择本地文件并保存：'+rb.path):'保存失败：'+((rs.problems||[]).join('；')||'未知原因'));
      }else{
        await note('未选择文件'+(rb.error?('：'+rb.error):''));
      }
    }catch(err){await note('文件选择失败：'+String(err));}
    t.disabled=false;
    await refresh();openSettings();
  }else if(t.classList.contains('resetloc')){
    var k2=t.dataset.key,r2=await api('/__location_default',{key:k2});
    await note(r2.ok?('已恢复预设默认位置：'+k2):'恢复默认被拒绝：'+((r2.problems||[]).join('；')||'未知原因'));
    await refresh();openSettings();
  }
});
document.getElementById('add').onclick=function(){openForm(null);};
document.getElementById('cancel').onclick=closeForm;
document.getElementById('form').onsubmit=async function(e){
  e.preventDefault();var o={},f=e.target;
  for(var i=0;i<f.elements.length;i++){var el=f.elements[i];if(el.name)o[el.name]=el.value;}
  var r=await api('/__save',o);
  if(!r.ok){await note('配置保存失败：'+(r.error||'未知错误'));return;}
  closeForm();refresh();
};
document.getElementById('startAll').onclick=async function(){await api('/__start',{ids:cache.map(function(p){return p.id;})});refresh();};
refresh();
</script></body></html>"""

# 单一事实来源：CSS 变量与几何令牌从 ui_theme 注入，网页与 WinForms 共用一份数值
# 管理令牌也在此注入：Web 面板与本地 API 同源同进程共享同一随机值
PANEL = PANEL.replace("__THEME_CSS__", ui_theme.theme_css()) \
             .replace("__MANAGER_TOKEN__", MANAGER_VALUE)


class _OpenFileNameW(ctypes.Structure):
    _fields_ = [
        ("lStructSize", ctypes.c_ulong), ("hwndOwner", ctypes.c_void_p),
        ("hInstance", ctypes.c_void_p), ("lpstrFilter", ctypes.c_wchar_p),
        ("lpstrCustomFilter", ctypes.c_wchar_p), ("nMaxCustFilter", ctypes.c_ulong),
        ("nFilterIndex", ctypes.c_ulong), ("lpstrFile", ctypes.c_wchar_p),
        ("nMaxFile", ctypes.c_ulong), ("lpstrFileTitle", ctypes.c_wchar_p),
        ("nMaxFileTitle", ctypes.c_ulong), ("lpstrInitialDir", ctypes.c_wchar_p),
        ("lpstrTitle", ctypes.c_wchar_p), ("Flags", ctypes.c_ulong),
        ("nFileOffset", ctypes.c_ushort), ("nFileExtension", ctypes.c_ushort),
        ("lpstrDefExt", ctypes.c_wchar_p), ("lCustData", ctypes.c_void_p),
        ("lpfnHook", ctypes.c_void_p), ("lpTemplateName", ctypes.c_wchar_p),
        ("pvReserved", ctypes.c_void_p), ("dwReserved", ctypes.c_ulong),
        ("FlagsEx", ctypes.c_ulong),
    ]


try:
    _comdlg32 = ctypes.windll.comdlg32
    _comdlg32.GetSaveFileNameW.argtypes = [ctypes.POINTER(_OpenFileNameW)]
    _comdlg32.GetSaveFileNameW.restype = ctypes.c_int
    PICK_FILE_AVAILABLE = ctypes.sizeof(_OpenFileNameW) > 100
except Exception:
    _comdlg32 = None
    PICK_FILE_AVAILABLE = False


def pick_save_file(suggested):
    """弹出原生「另存为」对话框，返回用户指定的完整文件路径。"""
    if not PICK_FILE_AVAILABLE:
        return {"ok": False, "error": "当前系统不支持原生文件选择对话框，请在输入框填写完整 .json 文件路径"}
    try:
        name = os.path.basename(suggested or "config.json")
        buf = ctypes.create_unicode_buffer(1024)
        buf.value = name
        filter_buf = ctypes.create_unicode_buffer("JSON 文件 (*.json)\0*.json\0所有文件 (*.*)\0*.*\0\0")
        ofn = _OpenFileNameW()
        ofn.lStructSize = ctypes.sizeof(_OpenFileNameW)
        try:
            ofn.hwndOwner = ctypes.windll.user32.FindWindowW(None, APP.get("app_name", "Trade Proxy"))
        except Exception:
            ofn.hwndOwner = None
        ofn.lpstrFilter = ctypes.cast(filter_buf, ctypes.c_wchar_p)
        ofn.lpstrFile = ctypes.cast(buf, ctypes.c_wchar_p)
        ofn.nMaxFile = 1024
        ofn.lpstrInitialDir = data_root()
        ofn.lpstrTitle = "选择保存目标文件"
        ofn.lpstrDefExt = "json"
        ofn.Flags = 0x00000002 | 0x00000008 | 0x00000800 | 0x00080000
        ok = _comdlg32.GetSaveFileNameW(ctypes.byref(ofn))
        path = buf.value if ok else ""
        return {"ok": True, "path": path}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


# ---------------------------------------------------------------- 控制台
class ConsoleHandler(_HTTPBase):
    def _is_manager(self):
        return self.headers.get(MANAGER_HEADER) == MANAGER_VALUE

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1024 * 1024:          # 管理端点只需很小的 JSON，防止内存被打满
            raise ValueError("请求体过大（上限 1 MiB）")
        return self.rfile.read(n) if n > 0 else b"{}"

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/__panel"):
            self._send(200, "text/html; charset=utf-8", PANEL.encode("utf-8"))
        elif path == "/__state":
            if not self._is_manager():
                self._json(403, {"error": {"message": "forbidden"}})
                return
            s = state()
            # ui_intent 由各端通过 query 传入（后端不持有 UI 状态）；
            # 原有字段全部保留，只追加 view，旧版前端不受影响。
            try:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                sel = (q.get("sel") or [""])[0]
            except Exception:
                sel = ""
            s["view"] = build_view(s, {"sel_id": sel or None})
            self._json(200, s)
        elif path == "/health":
            self._json(200, {"ok": True, "service": "sensenova-proxy-console"})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        # 统一异常兜底：任何端点出现未预期异常都返回结构化错误，不直接断连
        try:
            return self._do_post_impl()
        except Exception as e:
            log("[app] 控制台请求处理失败：%s" % e)
            try:
                self._json(500, {"ok": False, "error": str(e)})
            except Exception:
                pass

    def _do_post_impl(self):
        global SETTINGS
        path = self.path.split("?")[0]
        # 写端点一律校验来源标记，放在读取请求体之前，避免无标记请求消耗资源
        if path.startswith("/__") and not self._is_manager():
            self._json(403, {"ok": False, "error": "管理端点需要本机界面标记"})
            return
        try:
            data = json.loads(self._body().decode("utf-8") or "{}")
        except Exception as e:
            if "请求体过大" in str(e):
                # 先尽力排空请求体再回 413，否则客户端可能只收到连接被中止
                try:
                    left = min(int(self.headers.get("Content-Length") or 0),
                               4 * 1024 * 1024)
                    while left > 0:
                        chunk = self.rfile.read(min(65536, left))
                        if not chunk:
                            break
                        left -= len(chunk)
                except Exception:
                    pass
                self._json(413, {"ok": False, "error": str(e)})
            else:
                self._json(400, {"ok": False, "error": str(e)})
            return
        if path == "/__save":
            try:
                self._json(200, {"ok": True, "id": save_profile(data)})
            except Exception as e:
                log("[app] 配置保存失败：%s" % e)
                self._json(400, {"ok": False, "error": str(e)})
            return
        if path == "/__delete":
            try:
                delete_profile(str(data.get("id") or ""))
                self._json(200, {"ok": True})
            except Exception as e:
                self._json(400, {"ok": False, "error": str(e)})
            return
        if path == "/__start":
            self._json(200, {"ok": True, "results": start_profiles(list(data.get("ids") or []))})
            return
        if path == "/__stop":
            self._json(200, {"ok": True, "results": stop_profiles(list(data.get("ids") or []))})
            return
        if path == "/__test":
            pid = str(data.get("id") or "")
            res = run_connection_test(pid)
            p = find_profile(pid)
            tag = p["name"] if p else "未知配置"
            verdict = res.get("verdict")
            state_text = ("成功" if verdict == "success" else
                          ("未发送请求" if verdict == "blocked" else "未通过"))
            kv = "  ".join("%s=%s" % (k, v)
                          for k, v in (res.get("details") or {}).items()
                          if v is not None and v != "")
            log("连接性测试%s：%s%s" %
                (state_text, res.get("message", ""),
                 ("（" + kv + "）") if kv else ""), profile=tag)
            self._json(200, res)
            return
        if path == "/__log":
            msg = str(data.get("message") or "").strip()
            if msg:
                log("[界面] " + msg[:500])
            self._json(200, {"ok": True})
            return
        if path == "/__setting_set":
            key = str(data.get("key") or "")
            res = update_setting(key, data.get("value"))
            if res["ok"]:
                log("[设置] 已单独更新 %s = %s（其它设置保持不变）" % (key, res["value"]))
            else:
                for p in res["problems"]:
                    log("[设置] " + p)
                log("[设置] 本次修改未生效，程序继续运行")
            self._json(200, res)
            return
        if path == "/__pick_file":
            res = pick_save_file(str(data.get("suggested") or "config.json"))
            if res.get("path"):
                log("[位置] 已手动选择本地文件：%s" % res["path"])
            else:
                log("[位置] 文件选择已取消或不可用（%s）" % res.get("error", "未选择"))
            self._json(200, res)
            return
        if path == "/__location_default":
            key = str(data.get("key") or "")
            res = clear_location_override(key)
            for p in res["problems"]:
                log("[位置] " + p)
            self._json(200, res)
            return
        if path == "/__console_port":
            # 网页端「常规」页桥接：WinForms 直接调 write_console_port，
            # 网页端不能写本地文件，这里复用同一校验逻辑。
            try:
                v = int(str(data.get("port") or "").strip())
                write_console_port(v)
                log("[设置] 控制台端口已保存为 %d，重启后生效" % v)
                self._json(200, {"ok": True, "port": v})
            except Exception as e:
                self._json(200, {"ok": False, "error": str(e)})
            return
        if path == "/__settings_save":
            res = update_runtime_settings(data, reset=False)
            for p in res["problems"]:
                log("[设置] " + p)
            if res["ok"]:
                log("[设置] 批量设置已保存")
            else:
                log("[设置] 批量保存未生效，程序继续运行")
            self._json(200, res)
            return
        if path == "/__settings_reset":
            res = reset_settings()
            if res["ok"]:
                log("[设置] 已恢复全部默认设置（外观与三个文件位置）")
            else:
                for p in res["problems"]:
                    log("[设置] " + p)
            self._json(200, res)
            return
        if path == "/__auto":
            # 自动恢复已永久禁用：忽略请求值，始终回写 False
            with STATE_LOCK:
                SETTINGS["auto_restore"] = False
                save_store()
            log("[app] 自动恢复已禁用：配置只能手动启动")
            self._json(200, {"ok": True, "enabled": False})
            return
        if path == "/__exit":
            self._json(200, {"ok": True})
            log("[app] 正在退出，停止所有中转")
            stop_all()
            threading.Timer(0.4, lambda: os._exit(0)).start()
            return
        self._json(404, {"error": {"message": "not found"}})


def start_console(preferred=8790, tries=20):
    for port in range(preferred, preferred + tries):
        try:
            return Server(("127.0.0.1", port), ConsoleHandler), port
        except OSError:
            continue
    raise RuntimeError("控制台端口 %d-%d 均被占用" % (preferred, preferred + tries - 1))


# ---------------------------------------------------------------- 窗口自检
def win_test():
    res = {"ok": False, "err": ""}
    try:
        import webview
        os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--no-proxy-server")
        w = webview.create_window(
            "Trade Proxy 窗口自检",
            html="<body style='font-family:system-ui;padding:26px'><h2>原生窗口自检</h2></body>",
            width=520, height=320, resizable=True, min_size=(400, 240),
            frameless=False)

        def kill():
            time.sleep(2.5)
            try:
                w.destroy()
            except Exception as e:
                res["err"] += "destroy=%r " % (e,)

        threading.Thread(target=kill, daemon=True).start()
        webview.start(gui="winforms", debug=False)
        res["ok"] = True
    except Exception:
        res["err"] += traceback.format_exc()
    try:
        with open(os.path.join(real_dir(), "wintest.log"), "w", encoding="utf-8") as f:
            f.write("ok=%s\nerr=%s\n" % (res["ok"], res["err"]))
    except Exception:
        pass
    os._exit(0 if res["ok"] else 1)


# ---------------------------------------------------------------- 自检
class MockUpstream(BaseHTTPRequestHandler):
    """按文档响应结构返回，供连接性测试自检使用，不产生真实计费。"""
    fail_reason = None

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        path = self.path.split("?")[0]
        if path.endswith("/chat/completions"):
            reason = "content_filter" if MockUpstream.fail_reason else "stop"
            obj = {"id": "chatcmpl-test", "model": "mock",
                   "choices": [{"index": 0,
                                "message": {"role": "assistant", "content": ""},
                                "finish_reason": reason}],
                   "usage": {"prompt_tokens": 4, "completion_tokens": 8, "total_tokens": 12},
                   "request_id": "req-mock"}
        else:
            obj = {"created": 1788849614, "data": [{"url": "https://example.invalid/a.png"}],
                   "output_format": "png", "size": "1024x1024",
                   "usage": {"total_tokens": 5636, "images_count": 1}}
        body = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def self_test():
    global HOME_OVERRIDE, CONSOLE_PORT
    HOME_OVERRIDE = tempfile.mkdtemp(prefix="snproxy_v6_test_")
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"
    out = []
    ok = False
    console = None
    mock = None
    try:
        load_runtime_settings()
        load_store()
        mock = Server(("127.0.0.1", 18910), MockUpstream)
        threading.Thread(target=mock.serve_forever,
                         kwargs={"poll_interval": 0.1}, daemon=True).start()
        console, CONSOLE_PORT = start_console(18900)
        threading.Thread(target=console.serve_forever,
                         kwargs={"poll_interval": 0.1}, daemon=True).start()
        base = "http://127.0.0.1:%d" % CONSOLE_PORT
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(url, obj=None):
            body = json.dumps(obj).encode("utf-8") if obj is not None else None
            req = urllib.request.Request(url, data=body,
                                         method="POST" if body is not None else "GET")
            req.add_header(MANAGER_HEADER, MANAGER_VALUE)
            if body is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with opener.open(req, timeout=10) as r:
                    return r.status, r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode("utf-8", "replace")
            except Exception as e:
                return -1, str(e)

        def j(url, obj=None):
            c, t = call(url, obj)
            try:
                return c, json.loads(t)
            except Exception:
                return c, {}

        def add(name, port, et, url, model, extra=None):
            d = dict(DEFAULTS)
            d.update({"name": name, "port": port, "endpoint_type": et,
                      "upstream": url, "model": model})
            d["api_key"] = "sk-test"   # 所有接口类型都需非空 Key（自检专用）
            if extra:
                d.update(extra)
            return j(base + "/__save", d)

        r = {}
        r["panel"] = call(base + "/")[0]
        r["state"] = call(base + "/__state")[0]

        ca, va = add("对话A", 18801, "chat",
                     "http://127.0.0.1:18910/v1/chat/completions", "sensenova-6.8-flash-lite")
        cg, vg = add("文生图B", 18802, "generations",
                     "http://127.0.0.1:18910/v1/images/generations", "sensenova-u1.5-lite")
        ce, ve = add("图片编辑C", 18803, "edits",
                     "http://127.0.0.1:18910/v1/images/edits", "sensenova-u1.5-fast",
                     {"test_image_url": "https://example.invalid/a.png"})
        ida, idg, ide = va.get("id"), vg.get("id"), ve.get("id")
        r["add_chat"] = ca
        r["add_gen"] = cg
        r["add_edit"] = ce
        r["start_both"] = j(base + "/__start", {"ids": [ida, idg, ide]})[0]

        r["health_chat"] = call("http://127.0.0.1:18801/health")[0]
        r["health_gen"] = call("http://127.0.0.1:18802/health")[0]
        r["wrong_path"] = call("http://127.0.0.1:18802/v1/chat/completions", {"a": 1})[0]
        req = urllib.request.Request("http://127.0.0.1:18801/v1/chat/completions",
                                     data=b"not-json", method="POST")
        try:
            with opener.open(req, timeout=10) as resp:
                r["badjson"] = resp.status
        except urllib.error.HTTPError as e:
            r["badjson"] = e.code
        except Exception:
            r["badjson"] = -1

        # 连接性测试：成功（chat，content 为空仍应成功）
        _, t1 = j(base + "/__test", {"id": ida})
        r["test_chat_success"] = t1.get("verdict")
        r["test_chat_tokens"] = (t1.get("details") or {}).get("total_tokens")
        # 文生图 / 图片编辑成功
        _, t2 = j(base + "/__test", {"id": idg})
        r["test_gen_success"] = t2.get("verdict")
        _, t3 = j(base + "/__test", {"id": ide})
        r["test_edit_success"] = t3.get("verdict")
        # 图片编辑缺图片 -> 不发送请求
        _, ve2 = add("图片编辑D", 18804, "edits",
                     "http://127.0.0.1:18910/v1/images/edits", "sensenova-u1.5-lite")
        _, t5 = j(base + "/__test", {"id": ve2.get("id")})
        r["test_edit_blocked"] = t5.get("verdict")
        # 上游不可达 -> 失败且仅通用提示
        _, vu = add("不可达E", 18805, "chat", "http://127.0.0.1:18999/v1/chat/completions", "glm-5.2")
        _, t6 = j(base + "/__test", {"id": vu.get("id")})
        r["test_unreachable"] = t6.get("verdict")
        r["test_generic_hint"] = "账户用量" in (t6.get("message") or "")
        r["no_http_code_attribution"] = all(
            x not in (t6.get("message") or "") for x in ("401", "429", "5xx", "鉴权失败", "限流"))
        # finish_reason 异常
        MockUpstream.fail_reason = "content_filter"
        _, t7 = j(base + "/__test", {"id": ida})
        r["test_content_filter"] = t7.get("verdict")
        MockUpstream.fail_reason = None
        r["log_api"] = j(base + "/__log", {"message": "界面反馈自检"})[0]
        _, st_final = j(base + "/__state")
        r["retry_timeout_in_state"] = all(
            "retry_timeout" in q for q in (st_final.get("profiles") or []))
        all_logs = st_final.get("logs") or []
        r["log_written"] = any("界面反馈自检" in x for x in all_logs)
        r["test_detail_in_log"] = any("total_tokens=12" in x for x in all_logs)
        r["test_generic_in_log"] = any("账户用量" in x for x in all_logs)
        # 运行时禁止删除配置：按新规则先停止，再删除
        j(base + "/__stop", {"ids": [ida]})
        j(base + "/__delete", {"id": ida})
        _, st_del = j(base + "/__state")
        r["delete_in_log"] = any("已删除配置「对话A」" in x for x in (st_del.get("logs") or []))
        # 旧字段迁移
        with open(store_path(), "w", encoding="utf-8") as f:
            json.dump({"profiles": [{"id": "legacy", "name": "旧配置", "port": 18806,
                                     "primary_model": "glm-5.2", "primary_key": "sk-old",
                                     "primary_timeout": 20, "fallback_model": "kimi-k3"}],
                       "auto_restore": False, "running": []}, f)
        load_store()
        with STATE_LOCK:
            legacy = find_profile("legacy")
        r["migrate_model"] = bool(legacy and legacy.get("model") == "glm-5.2")
        r["migrate_key"] = bool(legacy and legacy.get("api_key") == "sk-old")
        r["migrate_no_legacy"] = bool(legacy and "fallback_model" not in legacy)

        # 位置管理：预设默认 + 手动覆盖 + 异常提示 + 路径互不混淆
        _, st_set = j(base + "/__state")
        r["settings_count"] = len(st_set.get("settings_meta") or {}) == 8
        r["build_version"] = (st_set.get("build") or {}).get("version") == APP_VERSION
        r["no_duplicate_panel"] = "settingsPath" not in PANEL
        r["pick_file_available"] = PICK_FILE_AVAILABLE
        r["app_name_default"] = st_set["settings"]["app_name"] == "Trade Proxy"
        r["no_source_ref"] = "source" not in (st_set.get("build") or {})
        idx = _read_json(anchor_path())
        r["index_has_defaults"] = isinstance(idx.get("defaults"), dict) and len(idx["defaults"]) == 3
        r["index_has_overrides"] = isinstance(idx.get("overrides"), dict) and len(idx["overrides"]) == 3
        r["preset_defaults"] = all(idx["defaults"][k] == "auto" for k in LOCATION_KEYS)
        r["no_override_initially"] = all(idx["overrides"].get(k) is None for k in LOCATION_KEYS)
        fl = st_set.get("file_locations") or []
        r["three_file_locations"] = len(fl) == 3 and len(set(f["file"] for f in fl)) == 3
        r["paths_match_filenames"] = all(f["path"].endswith(f["file"]) for f in fl)
        r["all_default_source"] = all(f["source"] == "default" and f["ok"] for f in fl)
        r["four_paths"] = all(st_set.get(k) for k in
                              ("profiles_path", "settings_path", "main_settings_path", "anchor_path"))
        r["files_exist"] = all(os.path.isfile(st_set[k]) for k in
                               ("profiles_path", "settings_path", "main_settings_path", "anchor_path"))
        r["auto_follows_system"] = resolve_location("auto")[0] == data_root()
        # 外观项仍彼此独立
        _, s1 = j(base + "/__setting_set", {"key": "theme", "value": "dark"})
        r["single_ok"] = bool(s1.get("ok"))
        _, st1a = j(base + "/__state")
        r["theme_changed"] = st1a["settings"]["theme"] == "dark"
        r["others_unchanged"] = (st1a["settings"]["app_name"] == "Trade Proxy" and
                                 st1a["settings"]["accent_color"] == "#5B6FED")
        j(base + "/__setting_set", {"key": "accent_color", "value": "#06B6D4"})
        j(base + "/__setting_set", {"key": "icon_style", "value": "minimal"})
        j(base + "/__setting_set", {"key": "font_scale", "value": 120})
        _, st2a = j(base + "/__state")
        r["appearance_all"] = (st2a["settings"]["accent_color"] == "#06B6D4" and
                               st2a["settings"]["icon_style"] == "minimal" and
                               st2a["settings"]["font_scale"] == 120 and
                               st2a["settings"]["theme"] == "dark")
        _, badc = j(base + "/__setting_set", {"key": "accent_color", "value": "not-a-color"})
        r["invalid_rejected"] = not badc.get("ok")
        _, st_bad = j(base + "/__state")
        r["invalid_keeps_state"] = st_bad["settings"]["accent_color"] == "#06B6D4"
        # 手动覆盖一个位置：写入索引、重启沿用、其它两个不受影响
        d_profiles = os.path.join(HOME_OVERRIDE, "manual_profiles")
        os.makedirs(d_profiles, exist_ok=True)
        _, mv = j(base + "/__setting_set", {"key": "profiles_location", "value": d_profiles})
        r["manual_ok"] = bool(mv.get("ok"))
        _, st1 = j(base + "/__state")
        idx1 = _read_json(anchor_path())
        r["override_saved"] = idx1["overrides"]["profiles_location"] == d_profiles
        r["defaults_unchanged"] = idx1["defaults"]["profiles_location"] == "auto"
        r["manual_path"] = os.path.normcase(os.path.dirname(st1["profiles_path"])) == os.path.normcase(d_profiles)
        r["others_still_default"] = (
            os.path.normcase(os.path.dirname(st1["settings_path"])) == os.path.normcase(HOME_OVERRIDE) and
            os.path.normcase(os.path.dirname(st1["main_settings_path"])) == os.path.normcase(HOME_OVERRIDE))
        r["source_manual"] = any(f["source"] == "manual" for f in st1["file_locations"])
        r["no_file_overwrite"] = os.path.isfile(os.path.join(d_profiles, PROFILES_NAME))
        load_runtime_settings()  # 模拟重启
        _, st2 = j(base + "/__state")
        r["override_persisted"] = os.path.normcase(os.path.dirname(st2["profiles_path"])) == os.path.normcase(d_profiles)
        r["appearance_persisted"] = st2["settings"]["theme"] == "dark" and st2["settings"]["accent_color"] == "#06B6D4"
        # 单项恢复预设默认
        _, cl = j(base + "/__location_default", {"key": "profiles_location"})
        r["clear_override_ok"] = bool(cl.get("ok"))
        idx2 = _read_json(anchor_path())
        r["override_cleared"] = idx2["overrides"]["profiles_location"] is None
        _, st3 = j(base + "/__state")
        r["back_to_default"] = os.path.normcase(os.path.dirname(st3["profiles_path"])) == os.path.normcase(HOME_OVERRIDE)
        # 三个位置互不影响
        d_main = os.path.join(HOME_OVERRIDE, "manual_main")
        os.makedirs(d_main, exist_ok=True)
        j(base + "/__setting_set", {"key": "main_settings_location", "value": d_main})
        _, stm = j(base + "/__state")
        r["main_independent"] = (
            os.path.normcase(os.path.dirname(stm["main_settings_path"])) == os.path.normcase(d_main) and
            os.path.normcase(os.path.dirname(stm["settings_path"])) == os.path.normcase(HOME_OVERRIDE))
        # 预设默认路径无效：明确提示、不写错位置、允许手动改用
        bad_default = os.path.join(HOME_OVERRIDE, "missing_default_dir")
        idx3 = _read_json(anchor_path())
        idx3["defaults"]["settings_location"] = bad_default
        _write_json(anchor_path(), idx3)
        load_runtime_settings()
        _, st4 = j(base + "/__state")
        logs4 = st4.get("logs") or []
        r["invalid_default_notice"] = any("预设默认" in x and "请手动选择保存位置" in x for x in logs4)
        r["invalid_default_no_write"] = not os.path.isfile(os.path.join(bad_default, SETTINGS_NAME))
        badf = [f for f in st4["file_locations"] if f["key"] == "settings_location"][0]
        r["invalid_default_flag"] = (not badf["ok"]) and bool(st4.get("location_issues"))
        good = os.path.join(HOME_OVERRIDE, "manual_settings")
        os.makedirs(good, exist_ok=True)
        _, fx = j(base + "/__setting_set", {"key": "settings_location", "value": good})
        r["manual_fix_ok"] = bool(fx.get("ok"))
        _, st5 = j(base + "/__state")
        r["manual_fix_path"] = os.path.isfile(os.path.join(good, SETTINGS_NAME))
        r["manual_fix_state"] = not st5.get("location_issues")
        # 非法手动选择：拒绝且不改索引
        _, bad_manual = j(base + "/__setting_set",
                          {"key": "profiles_location", "value": "Z:\\trade_not_writable_dir"})
        r["invalid_manual_rejected"] = not bad_manual.get("ok")
        idx4 = _read_json(anchor_path())
        r["index_unchanged_after_reject"] = idx4["overrides"]["profiles_location"] is None
        # 旧版索引格式兼容
        _write_json(anchor_path(), {"profiles_location": "auto",
                                    "settings_location": good,
                                    "main_settings_location": d_main})
        load_runtime_settings()
        idx5 = _read_json(anchor_path())
        r["legacy_index_converted"] = (isinstance(idx5.get("defaults"), dict) and
                                       idx5["overrides"]["settings_location"] == good)
        # 旧格式设置文件兼容
        with open(settings_json_path(), "w", encoding="utf-8") as f:
            json.dump({"save_location": "auto"}, f)
        load_runtime_settings()
        _, stold = j(base + "/__state")
        r["legacy_compat"] = (stold["settings"]["app_name"] == "Trade Proxy" and
                              len(stold.get("settings_meta") or {}) == 8)
        # 全部恢复默认
        _, sv3 = j(base + "/__settings_reset", {})
        r["reset_ok"] = bool(sv3.get("ok"))
        _, st_reset = j(base + "/__state")
        idx6 = _read_json(anchor_path())
        r["reset_state"] = (st_reset["settings"]["app_name"] == "Trade Proxy" and
                            st_reset["settings"]["theme"] == "light" and
                            all(idx6["overrides"].get(k) is None for k in LOCATION_KEYS) and
                            all(f["source"] == "default" and f["ok"] for f in st_reset["file_locations"]))
        # 手动指定本地文件作为保存目标，保存结果写入所选文件
        chosen = os.path.join(HOME_OVERRIDE, "my_chosen_settings.json")
        _, cf = j(base + "/__setting_set", {"key": "settings_location", "value": chosen})
        r["file_target_ok"] = bool(cf.get("ok"))
        _, stf = j(base + "/__state")
        ff = [f for f in stf["file_locations"] if f["key"] == "settings_location"][0]
        r["file_target_mode"] = ff["mode"] == "file" and ff["path"] == chosen
        r["file_target_written"] = os.path.isfile(chosen)
        with open(chosen, "r", encoding="utf-8") as f:
            chosen_data = json.load(f)
        r["file_target_content"] = chosen_data.get("app_name") == "Trade Proxy"
        r["file_target_state_path"] = stf["settings_path"] == chosen
        r["file_target_dir_unchanged"] = (
            os.path.normcase(os.path.dirname(stf["profiles_path"])) == os.path.normcase(HOME_OVERRIDE))
        # 两个 JSON 指向同一文件时拒绝，避免相互覆盖
        _, dup = j(base + "/__setting_set",
                   {"key": "main_settings_location", "value": chosen})
        r["duplicate_target_rejected"] = not dup.get("ok")
        # 模拟重启后仍沿用所选文件
        load_runtime_settings()
        _, stf2 = j(base + "/__state")
        r["file_target_persisted"] = stf2["settings_path"] == chosen
        j(base + "/__settings_reset", {})

        for k, v in r.items():
            out.append("%s=%s" % (k, v))
        ok = (r["panel"] == 200 and r["state"] == 200 and
              r["add_chat"] == 200 and r["add_gen"] == 200 and r["add_edit"] == 200 and
              r["start_both"] == 200 and r["health_chat"] == 200 and
              r["health_gen"] == 200 and r["wrong_path"] == 404 and r["badjson"] == 400 and
              r["test_chat_success"] == "success" and r["test_chat_tokens"] == 12 and
              r["test_gen_success"] == "success" and r["test_edit_success"] == "success" and
              r["test_edit_blocked"] == "blocked" and r["test_unreachable"] == "failure" and
              r["test_generic_hint"] and r["no_http_code_attribution"] and
              r["test_content_filter"] == "failure" and
              r["migrate_model"] and r["migrate_key"] and r["migrate_no_legacy"] and
              r["log_api"] == 200 and r["log_written"] and r["test_detail_in_log"] and
              r["test_generic_in_log"] and r["delete_in_log"] and
              r["retry_timeout_in_state"] and
              r["settings_count"] and r["build_version"] and
              r["app_name_default"] and r["no_source_ref"] and
              r["index_has_defaults"] and r["index_has_overrides"] and
              r["preset_defaults"] and r["no_override_initially"] and
              r["three_file_locations"] and r["paths_match_filenames"] and
              r["all_default_source"] and r["four_paths"] and r["files_exist"] and
              r["auto_follows_system"] and r["single_ok"] and r["theme_changed"] and
              r["others_unchanged"] and r["appearance_all"] and r["invalid_rejected"] and
              r["invalid_keeps_state"] and r["manual_ok"] and r["override_saved"] and
              r["defaults_unchanged"] and r["manual_path"] and r["others_still_default"] and
              r["source_manual"] and r["no_file_overwrite"] and r["override_persisted"] and
              r["appearance_persisted"] and r["clear_override_ok"] and
              r["override_cleared"] and r["back_to_default"] and r["main_independent"] and
              r["invalid_default_notice"] and r["invalid_default_no_write"] and
              r["invalid_default_flag"] and r["manual_fix_ok"] and r["manual_fix_path"] and
              r["manual_fix_state"] and r["invalid_manual_rejected"] and
              r["index_unchanged_after_reject"] and r["legacy_index_converted"] and
              r["legacy_compat"] and r["reset_ok"] and r["reset_state"] and
              r["no_duplicate_panel"] and r["pick_file_available"] and
              r["file_target_ok"] and r["file_target_mode"] and
              r["file_target_written"] and r["file_target_content"] and
              r["file_target_state_path"] and r["file_target_dir_unchanged"] and
              r["duplicate_target_rejected"] and r["file_target_persisted"])
        out.append("RESULT=" + ("PASS" if ok else "FAIL"))
    except Exception as e:
        out.append("EXCEPTION=%s: %s" % (type(e).__name__, e))
        out.append(traceback.format_exc())
        out.append("RESULT=FAIL")
    finally:
        stop_all()
        for s in (console, mock):
            if s is not None:
                try:
                    s.shutdown()
                    s.server_close()
                except Exception:
                    pass
    try:
        with open(os.path.join(real_dir(), "selftest.log"), "w", encoding="utf-8") as f:
            f.write("\n".join(str(x) for x in out) + "\n")
    except Exception:
        pass
    os._exit(0 if ok else 1)


# ---------------------------------------------------------------- 单实例 + 系统托盘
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
    attempts = 4 if _AFTER_UPDATE else 1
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


def setup_tray(form):
    """在 GUI 线程中创建系统托盘图标与右键菜单（显示主界面 / 退出程序）。"""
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


# ---------------------------------------------------------------- 原生 WinForms 界面
MAIN_FORM = None
LAST_STATE = {}
DISCLAIMER = "免责说明：本软件仅供个人本地测试与学习使用，使用者须遵守所在地法律法规及相关服务条款，因不当使用造成的任何后果由使用者自行承担。"


def _win():
    import clr
    clr.AddReference('System.Windows.Forms')
    clr.AddReference('System.Drawing')
    import System.Windows.Forms as WinForms
    from System.Drawing import (Icon, Color, Font, Point, Size, ContentAlignment,
                                Drawing2D, FontStyle)
    Padding = WinForms.Padding
    from System import Action
    return WinForms, Color, Font, Point, Size, Padding, ContentAlignment, Drawing2D, FontStyle, Icon, Action


def _get(path):
    import json, urllib.request
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (CONSOLE_PORT, path),
                                 headers={MANAGER_HEADER: MANAGER_VALUE})
    return json.loads(op.open(req, timeout=8).read())


def _post(path, obj):
    import json, urllib.request
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (CONSOLE_PORT, path),
                                data=json.dumps(obj).encode(),
                                headers={"Content-Type": "application/json",
                                         MANAGER_HEADER: MANAGER_VALUE}, method="POST")
    return json.loads(op.open(req, timeout=8).read())


def _find_profile(pid):
    for p in LAST_STATE.get("profiles", []):
        if p.get("id") == pid:
            return p
    return None


def run_native_ui():
    global MAIN_FORM, LAST_STATE
    WinForms, Color, Font, Point, Size, Padding, ContentAlignment, Drawing2D, FontStyle, Icon, Action = _win()

    # 配色全部来自 ui_theme（与网页 CSS 变量同一份令牌），此处不再硬编码色值
    # 主题状态：由外观设置（APP 全局，与网页端同一来源）驱动，实时套用
    theme_state = {"dark": False, "accent": "#5B6FED", "scale": 100}

    def _hex_rgb(h):
        h = (h or "").strip()
        m = re.fullmatch(r"#[0-9a-fA-F]{6}", h)
        if not m:
            return None
        v = m.group(0)[1:]
        return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)

    def C(name):
        # 随 theme_state 切换 light/dark；所有控件与卡片自绘统一从此取色
        return Color.FromArgb(*ui_theme.rgb(name, dark=theme_state["dark"]))

    def ACCENT():
        # 主色：外观设置里的 accent_color 优先，非法值回落到令牌 brand
        rgb = _hex_rgb(theme_state.get("accent"))
        if rgb is not None:
            return Color.FromArgb(*rgb)
        return C("brand")

    BRAND = ACCENT()
    DARK = C("txt")
    MUTED = C("muted")
    SUB = C("sub")
    OKC = C("ok")
    DANGER = C("warn")
    HOVER = C("hover")
    HOVER_R = C("hover-r")
    BRAND_D = C("brand-d")

    def sync_colors():
        # 主题/主色变化后重算闭包色值变量，供后续所有引用即时生效
        nonlocal BRAND, DARK, MUTED, SUB, OKC, DANGER, HOVER, HOVER_R, BRAND_D
        BRAND = ACCENT()
        DARK = C("txt")
        MUTED = C("muted")
        SUB = C("sub")
        OKC = C("ok")
        DANGER = C("warn")
        HOVER = C("hover")
        HOVER_R = C("hover-r")
        BRAND_D = C("brand-d")

    def apply_theme():
        # 从外观设置读取当前主题/主色/字号（与网页端同源）
        st = APP if isinstance(APP, dict) else {}
        theme_state["dark"] = (str(st.get("theme", "light")).lower() == "dark")
        theme_state["accent"] = st.get("accent_color") or "#5B6FED"
        try:
            theme_state["scale"] = max(80, min(140, int(st.get("font_scale") or 100)))
        except Exception:
            theme_state["scale"] = 100
        sync_colors()
        # 持久控件重着色（创建时只上过一次色，主题变化不会自动刷新）
        try:
            form.BackColor = C("bg")
            header.BackColor = C("card"); lblTitle.ForeColor = DARK
            bar.BackColor = C("card"); lblConsole.ForeColor = MUTED
            lblStat.ForeColor = C("brand-ink"); lblStat.BackColor = C("brand-soft")
            listPanel.BackColor = C("bg")
            logBar.BackColor = C("card"); logScope.ForeColor = C("scope-fg")
            logBox.BackColor = C("log-bg")
            footer.ForeColor = MUTED; footer.BackColor = C("card")
            lblTitle.Font = _sys_font(16, True)
            lblConsole.Font = _sys_font(9)
            logScope.Font = _sys_font(9)
            footer.Font = _sys_font(9)
            btnAll.Font = _sys_font(9)
        except Exception:
            pass
        # 工具栏/返回全部按钮按当前主色重绑 hover（with_hover 会先卸旧处理器，避免堆叠）
        try:
            with_hover(btnAdd, BRAND, BRAND_D, Color.White)
            with_hover(btnStartAll, C("card"), HOVER, DARK)
            with_hover(btnSettings, C("card"), HOVER, DARK)
            with_hover(btnAll, C("card"), HOVER, BRAND)
        except Exception:
            pass
        # 强制卡片重建：卡片颜色在创建/自绘时取 C()，sig 不变不会重画
        try:
            card_sig[0] = ""
        except Exception:
            pass
        try:
            form.Refresh()
        except Exception:
            pass
    import ctypes
    import System.Drawing as SD

    # 全界面统一使用「系统默认字体」族，仅保留必要的字号 / 粗体层级
    try:
        SYS_FONT_FAMILY = WinForms.Control.DefaultFont.FontFamily.Name
    except Exception:
        try:
            SYS_FONT_FAMILY = SD.SystemFonts.DefaultFont.FontFamily.Name
        except Exception:
            SYS_FONT_FAMILY = "Segoe UI"

    def _sys_font(size=9, bold=False):
        # 字号随外观设置的 font_scale 缩放，与网页端 root font-size 缩放对齐
        sz = size * theme_state["scale"] / 100.0
        return Font(SYS_FONT_FAMILY, float(sz),
                    FontStyle.Bold if bold else FontStyle.Regular)

    def _gear_bitmap():
        # 齿轮用 GDI 绘制：系统默认字体未必含 U+2699，用图标字体会显示成方框
        import math
        bmp = SD.Bitmap(20, 20)
        g = SD.Graphics.FromImage(bmp)
        try:
            g.SmoothingMode = Drawing2D.SmoothingMode.AntiAlias
            g.Clear(Color.Transparent)
            col = C("brand-ink")
            pen = SD.Pen(col, 2)
            g.DrawEllipse(pen, 6, 6, 8, 8)
            for i in range(8):
                a = i * math.pi / 4
                g.DrawLine(pen,
                           float(10 + 5.5 * math.cos(a)), float(10 + 5.5 * math.sin(a)),
                           float(10 + 9.0 * math.cos(a)), float(10 + 9.0 * math.sin(a)))
            g.FillEllipse(SD.SolidBrush(col), 8, 8, 4, 4)
        finally:
            g.Dispose()
        return bmp

    # ---- 弹窗统一样式助手（复用主界面视觉语言） ----
    def _dlg_header(dlg, title):
        head = WinForms.Panel()
        head.Dock = WinForms.DockStyle.Top
        head.Height = 48
        head.BackColor = C("card")
        t = WinForms.Label()
        t.Text = title
        t.Font = _sys_font(14, True)
        t.ForeColor = DARK
        t.AutoSize = True
        t.Location = Point(18, 12)
        head.Controls.Add(t)
        dlg.Controls.Add(head)

    def _styled_label(parent, x, y, text, w=110, h=28):
        l = WinForms.Label()
        l.Text = text
        l.Size = Size(w, h)
        l.Location = Point(x, y)
        l.TextAlign = ContentAlignment.MiddleRight
        l.Font = _sys_font(9)
        l.ForeColor = DARK
        parent.Controls.Add(l)
        return l

    def _styled_menu(items, on_pick):
        # 浅蓝风格下拉菜单；hover 高亮由鼠标事件接管，避免系统蓝色高亮
        m = WinForms.ContextMenuStrip()
        m.Font = _sys_font(9)
        m.BackColor = C("input-bg")
        m.ForeColor = DARK
        m.ShowImageMargin = False
        m.ShowCheckMargin = False
        m.Padding = Padding(4)
        for o in items:
            _v = str(o)
            mi = m.Items.Add(_v)
            mi.Font = _sys_font(9)
            mi.ForeColor = DARK
            mi.BackColor = C("input-bg")
            mi.Padding = Padding(12, 6, 12, 6)
            mi.Margin = Padding(0)

            def _mi_enter(s, e, it=mi):
                it.BackColor = C("menu-hover")

            def _mi_leave(s, e, it=mi):
                it.BackColor = C("input-bg")

            mi.MouseEnter += _mi_enter
            mi.MouseLeave += _mi_leave
            mi.Click += safe(lambda s, e, v=_v: on_pick(v))
        return m

    def _styled_input(parent, x, y, w, text="", readonly=False,
                      password=False, menu_items=None):
        """浅蓝圆角容器 + 10px 内边距；有 menu_items 时附带 ▼ 下拉按钮"""
        holder = WinForms.Panel()
        holder.Size = Size(w, 28)
        holder.Location = Point(x, y)
        holder.BackColor = C("input-bg")
        _round(holder, 6)
        box = WinForms.TextBox()
        box.Font = _sys_font(9)
        box.ForeColor = DARK
        box.BackColor = C("input-bg")
        box.BorderStyle = getattr(WinForms.BorderStyle, "None")
        box.AutoSize = False
        box.Height = 22
        box.Location = Point(10, 3)
        box.Text = text
        box.ReadOnly = readonly
        if password:
            box.PasswordChar = "*"
        inner_w = w - 20
        if menu_items:
            inner_w -= 24
            arrow = WinForms.Button()
            arrow.Text = "\u25bc"
            arrow.Size = Size(24, 22)
            arrow.Location = Point(w - 30, 3)
            arrow.Font = _sys_font(9)
            arrow.ForeColor = DARK
            arrow.BackColor = C("input-bg")
            arrow.FlatStyle = WinForms.FlatStyle.Flat
            arrow.FlatAppearance.BorderSize = 0
            arrow.FlatAppearance.MouseOverBackColor = C("menu-hover")
            arrow.FlatAppearance.MouseDownBackColor = C("menu-down")
            m = _styled_menu(menu_items, lambda v: setattr(box, "Text", v))
            arrow.Click += safe(lambda s, e, mm=m, h=holder:
                                mm.Show(h, Point(10, h.Height)))
            holder.Controls.Add(arrow)
        box.Width = inner_w
        holder.Controls.Add(box)
        parent.Controls.Add(holder)
        return holder, box

    def _styled_button(parent, x, y, text, primary=False, w=88, h=30):
        b = WinForms.Button()
        b.Text = text
        b.Size = Size(w, h)
        b.Location = Point(x, y)
        if primary:
            with_hover(b, BRAND, BRAND_D, Color.White)
        else:
            with_hover(b, C("card"), HOVER, DARK)
        # with_hover 已统一处理 FlatStyle / 无边框 / 圆角，不重复设置
        parent.Controls.Add(b)
        return b

    def _hide_sb(hwnd):
        # 仅视觉隐藏原生滚动条，保留鼠标滚轮滚动能力
        try:
            ctypes.windll.user32.ShowScrollBar(int(hwnd), 3, 0)
        except Exception:
            pass

    class _RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_int), ("top", ctypes.c_int),
                    ("right", ctypes.c_int), ("bottom", ctypes.c_int)]

    def _no_bar_wndproc(self, m):
        # 隐藏原生滚动条：保留 WS_VSCROLL 样式（滚轮仍可滚动），但把滚动条占用空间交还内容区，避免右侧灰条
        if m.Msg == 0x83:  # WM_NCCALCSIZE
            try:
                WinForms.Control.WndProc(self, m)
            except Exception:
                pass
            try:
                if m.WParam:
                    rect = _RECT.from_address(int(m.LParam))
                    rect.right += ctypes.windll.user32.GetSystemMetrics(2)  # SM_CXVSCROLL
            except Exception:
                pass
            try:
                _hide_sb(self.Handle)
            except Exception:
                pass
            return
        try:
            WinForms.Control.WndProc(self, m)
        except Exception:
            pass
        if m.Msg in (0x85, 0x114, 0x115, 0x111, 0x05):  # NCPAINT / VSCROLL / HSCROLL / COMMAND / SIZE
            try:
                _hide_sb(self.Handle)
            except Exception:
                pass

    class ScrollNoBarFLP(WinForms.FlowLayoutPanel):
        # 配置列表区域：填充剩余空间并随内容滚动，完全隐藏滚动条且不占空间
        def WndProc(self, m):
            _no_bar_wndproc(self, m)

    def safe(handler):
        # 所有按钮点击统一捕获异常，写日志 + 弹提示，避免未处理崩溃
        def _w(s, e):
            try:
                return handler(s, e)
            except Exception as ex:
                report_error(ex)
        return _w

    def _round(ctl, radius=8):
        # 通过裁剪 Region 实现圆角（按钮 / 输入框）
        def _do():
            try:
                w = ctl.Width
                h = ctl.Height
                if w <= 0 or h <= 0:
                    return
                r = min(radius, w // 2, h // 2)
                if r <= 0:
                    return
                path = SD.Drawing2D.GraphicsPath()
                path.AddArc(0, 0, r, r, 180, 90)
                path.AddArc(w - r, 0, r, r, 270, 90)
                path.AddArc(w - r, h - r, r, r, 0, 90)
                path.AddArc(0, h - r, r, r, 90, 90)
                path.CloseAllFigures()
                ctl.Region = SD.Region(path)
            except Exception:
                pass
        _do()
        try:
            ctl.Resize += lambda s, e: _do()
        except Exception:
            pass
        return ctl

    def with_hover(b, base, hover, fore=None):
        if fore is not None:
            b.ForeColor = fore
        b.BackColor = base
        try:
            b.FlatStyle = WinForms.FlatStyle.Flat
            b.FlatAppearance.BorderSize = 0
        except Exception:
            pass
        _round(b, 8)

        def _enter(s, e):
            b.BackColor = hover
            try:
                b.Invalidate()
            except Exception:
                pass

        def _leave(s, e):
            b.BackColor = base
            try:
                b.Invalidate()
            except Exception:
                pass

        # 重绑前先卸掉上一轮的处理器，避免主题反复切换时 MouseEnter/Leave 管理器无限堆叠
        prev = getattr(b, "Tag", None)
        if isinstance(prev, dict) and prev.get("_he") is not None:
            try:
                b.MouseEnter -= prev["_he"]
            except Exception:
                pass
            try:
                b.MouseLeave -= prev["_hl"]
            except Exception:
                pass
        b.MouseEnter += _enter
        b.MouseLeave += _leave
        b.Tag = dict(prev) if isinstance(prev, dict) else {}
        b.Tag["_he"], b.Tag["_hl"] = _enter, _leave

    form = WinForms.Form()
    MAIN_FORM = form
    form.Text = APP.get("app_name", "Trade Proxy")
    form.Size = Size(1180, 860)
    form.MinimumSize = Size(1100, 640)
    form.BackColor = C("bg")
    form.StartPosition = WinForms.FormStartPosition.CenterScreen
    try:
        form.Icon = Icon.ExtractAssociatedIcon(sys.executable)
    except Exception:
        pass

    # 顶部标题栏
    header = WinForms.Panel()
    header.Dock = WinForms.DockStyle.Top
    header.Height = 54
    header.BackColor = C("card")
    lblTitle = WinForms.Label()
    lblTitle.Text = APP.get("app_name", "Trade Proxy")
    lblTitle.Font = _sys_font(16, True)
    lblTitle.AutoSize = True
    lblTitle.Location = Point(18, 15)
    lblTitle.ForeColor = DARK
    header.Controls.Add(lblTitle)
    # 「运行中 x / 共 y」已移到工具栏（启动全部 与 设置 之间）
    lblConsole = WinForms.Label()
    lblConsole.AutoSize = True
    lblConsole.Location = Point(200, 21)
    lblConsole.ForeColor = MUTED
    lblConsole.Font = _sys_font(9)
    header.Controls.Add(lblConsole)

    # 工具栏（位于标题行下方）：左侧「＋添加配置 / 启动全部」，右侧齿轮图标打开设置
    # 已移除：启动选中、停止选中、下次打开自动恢复运行中的配置、退出程序
    bar = WinForms.Panel()
    bar.Dock = WinForms.DockStyle.Top
    bar.Height = 52
    bar.BackColor = C("card")
    btnAdd = WinForms.Button(); btnAdd.Text = "＋ 添加配置"
    btnStartAll = WinForms.Button(); btnStartAll.Text = "启动全部"
    btnSettings = WinForms.Button()
    btnSettings.Text = ""
    btnSettings.Image = _gear_bitmap()      # GDI 绘制，不依赖图标字体
    btnSettings.ImageAlign = ContentAlignment.MiddleCenter
    btnSettings.Width = 34
    btnSettings.Height = 30
    with_hover(btnAdd, BRAND, BRAND_D, Color.White)
    with_hover(btnStartAll, C("card"), HOVER, DARK)
    with_hover(btnSettings, C("card"), HOVER, DARK)
    x = 14
    for b in (btnAdd, btnStartAll):
        b.AutoSize = True
        b.Height = 30
        b.Location = Point(x, 11)
        bar.Controls.Add(b)
        x += b.Width + 8
    for b in (btnAdd, btnStartAll, btnSettings):
        _round(b, 8)
    # 「运行中 x / 共 y」：顺序上位于 启动全部 与 右侧设置图标 之间
    lblStat = WinForms.Label()
    lblStat.AutoSize = True
    lblStat.Location = Point(x + 4, 14)
    lblStat.Text = "运行中 0 / 共 0"
    lblStat.ForeColor = C("brand-ink")
    lblStat.BackColor = C("brand-soft")
    lblStat.Padding = Padding(8, 2, 8, 2)
    bar.Controls.Add(lblStat)
    btnSettings.Location = Point(bar.ClientSize.Width - btnSettings.Width - 14, 11)
    bar.Controls.Add(btnSettings)

    def _bar_resize(s, e):
        # 窗口宽度变化时设置图标始终贴工具栏右侧
        try:
            btnSettings.Left = bar.ClientSize.Width - btnSettings.Width - 14
        except Exception:
            pass

    bar.Resize += _bar_resize

    # 配置列表：一行两个配置项（LeftToRight + 自动换行 + 每两张强制断行）
    listPanel = ScrollNoBarFLP()
    listPanel.Dock = WinForms.DockStyle.Fill
    listPanel.AutoScroll = True
    listPanel.FlowDirection = WinForms.FlowDirection.LeftToRight
    listPanel.WrapContents = True
    listPanel.BackColor = C("bg")
    listPanel.Padding = Padding(14, 14, 14, 14)

    # 日志区：顶部「范围条」(当前查看范围 + 返回全部) + 日志正文。
    # V11.38 起与 Web 端统一为「选中联动」：点配置卡片即切换日志范围，
    # 不再放下拉框，避免多余控件、也避免配置名在界面上重复出现两处。
    logPanel = WinForms.Panel()
    logPanel.Dock = WinForms.DockStyle.Bottom
    logPanel.Height = 220
    logBar = WinForms.Panel()
    logBar.Dock = WinForms.DockStyle.Top
    logBar.Height = 28
    logBar.BackColor = C("card")
    logScope = WinForms.Label()
    logScope.Text = "全部配置"
    logScope.AutoSize = False
    logScope.Width = 320
    logScope.Height = 28
    logScope.Location = Point(10, 0)
    logScope.TextAlign = ContentAlignment.MiddleLeft
    logScope.Font = _sys_font(9)
    logScope.ForeColor = C("scope-fg")
    btnAll = WinForms.Button()
    btnAll.Text = "返回全部"
    btnAll.Width = 84
    btnAll.Height = 22
    btnAll.Visible = False
    btnAll.Font = _sys_font(9)
    with_hover(btnAll, C("card"), HOVER, BRAND)
    logBar.Controls.Add(logScope)
    logBar.Controls.Add(btnAll)

    def _logbar_resize(s, e):
        # 「返回全部」始终贴范围条右侧；范围文字宽度随之收缩，避免重叠
        try:
            btnAll.Left = logBar.ClientSize.Width - btnAll.Width - 10
            btnAll.Top = (logBar.ClientSize.Height - btnAll.Height) // 2
            logScope.Width = max(120, btnAll.Left - 20)
        except Exception:
            pass

    logBar.Resize += _logbar_resize
    # 日志框：原生垂直滚动条（可拖动回看历史）；每条日志严格一行，不折行
    logBox = WinForms.TextBox()
    logBox.Dock = WinForms.DockStyle.Fill
    logBox.Multiline = True
    logBox.ReadOnly = True
    logBox.ScrollBars = WinForms.ScrollBars.Vertical
    logBox.WordWrap = False
    logBox.BackColor = C("log-bg")
    logPanel.Controls.Add(logBox)
    logPanel.Controls.Add(logBar)
    # 不显式指定字体：TextBox 原生默认即系统默认字体，避免自建 Font 影响多行行高

    # 底部免责声明（固定显示在界面最底部）
    footer = WinForms.Label()
    footer.Dock = WinForms.DockStyle.Bottom
    footer.Height = 30
    footer.TextAlign = ContentAlignment.MiddleCenter
    footer.ForeColor = MUTED
    footer.Font = _sys_font(9)
    footer.BackColor = C("card")

    # 关键：WinForms 的 Dock 布局按 Controls 集合【逆序】处理（后添加的先停靠）。
    # Fill 区必须最先添加（索引 0、最后参与布局），才能拿到被 Top/Bottom 扣除后的剩余空间。
    # header 比 bar 晚添加 → 逆序处理时 header 先停靠在最顶部，标题行位于「添加配置」上方。
    form.Controls.Add(listPanel)
    form.Controls.Add(bar)
    form.Controls.Add(header)
    form.Controls.Add(logPanel)
    form.Controls.Add(footer)

    # V11.13：两列网格卡片（一行两个配置项），卡片内三行：
    #   行1 [配置名]
    #   行2 [模型名(只读)][对话 chat(只读)][:端口]
    #   行3 [测试连接][编辑][复制地址][删除]
    #   .................................. 右侧 [启动/停止] 垂直居中（跨三行）
    # 接口类型与模型均为「添加/编辑配置」时选定值的只读展示，卡片上不可切换。
    def _card_width():
        try:
            base = form.ClientSize.Width or 1100
        except Exception:
            base = 1100
        # 68 = 列表左右 padding(28) + 滚动条余量 + 列间安全余量；
        # 配合 Margin.Right=6，保证 2*(W+6) 明显小于可用宽度，稳定两列。
        return max(430, (int(base) - 68) // 2)

    def _info_label(text):
        """只读信息胶囊：值只来自添加/编辑配置时选定的项，卡片上不可切换"""
        l = WinForms.Label()
        l.Text = text
        l.AutoSize = False
        l.Height = 26
        l.TextAlign = ContentAlignment.MiddleLeft
        l.Font = _sys_font(9.5)
        l.ForeColor = C("brand-ink")
        l.BackColor = C("input-bg")
        l.Padding = Padding(10, 0, 8, 0)
        try:
            l.AutoEllipsis = True
        except Exception:
            pass
        # 宽度贴合文字，避免拉满整行显得空旷
        try:
            l.Width = WinForms.TextRenderer.MeasureText(text, l.Font).Width + 22
        except Exception:
            l.Width = max(84, min(260, len(text) * 8 + 22))
        _round(l, 6)
        return l

    # 选中联动状态：当前选中的配置 id（None = 全部配置），与 Web 端 selProfile 一致。
    # 用单元素列表作闭包可变容器，避免嵌套函数里 nonlocal 的兼容性问题。
    selProfile = [None]
    last_painted_sel = [None]     # 上次已绘制的选中态，用于抑制无谓重绘

    def apply_log_view(view):
        """只做「契约字段 → 控件」绑定；视图数据全部由 build_view() 计算。"""
        # 选中的配置被删除时由契约回落到「全部配置」，此处只同步本端选中态
        selProfile[0] = view.get("selected_id")
        logScope.Text = view.get("log_scope") or "全部配置"
        btnAll.Visible = (selProfile[0] is not None)
        _txt = "\r\n".join(view.get("log_lines") or [])
        # 仅在文本变化时才重设，避免定时刷新把正在回看历史的用户拉回底部
        if logBox.Text != _txt:
            logBox.Text = _txt
            _last = _txt.rfind("\r\n")
            logBox.SelectionStart = (_last + 2) if _last >= 0 else 0
            logBox.ScrollToCaret()
            try:
                logBox.Invalidate(True)
                logBox.Update()
            except Exception:
                pass

    def repaint_selection(force=False):
        """仅在选中态变化（或卡片刚重建）时重绘，避免 1.5s 定时刷新造成闪烁。"""
        cur = selProfile[0]
        if not force and cur == last_painted_sel[0]:
            return
        last_painted_sel[0] = cur
        try:
            for c in listPanel.Controls:
                c.Invalidate(True)
        except Exception:
            pass

    def set_sel(pid):
        # 再点一次已选中的卡片 → 取消选中，回到「全部配置」
        selProfile[0] = None if selProfile[0] == pid else pid
        repaint_selection()
        try:
            # 本地即时重算视图（build_view 是纯函数），不必等下一次轮询
            apply_log_view(build_view(LAST_STATE or {}, {"sel_id": selProfile[0]}))
        except Exception:
            pass

    btnAll.Click += safe(lambda s, e: set_sel(None))

    def _on_card_click(pid):
        set_sel(pid)

    def build_card(p):
        running = bool(p.get("running"))
        card = WinForms.Panel()
        card.Width = _card_width()
        card.Height = 116                     # 三行内容卡片
        card.Margin = Padding(0, 0, 6, 10)
        card.BackColor = C("running-card") if running else C("card")
        line_color = OKC if running else BRAND
        _round(card, 14)

        def _card_paint(s, e):
            # 圆角区域内自绘左侧强调线；选中时叠加品牌蓝描边 + 淡光晕
            # （对齐 Web 端 .item.sel 的 border-color + 3px box-shadow）
            try:
                g = e.Graphics
                g.SmoothingMode = Drawing2D.SmoothingMode.AntiAlias
                apen = SD.Pen(line_color)
                apen.Width = 3
                g.DrawLine(apen, 4, 12, 4, card.Height - 12)
                if selProfile[0] == p["id"]:
                    w, h = card.Width, card.Height
                    r = 14

                    def _border_path(inset):
                        path = SD.Drawing2D.GraphicsPath()
                        x, y = inset, inset
                        ww, hh = w - 2 * inset, h - 2 * inset
                        rr = min(r, ww // 2, hh // 2)
                        if rr <= 0:
                            return None
                        path.AddArc(x, y, rr, rr, 180, 90)
                        path.AddArc(x + ww - rr, y, rr, rr, 270, 90)
                        path.AddArc(x + ww - rr, y + hh - rr, rr, rr, 0, 90)
                        path.AddArc(x, y + hh - rr, rr, rr, 90, 90)
                        path.CloseAllFigures()
                        return path

                    glow = _border_path(2)
                    edge = _border_path(3)
                    if glow is not None:
                        g.DrawPath(SD.Pen(C("sel-glow"), 3), glow)
                    if edge is not None:
                        g.DrawPath(SD.Pen(BRAND, 2), edge)
            except Exception:
                pass

        card.Paint += _card_paint
        card.Click += lambda s, e: _on_card_click(p["id"])

        # 三行内容：行1 y=12(配置名)，行2 y=44(模型/接口/端口)，行3 y=76(操作按钮)，卡片高 116
        ry1 = 12
        ry2 = 44
        ry3 = 76
        gap = 7
        info_gap = 8

        # ---------- 行1：配置名（独占一行）----------
        name = WinForms.Label()
        name.Text = p.get("name", "")
        name.Font = _sys_font(11, True)
        name.AutoSize = False
        name.Width = 320
        name.Height = 26
        name.TextAlign = ContentAlignment.MiddleLeft
        name.Location = Point(16, ry1)
        name.ForeColor = DARK
        try:
            name.AutoEllipsis = True
        except Exception:
            pass
        card.Controls.Add(name)

        port = WinForms.Label()
        port.Text = "端口 :%d" % int(p.get("port", 0))
        # 行2 第三个信息位：带「端口」前缀，宽度按文字自适应，位置在锚定段计算
        port.AutoSize = False
        port.Height = 22
        port.TextAlign = ContentAlignment.MiddleLeft
        port.Location = Point(16, ry2 + 2)
        port.ForeColor = SUB
        port.Font = _sys_font(9.5)
        try:
            port.Width = WinForms.TextRenderer.MeasureText(port.Text, port.Font).Width + 8
        except Exception:
            port.Width = 84
        card.Controls.Add(port)

        # ---------- 接口类型：只读短标签由 build_view 契约下发 ----------
        lblType = _info_label(p.get("endpoint_short") or
                             ENDPOINT_SHORT.get(p.get("endpoint_type", "chat"),
                                               p.get("endpoint_type", "chat")))
        lblType.Location = Point(16, ry2)
        card.Controls.Add(lblType)

        # ---------- 模型：只读展示「添加配置」时选定的模型名 ----------
        lblModel = _info_label(p.get("model", "") or "未设置模型")
        lblModel.Location = Point(16, ry2)
        card.Controls.Add(lblModel)

        # ---------- 操作按钮（启动/停止右侧垂直居中，其余四个在行3）----------
        def _mk(t, w):
            b = WinForms.Button()
            b.Text = t
            b.Width = w
            b.Height = 28
            b.Margin = Padding(0)
            return b

        btnToggle = _mk("停止" if running else "启动", 66)
        btnTest = _mk("测试连接", 62)
        btnEdit = _mk("编辑", 42)
        btnCopy = _mk("复制地址", 62)
        btnDel = _mk("删除", 42)

        # 启动/停止 单键原位切换：颜色随状态变化（运行=红/停止，停止=蓝/启动）
        toggle_style = {"base": DANGER if running else BRAND,
                        "hover": HOVER_R if running else BRAND_D}

        def _t_enter(s, e):
            btnToggle.BackColor = toggle_style["hover"]
            try:
                btnToggle.Invalidate()
            except Exception:
                pass

        def _t_leave(s, e):
            btnToggle.BackColor = toggle_style["base"]
            try:
                btnToggle.Invalidate()
            except Exception:
                pass

        btnToggle.BackColor = toggle_style["base"]
        btnToggle.ForeColor = Color.White
        try:
            btnToggle.FlatStyle = WinForms.FlatStyle.Flat
            btnToggle.FlatAppearance.BorderSize = 0
        except Exception:
            pass
        _round(btnToggle, 8)
        btnToggle.MouseEnter += _t_enter
        btnToggle.MouseLeave += _t_leave

        def _on_toggle(s, e, pid=p["id"], run=running):
            # 点击后原位切换：启动↔停止，立即更新按钮文字与颜色；1.5s 后 refresh 依据后端状态重建确认
            if run:
                do_stop([pid])
                btnToggle.Text = "启动"
                toggle_style["base"] = BRAND
                toggle_style["hover"] = BRAND_D
                btnToggle.BackColor = BRAND
            else:
                do_start([pid])
                btnToggle.Text = "停止"
                toggle_style["base"] = DANGER
                toggle_style["hover"] = HOVER_R
                btnToggle.BackColor = DANGER
            try:
                btnToggle.Invalidate()
            except Exception:
                pass

        btnToggle.Click += safe(_on_toggle)

        # 其余操作按钮（含各自点击报错提示）
        btnTest.Click += safe(lambda s, e, pid=p["id"]: do_test(pid))
        btnEdit.Click += safe(lambda s, e, pid=p["id"]: open_profile_dialog(pid))
        btnCopy.Click += safe(lambda s, e, pid=p["id"]: do_copy(pid))
        btnDel.Click += safe(lambda s, e, pid=p["id"]: do_delete(pid))
        with_hover(btnTest, C("card"), HOVER, DARK)
        with_hover(btnEdit, C("card"), HOVER, DARK)
        with_hover(btnCopy, C("card"), HOVER, DARK)
        with_hover(btnDel, C("card"), HOVER_R, DANGER)

        # 接口类型/模型均为只读展示，需修改请走「编辑」对话框

        # ---------- 三行锚定布局 ----------
        W = card.Width
        right = W - 14
        # 启动/停止：贴右侧、跨三行垂直居中（状态由按钮文字+颜色表达）
        btnToggle.Location = Point(right - btnToggle.Width,
                                   (card.Height - btnToggle.Height) // 2)
        content_right = btnToggle.Location.X - gap

        # 行2：模型名 → 对话 chat → 端口；先为端口预留宽度，两个信息条按剩余空间收紧
        avail = max(180, content_right - 16 - (port.Width + info_gap))
        # 先按「对话 chat」的实际宽度预留，剩余空间尽量给长模型名
        lblType.Width = min(lblType.Width, max(90, avail // 3))
        lblModel.Width = min(lblModel.Width,
                             max(120, avail - lblType.Width - info_gap))
        lblModel.Location = Point(16, ry2)
        lblType.Location = Point(lblModel.Right + info_gap, ry2)
        port.Location = Point(lblType.Right + info_gap, ry2 + 2)

        # 行3：测试连接 / 编辑 / 复制地址 / 删除，从左侧依次排列
        x = 16
        for b in (btnTest, btnEdit, btnCopy, btnDel):
            b.Location = Point(x, ry3)
            x += b.Width + gap

        for c in (btnToggle, btnTest, btnEdit, btnCopy, btnDel):
            card.Controls.Add(c)

        # WinForms 的 Click 不会从子控件冒泡到父 Panel：只挂 card.Click 时，
        # 点配置名 / 模型 / 接口 / 端口这些只读标签完全没反应。这里显式给
        # 四个只读标签补挂选中回调；按钮保留各自操作（对齐 Web 端点按钮不选中）。
        for child in (name, port, lblType, lblModel):
            try:
                child.Click += lambda s, e, pid=p["id"]: _on_card_click(pid)
                child.Cursor = WinForms.Cursors.Hand
            except Exception:
                pass
        try:
            card.Cursor = WinForms.Cursors.Hand
        except Exception:
            pass
        return card

    def do_start(ids):
        if ids:
            _post("/__start", {"ids": ids})

    def do_stop(ids):
        if ids:
            _post("/__stop", {"ids": ids})

    def do_test(pid):
        try:
            r = _post("/__test", {"id": pid})
            WinForms.MessageBox.Show(str(r.get("message", "")), "连接性测试")
        except Exception as e:
            WinForms.MessageBox.Show(str(e), "错误")

    def do_copy(pid):
        p = _find_profile(pid)
        if p:
            try:
                WinForms.Clipboard.SetText(p.get("url", ""))
            except Exception:
                pass

    def do_delete(pid):
        _post("/__delete", {"id": pid})

    card_sig = [""]
    last_log_n = [-1]

    _last_card_w = [0]

    def _on_list_resize(s, e):
        # 窗口宽度变化时按新宽度重建卡片（卡片内为绝对定位，需整体重排）
        w = _card_width()
        if w != _last_card_w[0]:
            _last_card_w[0] = w
            card_sig[0] = ""      # 交由下一次 refresh 重建，不打断当前交互

    listPanel.Resize += _on_list_resize

    def refresh():
        global LAST_STATE
        # 外观设置（主题/主色/字号）变化后实时套用：仅在签名变化时重做，避免每轮轮询重画
        _tsig = "%s|%s|%s" % (APP.get("theme"), APP.get("accent_color"),
                               APP.get("font_scale"))
        if _tsig != getattr(refresh, "_tsig", None):
            refresh._tsig = _tsig
            apply_theme()
        # 把本端自己的选中态作为 ui_intent 传给契约层；后端不保存 UI 状态
        _sel = selProfile[0] or ""
        try:
            s = _get("/__state?sel=%s" % urllib.parse.quote(str(_sel), safe=""))
        except Exception as e:
            lblStat.Text = "状态刷新失败：%s" % str(e)[:60]
            return
        LAST_STATE = s
        # 契约是唯一视图数据源；缺失时本地兜底重算，保证旧后端也能跑
        view = s.get("view") or build_view(s, {"sel_id": selProfile[0]})
        profiles = s.get("profiles", [])
        _stat = view.get("stat") or {}
        lblStat.Text = "运行中 %d / 共 %d" % (_stat.get("running", 0), _stat.get("total", len(profiles)))
        lblConsole.Text = "控制台端口:%s" % view.get("console_port")
        # 仅当配置集合/运行状态/接口类型/模型变化时才重建卡片，避免打断交互
        sig = "|".join("%s:%s:%s:%s:%s:%s" % (
            c.get("id"), c.get("name"), int(c.get("port", 0) or 0),
            "1" if c.get("running") else "0",
            c.get("endpoint_label", ""), c.get("model", "")) for c in view.get("cards", []))
        rebuilt = (sig != card_sig[0])
        if rebuilt:
            card_sig[0] = sig
            listPanel.SuspendLayout()
            listPanel.Controls.Clear()
            for i, c in enumerate(view.get("cards", [])):
                # 卡片字段全部来自契约，不再从 profiles 里二次拼装
                card = build_card(c)
                listPanel.Controls.Add(card)
                # 每两张卡片强制断行，稳定保持"一行两个配置项"
                try:
                    listPanel.SetFlowBreak(card, (i % 2) == 1)
                except Exception:
                    pass
            listPanel.ResumeLayout()
        # 范围条/日志正文/选中态回落全部由契约驱动
        apply_log_view(view)
        repaint_selection(force=rebuilt)
        try:
            _hide_sb(listPanel.Handle)
        except Exception:
            pass
        footer.Text = "%s    %s" % (DISCLAIMER, view.get("build_version", ""))

    def open_profile_dialog(pid=None):
        _title = "编辑配置" if pid else "添加配置"
        dlg = WinForms.Form()
        dlg.Text = _title
        dlg.Size = Size(540, 500)
        dlg.BackColor = C("card")
        dlg.Font = _sys_font(9)          # 所有子控件继承系统默认字体
        dlg.StartPosition = WinForms.FormStartPosition.CenterParent
        dlg.FormBorderStyle = WinForms.FormBorderStyle.FixedDialog
        dlg.MaximizeBox = False
        dlg.MinimizeBox = False
        cur = _find_profile(pid) if pid else {}
        EP = LAST_STATE.get("endpoints", {})
        _running = False
        if pid:
            for _p in LAST_STATE.get("profiles", []):
                if _p.get("id") == pid and _p.get("running"):
                    _running = True
                    break
        fields = [("name", "名称", "text"), ("port", "端口", "int"),
                  ("endpoint_type", "接口类型", "enum:chat,generations,edits"),
                  ("upstream", "上游地址", "text"), ("model", "模型", "text"),
                  ("api_key", "API Key", "text"), ("timeout", "超时(秒)", "int"),
                  ("retry_timeout", "重试预算(秒)", "int"),
                  ("test_prompt", "测试提示", "text"), ("test_image_url", "测试图片URL", "text"),
                  ("test_options", "附加参数JSON", "text")]
        y = 62
        ctrls = {}
        required = ("name", "upstream", "model", "api_key")
        for (k, lab, typ) in fields:
            _styled_label(dlg, 16, y,
                          ("* " if k in required else "") + lab, 110, 28)
            if typ == "int":
                _, c = _styled_input(
                    dlg, 140, y, 330,
                    str(cur.get(k) if cur.get(k) not in (None, "")
                        else DEFAULTS.get(k, "")))
            elif typ.startswith("enum"):
                _opts = typ.split(":")[1].split(",")
                _, c = _styled_input(
                    dlg, 140, y, 330,
                    str(cur.get(k) or DEFAULTS.get(k, "")),
                    readonly=True, menu_items=_opts)
            else:
                # 新增配置时用 DEFAULTS 预填；编辑时保持原值（含用户故意留空）
                _fallback = DEFAULTS.get(k, "") if not pid else ""
                _val = cur.get(k) if cur.get(k) not in (None, "") else _fallback
                _, c = _styled_input(dlg, 140, y, 330, str(_val),
                                     password=(k == "api_key"))
            ctrls[k] = c
            y += 34
        # 标题条与设置弹窗共用同一助手（Dock 顺序：无 Fill 控件，绝对定位不受影响）
        _dlg_header(dlg, _title)
        ctrls["endpoint_type"].TextChanged += lambda s, e: (
            setattr(ctrls["upstream"], "Text",
                    (EP.get(ctrls["endpoint_type"].Text) or {}).get("url", ""))
            if ctrls["endpoint_type"].Text else None)
        # 新增且保持默认 chat 时不触发 TextChanged，这里主动补上上游地址
        if not pid and not ctrls["upstream"].Text:
            ctrls["upstream"].Text = (EP.get("chat") or {}).get("url", "")

        def save(s, e):
            if _running:
                WinForms.MessageBox.Show("配置正在运行，请先停止后再修改", "提示")
                return
            missing = [lab for (k, lab, typ) in fields
                       if k in required and not str(ctrls[k].Text).strip()]
            if missing:
                WinForms.MessageBox.Show(
                    "以下必填项不能为空：%s" % "、".join(missing), "提示")
                return
            d = {}
            for (k, lab, typ) in fields:
                if typ == "int":
                    try:
                        d[k] = int(str(ctrls[k].Text).strip())
                    except ValueError:
                        WinForms.MessageBox.Show(
                            "%s 需要填写数字（当前：%s）" % (lab, ctrls[k].Text), "提示")
                        return
                else:
                    d[k] = ctrls[k].Text
            if d.get("endpoint_type") not in ENDPOINTS:
                WinForms.MessageBox.Show(
                    "接口类型只能是：%s" % " / ".join(ENDPOINTS.keys()), "提示")
                return
            if pid:
                d["id"] = pid
            try:
                _post("/__save", d)
                dlg.Close()
            except Exception as ex:
                report_error(ex, "保存失败")

        btnSave = _styled_button(dlg, 140, y + 8, "保存", primary=True, w=88, h=30)
        btnSave.Click += safe(save)
        if _running:
            btnSave.Enabled = False
            tip = WinForms.Label()
            tip.Text = "配置正在运行，请先停止后再修改"
            tip.Font = _sys_font(9)
            tip.ForeColor = MUTED
            tip.AutoSize = True
            tip.Location = Point(238, y + 16)
            dlg.Controls.Add(tip)
        btnCancel = _styled_button(dlg, 238, y + 8, "取消", w=88, h=30)
        btnCancel.Click += safe(lambda s, e: dlg.Close())
        dlg.ShowDialog(form)

    def open_settings():
        meta = LAST_STATE.get("settings_meta", {})
        fl = LAST_STATE.get("file_locations", [])
        dlg = WinForms.Form()
        dlg.Text = "设置"
        dlg.Size = Size(640, 520)
        dlg.BackColor = C("card")
        dlg.Font = _sys_font(9)          # 与主界面统一系统默认字体
        dlg.StartPosition = WinForms.FormStartPosition.CenterParent
        dlg.FormBorderStyle = WinForms.FormBorderStyle.FixedDialog
        dlg.MaximizeBox = False
        dlg.MinimizeBox = False
        tabs = WinForms.TabControl()
        tabs.Dock = WinForms.DockStyle.Fill
        tabs.Font = _sys_font(9)
        tabA = WinForms.TabPage(); tabA.Text = "外观"; tabA.BackColor = C("card")
        tabL = WinForms.TabPage(); tabL.Text = "保存位置"; tabL.BackColor = C("card")
        tabG = WinForms.TabPage(); tabG.Text = "常规"; tabG.BackColor = C("card")
        tabs.TabPages.Add(tabA)
        tabs.TabPages.Add(tabL)
        tabs.TabPages.Add(tabG)
        dlg.Controls.Add(tabs)
        # 标题条必须在 Fill 控件之后添加：Dock 逆序处理，先停靠 Top 再让 Fill 拿剩余，
        # 否则 TabControl 会先占满客户区、标签头被标题条盖住
        _dlg_header(dlg, "设置")
        ya = 16
        cur_settings = LAST_STATE.get("settings", {})
        for key, m in meta.items():
            if m.get("group") != "appearance":
                continue
            _styled_label(tabA, 16, ya, m.get("label", key), 110, 28)
            cur = cur_settings.get(key, m.get("default"))
            if m["type"] == "enum":
                _, c = _styled_input(tabA, 140, ya, 184, str(cur),
                                     readonly=True, menu_items=m.get("options", []))
            elif m["type"] == "int":
                _, c = _styled_input(tabA, 140, ya, 80, str(cur))
            else:
                _, c = _styled_input(tabA, 140, ya, 160, str(cur))
            c.Tag = m["type"]        # 供「应用」按钮判断是否需要转成整数

            def apply_setting(s, e, k=key, ctl=c):
                v = (int(str(ctl.Text).strip())
                     if getattr(ctl, "Tag", None) == "int" else ctl.Text)
                r = _post("/__setting_set", {"key": k, "value": v})
                if not r.get("ok"):
                    WinForms.MessageBox.Show("；".join(r.get("problems", [])) or "修改未生效", "提示")
                else:
                    refresh()

            b = _styled_button(tabA, 340, ya, "应用", w=76, h=28)
            b.Click += safe(apply_setting)
            ya += 34
        yl = 16
        for f in fl:
            _styled_label(tabL, 16, yl, f["file"], 190, 28)
            _, c = _styled_input(tabL, 214, yl, 230, f.get("path", ""))

            def apply_loc(s, e, k=f["key"], ctl=c):
                r = _post("/__setting_set", {"key": k, "value": ctl.Text})
                if not r.get("ok"):
                    WinForms.MessageBox.Show("；".join(r.get("problems", [])) or "修改未生效", "提示")
                else:
                    refresh()

            b = _styled_button(tabL, 452, yl, "应用", w=72, h=28)
            b.Click += safe(apply_loc)
            bb = _styled_button(tabL, 452, yl + 30, "浏览", w=72, h=28)

            def browse(s, e, k=f["key"], ctl=c, mode=f.get("mode")):
                if mode == "file":
                    d = WinForms.SaveFileDialog()
                    d.Filter = "JSON 文件 (*.json)|*.json"
                    d.FileName = f["file"]
                else:
                    d = WinForms.FolderBrowserDialog()
                if d.ShowDialog() == WinForms.DialogResult.OK:
                    p = d.FileName if mode == "file" else d.SelectedPath
                    ctl.Text = p
                    _post("/__setting_set", {"key": k, "value": p})
                    refresh()

            bb.Click += safe(browse)
            br = _styled_button(tabL, 532, yl + 30, "恢复默认", w=88, h=28)

            def reset_loc(s, e, k=f["key"]):
                _post("/__location_default", {"key": k})
                refresh()

            br.Click += safe(reset_loc)
            yl += 60
        # 常规：控制台端口（写入独立配置文件，重启程序后生效）
        _styled_label(tabG, 16, 20, "控制台端口", 110, 28)
        # 用 TextBox 而非 NumericUpDown：其 Minimum/Maximum/Value 为 System.Decimal，
        # pythonnet 无法把 Python int 隐式转换（会抛 'int' cannot be converted to Decimal）
        _, numPort = _styled_input(tabG, 140, 20, 120,
                                   str(LAST_STATE.get("console_port") or 8790))
        hintPort = WinForms.Label()
        hintPort.Text = ("当前生效：%s；修改后重启程序生效，端口被占用时自动顺延"
                         % LAST_STATE.get("console_port"))
        hintPort.AutoSize = True
        hintPort.Font = _sys_font(9)
        hintPort.Location = Point(140, 56)
        hintPort.ForeColor = MUTED
        tabG.Controls.Add(hintPort)
        bPort = _styled_button(tabG, 140, 88, "保存", primary=True, w=88, h=30)

        def apply_console_port(s, e):
            try:
                v = int(numPort.Text.strip())
                write_console_port(v)
                WinForms.MessageBox.Show(
                    "控制台端口已保存为 %d，重启程序后生效。" % v, "设置")
            except Exception as ex:
                WinForms.MessageBox.Show(str(ex), "保存失败")

        bPort.Click += safe(apply_console_port)
        dlg.ShowDialog(form)

    btnAdd.Click += safe(lambda s, e: open_profile_dialog(None))
    btnStartAll.Click += safe(lambda s, e: do_start([p["id"] for p in LAST_STATE.get("profiles", [])]))
    btnSettings.Click += safe(lambda s, e: open_settings())

    def on_closing(s, e):
        # 「退出程序」按钮已移除：关闭窗口(X) 即执行退出（确认 → 停止所有配置 → 退出）
        # 托盘右键菜单的「退出程序」仍保留，两条路径等价
        if TRAY_QUIT:
            return
        ans = WinForms.MessageBox.Show("确定退出程序？将停止所有运行中的配置。", "退出程序",
                                       WinForms.MessageBoxButtons.YesNo)
        if ans != WinForms.DialogResult.Yes:
            e.Cancel = True            # 取消则保持窗口打开
            return
        try:
            stop_all()
        except Exception as e:
            log("[ui] 退出前停止配置失败: %s" % e)
        e.Cancel = True
        os._exit(0)

    form.FormClosing += on_closing

    setup_tray(form)
    start_show_watcher(form)

    timer = WinForms.Timer()
    timer.Interval = 1500
    timer.Tick += lambda s, e: refresh()
    timer.Start()
    # 启动即按保存的外观设置套用主题（深色/主色/字号），与网页端同源
    apply_theme()
    refresh()
    WinForms.Application.Run(form)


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


# ---------------------------------------------------------------- 入口
# ---------------------------------------------------------------- 自动更新
UPDATE_DIRNAME = "更新"
UPDATE_HISTORY_DIRNAME = "更新历史"
PROGRAM_DIRNAME = "程序"
_AFTER_UPDATE = False          # 本次启动是否来自自动更新（由 cleanup_old_exe 置位）


def _ver_tuple(v):
    nums = re.findall(r"\d+", str(v))
    return tuple(int(x) for x in nums) if nums else (0,)


def _update_paths():
    """exe 在 程序/ 子目录时，更新包位于上一级 SenseNovaProxy/更新；
    同时兼容旧布局（exe 直接放在 SenseNovaProxy/ 根目录）。"""
    exe = os.path.abspath(sys.executable)
    prog = os.path.dirname(exe)
    base = (os.path.dirname(prog)
            if os.path.basename(prog) == PROGRAM_DIRNAME else prog)
    return (base,
            os.path.join(base, UPDATE_DIRNAME),
            os.path.join(base, UPDATE_HISTORY_DIRNAME))


def _update_log(msg):
    """更新记录写入 更新历史/update.log（重启后内存日志会丢失，必须落盘）"""
    try:
        _, _, hist = _update_paths()
        os.makedirs(hist, exist_ok=True)
        with open(os.path.join(hist, "update.log"), "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass
    log("[app] " + msg)


def cleanup_old_exe():
    """新进程启动后删除上一版重命名出来的 .old 文件。
    .old 存在即说明本次启动来自自动更新：先等旧进程彻底退出、PyInstaller
    临时目录释放，再继续初始化 .NET；否则 ClrLoader.dll 可能加载失败(0x7e)。"""
    global _AFTER_UPDATE
    try:
        old = os.path.abspath(sys.executable) + ".old"
        if os.path.isfile(old):
            _AFTER_UPDATE = True
            time.sleep(2)
            for _ in range(3):
                try:
                    os.remove(old)
                    break
                except Exception:
                    time.sleep(0.5)
    except Exception:
        pass


def check_and_apply_update():
    """启动时检查 更新/version.json；有更高版本则替换自身并自动重启。
    无需更新返回 False；更新成功时本进程被新进程取代并 os._exit(0)。"""
    import subprocess
    try:
        base, upd, hist = _update_paths()
        mf = os.path.join(upd, "version.json")
        if not os.path.isfile(mf):
            return False
        with open(mf, "r", encoding="utf-8") as f:
            meta = json.load(f)
        new_ver = str(meta.get("version", "")).strip()
        if not new_ver or _ver_tuple(new_ver) <= _ver_tuple(APP_VERSION):
            return False
        pkg = os.path.join(upd, str(meta.get("file", "SenseNovaProxy.exe")))
        if not os.path.isfile(pkg):
            _update_log("更新包缺失，跳过：%s" % pkg)
            return False
        # 完整性下限校验：必须是 PE 可执行文件且大小合理，避免坏包替换掉自身
        try:
            with open(pkg, "rb") as f:
                head = f.read(2)
            if head != b"MZ" or os.path.getsize(pkg) < 1024 * 1024:
                raise ValueError("非 PE 文件或过小")
        except Exception as e:
            _update_log("更新包无效，跳过：%s（%s）" % (pkg, e))
            return False

        cur = os.path.abspath(sys.executable)
        old = cur + ".old"
        if os.path.exists(old):
            try:
                os.remove(old)
            except Exception:
                pass
        # Windows 允许重命名正在运行的 exe，但不允许覆盖：先让出原路径
        os.rename(cur, old)
        try:
            shutil.copy2(pkg, cur)
        except Exception:
            os.rename(old, cur)          # 失败回滚，保证程序仍可启动
            raise

        # 归档更新包并移除清单，避免新进程重复安装
        try:
            os.makedirs(hist, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            shutil.copy2(pkg, os.path.join(hist, "%s_%s.exe" % (new_ver, stamp)))
            os.remove(pkg)
            os.remove(mf)
        except Exception as e:
            _update_log("更新包归档失败（不影响本次更新）：%s" % e)

        _update_log("已安装 %s → %s，自动重启" % (APP_VERSION, new_ver))
        # 自动更新走 sys.exit 而非 stop_all，需单独刷盘，避免丢更新日志
        try:
            flush_logs(force=True)
        except Exception:
            pass
        # PyInstaller onefile 用 _PYI_* / _MEIPASS* 环境变量把解压目录传给
        # 子进程。新 exe 若继承这些变量会误判自己已是「解压好的子进程」，
        # 跳过解压而直接退出 —— 这正是自动重启失败的根因。必须清空后再拉起。
        env = os.environ.copy()
        for key in list(env):
            if key.startswith("_PYI_") or key.startswith("_MEIPASS"):
                env.pop(key, None)
        subprocess.Popen([cur], cwd=os.path.dirname(cur), env=env)
        sys.exit(0)
    except Exception as e:
        _update_log("自动更新失败，继续使用 %s：%s" % (APP_VERSION, e))
        return False


def main():
    global CONSOLE_PORT, WINDOW
    # 构建期版本探针：必须早于 cleanup_old_exe / check_and_apply_update，
    # 否则校验动作本身会消费掉「更新/」里的包；也不启动控制台、界面或互斥锁。
    if "--version-out" in sys.argv:
        try:
            i = sys.argv.index("--version-out")
            with open(sys.argv[i + 1], "w", encoding="utf-8") as f:
                f.write(APP_VERSION)
        except Exception:
            pass
        os._exit(0)
    if "--selftest" in sys.argv:
        self_test()
        return
    if "--wintest" in sys.argv:
        win_test()
        return

    cleanup_old_exe()
    # 先恢复历史，再让后续「自动更新 / 设置 / 启动」日志追加其后；
    # 顺序不能反，否则自动更新里的强制刷盘会把历史覆盖掉。
    load_logs()
    start_log_persistence()           # 后台定时刷盘，日志写入仍只在内存
    check_and_apply_update()          # 有更新时本进程会退出并由新进程接管

    load_runtime_settings()
    load_store()
    try:
        console, CONSOLE_PORT = start_console(read_console_port(), 20)
    except Exception as e:
        try:
            with open(os.path.join(real_dir(), "startup_error.txt"), "w", encoding="utf-8") as f:
                f.write("控制台启动失败：%s\n" % e)
        except Exception:
            pass
        os._exit(2)

    log("[app] 管理控制台已就绪 http://127.0.0.1:%d/" % CONSOLE_PORT)
    threading.Thread(target=console.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    # 配置永不自动启动：忽略 auto_restore / running，必须由用户手动点「启动」
    SETTINGS["auto_restore"] = False
    log("[app] 共 %d 套配置；配置需手动启动（不自动恢复）" % len(PROFILES))

    if not ensure_single_instance():
        return
    try:
        run_native_ui_host()
    except SystemExit:
        raise
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        traceback.print_exc()
        try:
            with open(os.path.join(real_dir(), "native_error.txt"), "w", encoding="utf-8") as _f:
                _f.write(tb)
        except Exception:
            pass
        log("[app] 原生界面启动失败：%s" % e)
        try:
            stop_all()
        except Exception:
            pass
        os._exit(1)
    stop_all()
    os._exit(0)


if __name__ == "__main__":
    main()
