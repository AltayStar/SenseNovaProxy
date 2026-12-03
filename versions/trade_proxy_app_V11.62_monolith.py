#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Trade Proxy v10 —— 独立窗口的单文件 Windows 程序

依据 platform.sensenova.cn/docs 与已确认的 8 项结论：
  * 单套配置（无备用模型/Key/超时，无降级逻辑）
  * 覆盖三类端点：/v1/chat/completions、/v1/images/generations、/v1/images/edits
  * 上游地址是完整端点 URL；Model ID 按接口给候选
  * 连接性测试：手动单次、真实计费请求、按文档响应结构判定、失败仅通用提示
  * 外观组（名称 / 图标样式 / 主题 / 主色 / 字号）每项可单独修改；
    缺失或非法时明确提示并回退，不影响启动
  * API Key 以 Windows DPAPI（当前用户）加密落盘，历史明文透明升级；
    界面不再回显明文，编辑时留空即沿用已保存的密钥
  * 本地限流按配置可调（rate_capacity / rate_window），旧配置自动补默认值
  * 配置位置由程序自动管理：settings.json 固定在数据目录（双目录发现，
    优先沿用已有配置），profiles 跟随；启动时迁移并清理旧版位置索引与同步副本

运行：
    SenseNovaProxy.exe              打开独立程序窗口
    SenseNovaProxy.exe --selftest   无界面自检（用本地 mock 上游，不真实计费）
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
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ui_theme  # 网页 CSS 与 WinForms GDI 共用的设计令牌（唯一配色来源）

# ---------------------------------------------------------------- 密钥加密（DPAPI）
# 落盘策略：profiles.json 里的 api_key 一律存成 "enc:v1:<base64>"，由 Windows
# DPAPI（CryptProtectData，范围=当前用户）加密。三条硬约束：
#   1) 内存里始终是明文，转发/测试请求不需要任何解密分支；
#   2) 历史明文透明兼容，首次启动回写即自动升级成密文，用户无感；
#   3) 解不开（换电脑/换用户账户）时读成空值但**保留原密文**，提示重填而不是静默丢数据。
KEY_ENC_PREFIX = "enc:v1:"
_DPAPI_ENTROPY = b"TradeProxy.profiles.v1"
_DPAPI_CACHE = {}


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi_call(protect, data):
    """调 CryptProtectData / CryptUnprotectData，失败返回 None（绝不抛异常）。"""
    if os.name != "nt":
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        src, _keep_src = _blob(data)
        ent, _keep_ent = _blob(_DPAPI_ENTROPY)
        out = _DATA_BLOB()
        desc = ctypes.c_wchar_p()
        flags = 0x1                      # CRYPTPROTECT_UI_FORBIDDEN：无界面，不弹窗
        if protect:
            ok = crypt32.CryptProtectData(
                ctypes.byref(src), ctypes.c_wchar_p("TradeProxy api_key"),
                ctypes.byref(ent), None, None, flags, ctypes.byref(out))
        else:
            ok = crypt32.CryptUnprotectData(
                ctypes.byref(src), ctypes.byref(desc),
                ctypes.byref(ent), None, None, flags, ctypes.byref(out))
        if not ok:
            return None
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            try:
                kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))
            except Exception:
                pass
    except Exception:
        return None


def dpapi_available():
    if "ok" not in _DPAPI_CACHE:
        _DPAPI_CACHE["ok"] = _dpapi_call(True, b"probe") is not None
    return _DPAPI_CACHE["ok"]


def protect_secret(plain):
    """明文 → 落盘值。DPAPI 不可用时退回明文，保证程序在任何环境都能用。"""
    plain = str(plain or "")
    if not plain or plain.startswith(KEY_ENC_PREFIX):
        return plain
    if not dpapi_available():
        return plain
    raw = _dpapi_call(True, plain.encode("utf-8"))
    if raw is None:
        return plain
    return KEY_ENC_PREFIX + base64.b64encode(raw).decode("ascii")


def unprotect_secret(stored):
    """落盘值 → (明文, 状态)。状态："" 正常 / "plain" 历史明文 / "bad" 解不开。"""
    s = str(stored or "")
    if not s.startswith(KEY_ENC_PREFIX):
        return s, ("plain" if s else "")
    try:
        raw = _dpapi_call(False, base64.b64decode(s[len(KEY_ENC_PREFIX):]))
    except Exception:
        raw = None
    if raw is None:
        return "", "bad"
    try:
        return raw.decode("utf-8"), ""
    except Exception:
        return "", "bad"


def mask_secret(plain):
    """界面展示用掩码，永不回传明文。"""
    s = str(plain or "")
    if not s:
        return ""
    return ("****" + s[-4:]) if len(s) > 8 else "****"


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
    # 本地限流（每套配置独立可调）；历史配置缺这两个字段时按此默认值补齐
    "rate_capacity": 12,    # 一个滑动窗口内最多转发到上游的请求数
    "rate_window": 60,      # 滑动窗口时长（秒）
}
INT_FIELDS = ("port", "timeout", "retry_timeout", "rate_capacity", "rate_window")
FIELD_LABELS = {"name": "配置名称", "upstream": "上游地址",
                "model": "模型", "api_key": "API Key"}
LEGACY_FIELDS = ("primary_model", "fallback_model", "primary_key", "fallback_key",
                 "primary_timeout", "fallback_timeout")

APP_DEFAULTS = {
    "app_name": "Trade Proxy",
    "icon_style": "default",
    "theme": "light",
    "accent_color": "#5B6FED",
    "font_scale": 100,
}
APPEARANCE_KEYS = ("app_name", "icon_style", "theme", "accent_color", "font_scale")
LOCATION_CHOICES = ("auto", "exe_dir", "appdata")
ANCHOR_NAME = "TradeProxy.locations.json"
SETTINGS_NAME = "settings.json"
# V11.56 起不再生成/读取同步副本；此常量仅用于启动时一次性迁移与清理旧文件
MAIN_SETTINGS_NAME = "SenseNovaProxy.settings.json"
PROFILES_NAME = "SenseNovaProxy.profiles.json"
# V11.57 起：settings.json 固定在 settings_root()，不再是配置项；
# 位置索引 ANCHOR_NAME 一并退役，旧索引的手动覆盖迁移进 settings.json 的 profiles_location。
# profiles_location 保留为「内部数据字段」（不在 APP_DEFAULTS / settings_meta 中），
# 仅用于兼容历史上手动指定过 profiles 位置的部署，UI 上不再有 0 个可配置位置。
LOCATION_KEYS = ("profiles_location",)
PRESET_LOCATION_DEFAULTS = {k: "auto" for k in LOCATION_KEYS}
# 版本号：每次改动 +0.1（v10 起），显示仅取此常量
APP_VERSION = "V11.62"
LOCATION_FILENAMES = {
    "profiles_location": PROFILES_NAME,
}
SETTING_LABELS = {
    "app_name": "软件名称", "icon_style": "图标样式", "theme": "主题",
    "accent_color": "主色", "font_scale": "字号(%)",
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


def settings_root():
    """settings.json 的固定根目录：双目录发现，优先沿用已有配置。

    程序目录与 APPDATA 中已存在 settings.json 且可写者优先；都没有时
    回退 data_root() 的可写规则。这样程序目录从可写变为只读（或反之）时，
    已有外观设置与 profiles 位置不会丢。
    """
    if HOME_OVERRIDE:
        return HOME_OVERRIDE
    for d in (exe_dir(), appdata_dir()):
        try:
            if os.path.isfile(os.path.join(d, SETTINGS_NAME)) and _writable(d):
                return d
        except Exception:
            pass
    return data_root()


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
    base = settings_root()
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
    """固定位置：settings.json 与位置信息合并为唯一事实来源，不再可配置。"""
    return os.path.join(settings_root(), SETTINGS_NAME)


def legacy_main_settings_path():
    """旧版同步副本；仅用于一次性迁移与清理。"""
    return os.path.join(settings_root(), MAIN_SETTINGS_NAME)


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
    return meta


def validate_setting(key, value):
    if key not in APP_DEFAULTS:
        return None, "未知设置项"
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


def write_settings():
    """把当前 APP 写入唯一事实来源 settings.json（固定位置）。"""
    try:
        _write_json(settings_json_path(), dict(APP))
        return True
    except Exception as e:
        log("[设置] %s 写入失败：%s" % (SETTINGS_NAME, e))
        return False


def legacy_index_paths():
    """旧版位置索引可能落在程序目录或 APPDATA，两个都要查（双目录发现）。"""
    if HOME_OVERRIDE:
        return [os.path.join(HOME_OVERRIDE, ANCHOR_NAME)]
    seen, out = set(), []
    for d in (exe_dir(), appdata_dir(), data_root(), settings_root()):
        p = os.path.join(d, ANCHOR_NAME)
        key = os.path.normcase(os.path.abspath(p))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def migrate_legacy_index(data):
    """旧版位置索引退役：把手动覆盖与旧位置里的外观设置迁进 settings.json，再删索引。"""
    for p in legacy_index_paths():
        if not os.path.isfile(p):
            continue
        obj = _read_json(p)
        if isinstance(obj, dict):
            raw_ov = obj.get("overrides") if isinstance(obj.get("overrides"), dict) else {}
            raw_def = obj.get("defaults") if isinstance(obj.get("defaults"), dict) else {}
            if "defaults" not in obj and "overrides" not in obj:
                raw_ov = dict(obj)
            # profiles 的手动位置 → settings.json 内部字段
            for k in LOCATION_KEYS:
                v = normalize_location(raw_ov.get(k)) or normalize_location(raw_def.get(k))
                if v and v != "auto" and (not data.get(k) or data.get(k) == "auto"):
                    data[k] = v
                    log("[位置] 已从旧位置索引迁移 %s = %s" % (k, v))
            # 旧版曾把 settings.json 指到别处 → 把那份外观设置取回来，避免丢配置
            sv = normalize_location(raw_ov.get("settings_location")) or normalize_location(raw_def.get("settings_location"))
            if sv and sv != "auto":
                old = _read_json(sv if sv.lower().endswith(".json") else os.path.join(sv, SETTINGS_NAME))
                if isinstance(old, dict):
                    for k in APPEARANCE_KEYS:
                        if k not in data and k in old:
                            data[k] = old[k]
                    log("[设置] 已从旧保存位置迁移外观设置：%s" % sv)
        try:
            os.remove(p)
            log("[设置] 已清理旧位置索引 %s（位置信息现由 %s 保存）" % (ANCHOR_NAME, SETTINGS_NAME))
        except Exception as e:
            log("[设置] 旧索引清理失败（不影响运行）：%s" % e)
    return data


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
    """settings.json 是唯一事实来源：读外观 + 内部 profiles 位置，迁移旧索引后写回。"""
    global APP, DEFAULTS_MAP, OVERRIDES
    data = _read_json(settings_json_path())
    if data is None:
        legacy = _read_json(legacy_main_settings_path())
        if isinstance(legacy, dict):
            data = legacy
            log("[设置] 主文件缺失，已从旧版同步副本 %s 迁移外观设置" % MAIN_SETTINGS_NAME)
        else:
            log("[设置] %s 缺失或无法读取，已使用默认外观设置" % SETTINGS_NAME)
            data = {}
    if not isinstance(data, dict):
        data = {}
    data = dict(data)
    data = migrate_legacy_index(data)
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
    # profiles_location 是内部数据字段（不在 APP_DEFAULTS / settings_meta），
    # 仅用于兼容历史上手动指定过 profiles 位置的部署。
    for k in LOCATION_KEYS:
        v = normalize_location(data.get(k))
        OVERRIDES[k] = v if v and v != "auto" else None
    DEFAULTS_MAP = dict(PRESET_LOCATION_DEFAULTS)
    apply_location_state()
    for k in LOCATION_KEYS:
        result[k] = LOCATIONS[k]
    APP = result
    write_settings()
    _cleanup_legacy_copy()
    return APP


def _cleanup_legacy_copy():
    """旧版同步副本已无读取方：迁移完成后清理遗留文件，失败只记日志不影响运行。"""
    p = legacy_main_settings_path()
    if not os.path.isfile(p):
        return
    try:
        os.remove(p)
        log("[设置] 已清理旧版同步副本 %s（外观设置现仅由主文件保存）" % MAIN_SETTINGS_NAME)
    except Exception as e:
        log("[设置] 旧版副本清理失败（不影响运行）：%s" % e)


def _sync_setting_files():
    write_settings()


def update_setting(key, value):
    """只改一项外观设置；保存位置已内化，不再是可配置项。"""
    global APP, WINDOW
    if key not in APP_DEFAULTS:
        return {"ok": False, "problems": ["未知设置项：%s" % key]}
    v, err = validate_setting(key, value)
    if err:
        return {"ok": False, "problems": ["%s：%s" % (key, err)]}
    APP = dict(APP)
    APP[key] = v
    _sync_setting_files()
    if key == "app_name":
        try:
            if WINDOW is not None:
                WINDOW.set_title(v)
        except Exception:
            log("[设置] 窗口标题将在重启后更新")
    return {"ok": True, "problems": [], "key": key, "value": v}


def clear_location_override(key):
    """保留内部接口兼容：位置已固定，返回明确拒绝。"""
    return {"ok": False, "problems": ["保存位置已由程序自动管理，无需手动恢复默认：%s" % key]}


def update_runtime_settings(raw, reset=False):
    global APP
    if reset:
        return reset_settings()
    if not isinstance(raw, dict):
        raw = {}
    values = raw.get("values") if isinstance(raw.get("values"), dict) else raw
    snapshot = dict(APP)
    problems = []
    for k, v in values.items():
        if k not in APP_DEFAULTS:
            continue
        res = update_setting(k, v)
        if not res["ok"]:
            problems.extend(res["problems"])
    if problems:
        APP = snapshot
        _sync_setting_files()
        return {"ok": False, "problems": problems}
    return {"ok": True, "problems": []}


def reset_settings():
    """恢复外观默认值；内部 profiles 位置沿用不动，避免丢用户数据。"""
    global APP, WINDOW
    loc = {k: APP.get(k, "auto") for k in LOCATION_KEYS}
    APP = dict(APP_DEFAULTS)
    APP.update(loc)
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
    # 密钥落盘是密文（enc:v1:…）；历史明文在此透明兼容，回写时自动升级为密文。
    # 解不开（换电脑 / 换用户账户）就读成空值，但把原密文留在内存里避免下一次回写清空它。
    stored = p.get("api_key")
    plain, key_state = unprotect_secret(stored)
    if key_state == "bad":
        p["_key_enc"] = stored
        p["_key_bad"] = True
        log("[app] 配置「%s」的 API Key 无法解密（可能来自其他电脑或用户账户），请重新填写"
            % p.get("name", ""))
    p["api_key"] = plain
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


def disk_profiles():
    """落盘副本：密钥加密、内部下划线字段一律不落盘。内存里的 PROFILES 不受影响。"""
    out = []
    for p in PROFILES:
        q = {k: v for k, v in p.items() if not k.startswith("_")}
        plain = p.get("api_key") or ""
        if plain:
            q["api_key"] = protect_secret(plain)
        elif p.get("_key_bad") and p.get("_key_enc"):
            q["api_key"] = p["_key_enc"]      # 解不开的原密文原样保留，不清空用户数据
        else:
            q["api_key"] = ""
        out.append(q)
    return out


def save_store():
    data = {
        "profiles": disk_profiles(),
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
            # 明文密钥永不下发到界面：编辑时留空 = 沿用已保存的密钥
            q = {k: v for k, v in p.items() if not k.startswith("_")}
            plain = q.get("api_key") or ""
            q["api_key"] = ""
            q["has_key"] = bool(plain)
            q["key_hint"] = mask_secret(plain)
            q["key_state"] = "bad" if p.get("_key_bad") else "ok"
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
            "settings_root": settings_root(),
            "profiles_path": profiles_path(), "locations": dict(RESOLVED_DIRS),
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

    # ---- 本地限流保护（每个配置实例独立，参数来自配置本身）----
    # 滑动窗口节流：窗口内超过上限就本地排队等待，避免请求风暴打满上游 RPM。
    # 收到上游 429 后由 do_POST 按「配置 timeout」进入超时重试，不再直接返回错误。
    # 上限/窗口由 rate_capacity / rate_window 决定；缺字段的旧配置回落默认值。
    try:
        RATE_CAPACITY = int(profile.get("rate_capacity")
                            or DEFAULTS["rate_capacity"])
    except Exception:
        RATE_CAPACITY = int(DEFAULTS["rate_capacity"])
    try:
        RATE_WINDOW = float(profile.get("rate_window")
                            or DEFAULTS["rate_window"])
    except Exception:
        RATE_WINDOW = float(DEFAULTS["rate_window"])
    if RATE_CAPACITY < 1:
        RATE_CAPACITY = 1
    if RATE_WINDOW < 1:
        RATE_WINDOW = 1.0
    log("本地限流：%d 次 / %g 秒" % (RATE_CAPACITY, RATE_WINDOW),
        profile=profile["name"])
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
            try:
                v = int(v)
            except Exception:
                raise ValueError("%s 必须是整数" % FIELD_LABELS.get(k, k))
            if k == "port" and not (0 < v < 65536):
                raise ValueError("端口必须在 1-65535")
            if k == "timeout" and v <= 0:
                raise ValueError("超时必须为正整数")
            if k == "retry_timeout" and v <= 0:
                raise ValueError("重试预算必须为正整数")
            if k == "rate_capacity" and not (1 <= v <= 10000):
                raise ValueError("限流窗口上限必须在 1-10000 之间")
            if k == "rate_window" and not (1 <= v <= 3600):
                raise ValueError("限流窗口时长必须在 1-3600 秒之间")
        else:
            v = str(v).strip()
            if k in ("name", "upstream", "model", "api_key") and not v:
                raise ValueError("%s 不能为空" % FIELD_LABELS.get(k, k))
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
        data = dict(data)
        pid = str(data.get("id") or "").strip()
        if pid and pid in INSTANCES:
            raise ValueError("配置正在运行，请先停止后再修改")
        # 编辑时密钥留空 = 沿用已保存的那把（界面不再回显明文，避免整份密钥落到浏览器）
        if pid and not str(data.get("api_key") or "").strip():
            old = find_profile(pid)
            if old:
                data["api_key"] = old.get("api_key") or ""
            if not str(data.get("api_key") or "").strip():
                raise ValueError("已保存的 API Key 无法解密，请重新填写")
        clean = normalize(data)
        p = find_profile(pid) if pid else None
        if p is None:
            p = new_profile()
            p.update(clean)
            PROFILES.append(p)
            log("[app] 已添加配置「%s」（%s，端口 %d，限流 %d 次/%d 秒）" %
                (p["name"], ENDPOINTS[p["endpoint_type"]]["path"], int(p["port"]),
                 int(p["rate_capacity"]), int(p["rate_window"])))
        else:
            old_port = int(p["port"])
            p.pop("_key_enc", None)
            p.pop("_key_bad", None)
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
/* 自绘下拉的深色态：浮层与按钮跟随卡片色，不能沿用浅色白底 */
body.dark .csel-btn{background:#1d2434;color:var(--txt)}
body.dark .csel-btn[aria-expanded="true"]{background:#232b3d;box-shadow:0 0 0 3px rgba(91,111,237,.26)}
body.dark .csel-pop{background:var(--card);border-color:#3a4663;box-shadow:0 14px 36px rgba(0,0,0,.45)}
body.dark .csel-opt{color:var(--txt)}
body.dark .csel-opt:hover,body.dark .csel-opt[aria-selected="true"]{background:var(--brand-soft);color:var(--brand-ink)}
body.dark .stat{background:var(--brand-soft);color:var(--brand-ink)}
/* 端口胶囊不再做深浅色差异化：与模型/接口胶囊共用 .pill 品牌色，
   避免浅色主题下出现灰底灰字、与其它胶囊视觉割裂。 */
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
.tabs{display:flex;gap:6px;border-bottom:1px solid var(--line);margin-bottom:14px;flex:0 0 auto}
.tabs button{border:0;border-bottom:2px solid transparent;border-radius:0;background:none;color:var(--muted);padding:8px 14px}
.tabs button.active{color:var(--brand);border-bottom-color:var(--brand)}
.tabpane{flex:1 1 auto;min-height:0;overflow-y:auto}
.tabpane.hidden{display:none}
.logcard{margin-top:0;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;display:flex;flex-direction:column;min-height:0;flex:1 1 auto}
.logcard h2{font-size:14px;margin:0 0 12px;display:flex;align-items:center;gap:10px;flex:0 0 auto}
.logcard .logbar{flex:0 0 auto}
pre{margin:0;flex:1 1 auto;min-height:120px;overflow-y:auto;overflow-x:hidden;background:var(--log-bg);border:1px solid var(--line);border-radius:10px;padding:12px 14px;font-family:inherit;font-size:.86rem;line-height:1.7;color:var(--txt);white-space:pre;word-break:normal}
.foot{color:var(--muted);font-size:11px;margin-top:14px;text-align:center;line-height:1.9;flex:0 0 auto}
.foot .disclaimer{display:inline-block;max-width:760px;opacity:.85}
.modal{position:fixed;inset:0;background:rgba(28,34,54,.38);display:flex;align-items:center;justify-content:center;padding:20px;z-index:9}
.modal.hidden{display:none}
/* 固定尺寸：切换 外观/常规 时对话框不再被内容撑大，超出由 pane 内部滚动 */
.box{background:#fff;border-radius:16px;padding:24px;width:min(760px,100%);height:min(660px,88vh);display:flex;flex-direction:column;overflow:hidden;box-shadow:0 18px 50px rgba(20,30,70,.22)}
.box h2{margin:0 0 16px;font-size:17px;flex:0 0 auto}
/* form 是 overflow:auto 的可滚动容器，Chromium 会把它当作可聚焦区域并绘制
   focus ring（2px 近黑，非 CSS 定义、computed 读不到）。这里显式关闭。 */
.box form{flex:1 1 auto;min-height:0;overflow-y:auto;outline:none}
.box>.hint{flex:0 0 auto}
.box h3{margin:18px 0 10px;font-size:13px;color:#4453b8;border-top:1px solid var(--line);padding-top:14px}
.box .row{display:flex;align-items:center;gap:10px;margin-bottom:9px}
.box label{width:150px;flex:none;text-align:right;font-size:12px;color:#586079}
.box button.apply{padding:3px 8px;font-size:11px;flex:none}
.box input,.box select{flex:1;min-width:0;padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-family:inherit;font-size:12px;background:#fcfdff}
.box input:focus,.box select:focus{outline:none;border-color:var(--brand);background:#fff}
/* ---------------------------------------------------------------- 自绘下拉
   原生 <select> 的弹出列表由浏览器/系统绘制：灰白底、系统灰高亮条、黑三角箭头，
   CSS 改不动（option:hover 的高亮由 UA 绘制）。故保留原生 select 作唯一数据载体
   （value/name/form/change 语义全不变），视觉层另画按钮 + 浮层，完全走设计令牌。 */
.csel{position:relative;flex:1;min-width:0}
/* 原生 select 退居为不可见的无障碍节点：仍可被 .value / form.elements / change 使用 */
.csel-native{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none;clip-path:inset(50%)}
.csel-btn{width:100%;display:flex;align-items:center;gap:8px;padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-family:inherit;font-size:12px;color:var(--txt);background:#fcfdff;text-align:left;cursor:pointer;transition:border-color .15s,box-shadow .15s}
.csel-btn:hover{border-color:var(--brand)}
.csel-btn[aria-expanded="true"]{border-color:var(--brand);background:#fff;box-shadow:0 0 0 3px rgba(91,111,237,.14)}
.csel-val{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.csel-arrow{flex:none;width:13px;height:13px;color:var(--muted);transition:transform .16s}
.csel-btn[aria-expanded="true"] .csel-arrow{transform:rotate(180deg);color:var(--brand)}
/* 浮层用 fixed 定位，避免被 .box 的 overflow:hidden 裁切；随包裹节点一起销毁 */
.csel-pop{position:fixed;z-index:80;background:#fff;border:1px solid var(--line);border-radius:11px;box-shadow:0 14px 36px rgba(24,32,68,.18);padding:5px;max-height:248px;overflow-y:auto}
.csel-opt{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:7px 10px;border-radius:7px;font-size:12px;color:var(--txt);cursor:pointer;white-space:nowrap}
.csel-opt:hover{background:var(--brand-soft);color:var(--brand-ink)}
.csel-opt[aria-selected="true"]{background:var(--brand-soft);color:var(--brand-ink);font-weight:600}
.csel-opt[aria-selected="true"]::after{content:"";flex:none;width:11px;height:6px;margin-bottom:3px;border-left:2px solid var(--brand);border-bottom:2px solid var(--brand);transform:rotate(-45deg)}
.box .btns{display:flex;justify-content:flex-end;gap:8px;margin-top:18px;flex:0 0 auto}
.box .def{flex:none;width:96px;font-family:inherit;font-size:11px;color:#9aa1b3;word-break:break-all}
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
    <div class="row"><label>API Key</label><input name="api_key" type="password" autocomplete="off" placeholder="留空则沿用已保存的密钥"></div>
    <div class="hint" id="keyHint" style="display:none"></div>
    <div class="row"><label>超时(秒)</label><input name="timeout" type="number" value="30"></div>
    <div class="row"><label>重试预算(秒)</label><input name="retry_timeout" type="number" value="30"></div>
    <h3>本地限流（按配置生效，保护上游配额）</h3>
    <div class="row"><label>窗口上限(次)</label><input name="rate_capacity" type="number" min="1" max="10000" value="12"></div>
    <div class="row"><label>窗口时长(秒)</label><input name="rate_window" type="number" min="1" max="3600" value="60"></div>
    <div class="hint">窗口内超出上限的请求会在本地排队等待（最长等一个窗口），不会直接报错；上游返回 429 时再按「重试预算」继续重试。</div>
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
    <button type="button" data-tab="tabG">常规</button>
  </div>
  <div class="tabpane" id="tabA"><div id="appearanceFields"></div></div>
  <div class="tabpane hidden" id="tabG">
    <div class="row"><label>控制台端口</label><input id="consolePort" type="number" min="1024" max="65535" value="8790">
      <button type="button" class="apply" id="consolePortSave">保存</button></div>
    <div class="hint" id="consolePortHint">修改后重启程序生效，端口被占用时自动顺延。</div>
    <div class="hint">API Key 以 Windows DPAPI 加密保存在本机 profiles.json（范围：当前用户）。加密文件复制到其他电脑或其他用户账户后需重新填写。</div>
  </div>
  <div class="btns"><button type="button" id="settingsClose">关闭</button></div>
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
  var src=p||{name:'新中转',port:d.default_port||8787,endpoint_type:d.default_endpoint_type||'chat',upstream:'',model:'',api_key:'',timeout:d.default_timeout||30,retry_timeout:30,rate_capacity:12,rate_window:60,test_prompt:d.default_test_prompt||'你好',test_image_url:'',test_options:'{}'};
  for(var k in src){if(f.elements[k]&&k!=='endpoint_type')f.elements[k].value=src[k];}
  // 明文密钥不下发到界面：编辑态一律留空，靠 placeholder 告知"已保存 / 需重填"
  var ak=f.elements['api_key'],kh=document.getElementById('keyHint');
  ak.value='';
  if(p&&p.has_key){ak.placeholder='已保存 '+p.key_hint+'，留空则不修改';kh.style.display='none';}
  else if(p&&p.key_state==='bad'){ak.placeholder='原密钥无法解密，请重新填写';kh.textContent='该密钥来自其他电脑或用户账户，已无法解密，请重新填写。';kh.style.display='';}
  else{ak.placeholder=p?'留空则不修改':'粘贴你的 API Key';kh.style.display='none';}
  f.elements['endpoint_type'].value=src.endpoint_type||'chat';
  if(!p){syncEp();}else{document.getElementById('modellist').innerHTML=((EP[src.endpoint_type]||{}).models||[]).map(function(m){return '<option value="'+esc(m)+'">';}).join('');}
  // 程序性给原生 select 赋值不会触发 change，自绘按钮文字必须手动同步
  enhanceSelects(document.getElementById('form'));
  cselSync(document.getElementById('eptype'));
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
// 枚举值只改显示文字；option 的 value 仍是后端英文 key，落盘契约不变
var OPT_LABEL={
  icon_style:{default:'标准',minimal:'简约',mono:'单色'},
  theme:{light:'浅色',dark:'深色',system:'跟随系统'}
};
function optLabel(k,o){return (OPT_LABEL[k]&&OPT_LABEL[k][o])||o;}
// ---------------------------------------------------------------- 自绘下拉
// 原生 <select> 的弹出层是浏览器绘制，无法使用设计令牌（灰白底、系统灰高亮、黑三角）。
// 这里做「包装式自绘」：原生 select 保留在 DOM 内作为唯一数据载体，
// value / form.elements / change 事件 / 表单提交语义全部不变，仅视觉由 .csel 承担。
var CSEL_CHEVRON='<svg class="csel-arrow" viewBox="0 0 16 16" fill="none" aria-hidden="true">'+
  '<path d="M4 6.5L8 10.5L12 6.5" stroke="currentColor" stroke-width="1.6" '+
  'stroke-linecap="round" stroke-linejoin="round"/></svg>';
function cselSync(sel){
  var wrap=sel.parentNode,btn=wrap&&wrap.querySelector('.csel-btn');
  if(!btn)return;
  var o=sel.options[sel.selectedIndex];
  btn.querySelector('.csel-val').textContent=o?o.textContent:'';
  var pop=wrap.querySelector('.csel-pop');
  if(pop)Array.prototype.forEach.call(pop.children,function(c){
    c.setAttribute('aria-selected',(+c.dataset.i===sel.selectedIndex)?'true':'false');
  });
}
function closeAllCsel(){
  document.querySelectorAll('.csel-pop').forEach(function(p){p.classList.add('hidden');});
  document.querySelectorAll('.csel-btn[aria-expanded="true"]').forEach(function(b){
    b.setAttribute('aria-expanded','false');
  });
}
function cselClose(sel){
  var wrap=sel.parentNode;
  if(!wrap)return;
  var pop=wrap.querySelector('.csel-pop'),btn=wrap.querySelector('.csel-btn');
  if(pop)pop.classList.add('hidden');
  if(btn)btn.setAttribute('aria-expanded','false');
}
function cselToggle(sel){
  var wrap=sel.parentNode,pop=wrap.querySelector('.csel-pop'),btn=wrap.querySelector('.csel-btn');
  if(!pop.classList.contains('hidden')){cselClose(sel);return;}
  closeAllCsel();
  // fixed 定位：浮层贴着按钮下沿，宽度与按钮对齐，避免被 .box 的 overflow 裁切
  var r=btn.getBoundingClientRect();
  pop.style.left=Math.round(r.left)+'px';
  pop.style.top=Math.round(r.bottom+4)+'px';
  pop.style.width=Math.round(r.width)+'px';
  pop.classList.remove('hidden');
  btn.setAttribute('aria-expanded','true');
}
function enhanceSelect(sel){
  if(!sel||sel.dataset.csel)return;
  sel.dataset.csel='1';
  sel.classList.add('csel-native');
  var wrap=document.createElement('div');wrap.className='csel';
  var btn=document.createElement('button');
  btn.type='button';btn.className='csel-btn';
  btn.setAttribute('aria-haspopup','listbox');btn.setAttribute('aria-expanded','false');
  btn.innerHTML='<span class="csel-val"></span>'+CSEL_CHEVRON;
  var pop=document.createElement('div');
  pop.className='csel-pop hidden';pop.setAttribute('role','listbox');
  pop.innerHTML=Array.prototype.map.call(sel.options,function(o,i){
    return '<div class="csel-opt" role="option" data-i="'+i+'">'+esc(o.textContent)+'</div>';
  }).join('');
  wrap.appendChild(btn);wrap.appendChild(pop);
  sel.parentNode.insertBefore(wrap,sel);
  wrap.appendChild(sel);  // 原生节点移入包裹层，仍可被 form.elements / querySelector 取到
  cselSync(sel);
  btn.addEventListener('click',function(e){e.stopPropagation();cselToggle(sel);});
  pop.addEventListener('click',function(e){
    var o=e.target.closest('.csel-opt');
    if(!o)return;
    e.stopPropagation();
    var i=+o.dataset.i;
    if(sel.selectedIndex!==i){
      sel.selectedIndex=i;
      // 派发原生 change，保持既有监听（如接口类型联动 syncEp）无需改动
      sel.dispatchEvent(new Event('change',{bubbles:true}));
    }
    cselSync(sel);cselClose(sel);
  });
}
function enhanceSelects(root){
  (root||document).querySelectorAll('select:not([data-csel])').forEach(enhanceSelect);
}
document.addEventListener('click',closeAllCsel);
document.addEventListener('keydown',function(e){if(e.key==='Escape')closeAllCsel();});
window.addEventListener('resize',closeAllCsel);
// 页面或面板滚动会让 fixed 浮层错位，滚动即关闭；浮层自身滚动除外
document.addEventListener('scroll',function(e){
  if(e.target&&e.target.classList&&e.target.classList.contains('csel-pop'))return;
  closeAllCsel();
},true);
function settingRow(k,m,cur){
  var v=cur[k],inp;
  if(m.type==='enum')inp='<select data-k="'+k+'">'+m.options.map(function(o){return '<option value="'+esc(o)+'" '+(o===v?'selected':'')+'>'+esc(optLabel(k,o))+'</option>';}).join('')+'</select>';
  else if(m.type==='color')inp='<input data-k="'+k+'" type="color" value="'+esc(v)+'">';
  else if(m.type==='int')inp='<input data-k="'+k+'" type="number" min="'+m.min+'" max="'+m.max+'" value="'+esc(v)+'">';
  else inp='<input data-k="'+k+'" value="'+esc(v)+'">';
  return '<div class="row"><label title="'+esc(m.label||k)+'">'+esc(m.label||k)+'</label>'+inp+
    '<button type="button" class="apply" data-key="'+k+'">应用</button><span class="def">默认 '+esc(optLabel(k,m.default))+'</span></div>';
}
// 保存位置已内化到程序：settings.json 固定、profiles 跟随，不再提供可配置项
function openSettings(){
  var s=lastState,meta=s.settings_meta||{},cur=s.settings||{},a=[];
  Object.keys(meta).forEach(function(k){a.push(settingRow(k,meta[k],cur));});
  document.getElementById('appearanceFields').innerHTML=a.join('');
  // innerHTML 重建会丢掉上一轮的包裹层，必须重新增强，否则下拉退回原生样式
  enhanceSelects(document.getElementById('appearanceFields'));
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
    var val=input.value;
    var r=await api('/__setting_set',{key:k,value:val});
    await note(r.ok?('已单独更新 '+k+' = '+val):'设置修改被拒绝：'+((r.problems||[]).join('；')||'未知原因'));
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
// 首屏增强静态表单里的下拉（编辑弹窗的接口类型）；设置弹窗内的枚举在 openSettings 时增强
enhanceSelects();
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
                log("[设置] 已恢复全部默认外观设置")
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

        # ---- 密钥加密：落盘必须是密文；内存/转发仍是明文；界面永不回显明文 ----
        with open(store_path(), "r", encoding="utf-8") as f:
            disk_raw = f.read()
        try:
            disk_obj = json.loads(disk_raw)
        except Exception:
            disk_obj = {}
        legacy_disk = next((x for x in (disk_obj.get("profiles") or [])
                            if x.get("id") == "legacy"), {})
        r["key_encrypted_on_disk"] = (
            KEY_ENC_PREFIX in disk_raw and
            str(legacy_disk.get("api_key", "")).startswith(KEY_ENC_PREFIX))
        r["key_plain_not_on_disk"] = "sk-old" not in disk_raw
        _, st_key = j(base + "/__state")
        r["key_not_in_state"] = "sk-old" not in json.dumps(st_key, ensure_ascii=False)
        r["key_masked_in_state"] = all(
            q.get("api_key") == "" and q.get("has_key") is True and
            str(q.get("key_hint", "")).startswith("****")
            for q in (st_key.get("profiles") or []))
        # 异地/换用户账户的密文解不开：读成空值，但原密文必须保留在盘上（不清空用户数据）
        bad_blob = KEY_ENC_PREFIX + "bm90LWEtcmVhbC1ibG9i"
        with open(store_path(), "w", encoding="utf-8") as f:
            json.dump({"profiles": [{"id": "rot", "name": "异地密钥", "port": 18809,
                                     "endpoint_type": "chat", "model": "glm-5.2",
                                     "upstream": "http://127.0.0.1:18910/v1/chat/completions",
                                     "api_key": bad_blob}],
                       "auto_restore": False, "running": []}, f)
        load_store()
        with STATE_LOCK:
            rot = find_profile("rot")
        r["key_bad_reads_empty"] = bool(rot and rot.get("api_key") == "")
        with open(store_path(), "r", encoding="utf-8") as f:
            r["key_bad_kept_on_disk"] = bad_blob in f.read()

        # ---- 限流参数化：旧配置补默认 / 自定义生效 / 非法值拒绝 / 真实排队 ----
        _, st_def = j(base + "/__state")
        rotp = next((q for q in (st_def.get("profiles") or []) if q.get("id") == "rot"), {})
        r["rate_defaults_in_state"] = (rotp.get("rate_capacity") == 12 and
                                       rotp.get("rate_window") == 60)
        _, vlim = add("限流F", 18807, "chat",
                      "http://127.0.0.1:18910/v1/chat/completions", "glm-5.2",
                      {"rate_capacity": 1, "rate_window": 2})
        lim_id = vlim.get("id")
        _, st_lim = j(base + "/__state")
        lp = next((q for q in (st_lim.get("profiles") or []) if q.get("id") == lim_id), {})
        r["rate_custom_in_state"] = (lp.get("rate_capacity") == 1 and
                                     lp.get("rate_window") == 2)
        bad_rate = dict(DEFAULTS)
        bad_rate.update({"name": "非法限流", "port": 18808, "endpoint_type": "chat",
                         "upstream": "http://127.0.0.1:18910/v1/chat/completions",
                         "model": "glm-5.2", "api_key": "sk-test",
                         "rate_capacity": 0, "rate_window": 2})
        r["rate_invalid_rejected"] = j(base + "/__save", bad_rate)[0] == 400
        j(base + "/__start", {"ids": [lim_id]})
        t_rate = time.monotonic()
        for _ in range(2):
            call("http://127.0.0.1:18807/v1/chat/completions",
                 {"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})
        rate_elapsed = time.monotonic() - t_rate
        r["rate_elapsed"] = round(rate_elapsed, 2)
        r["rate_enforced"] = rate_elapsed >= 1.0
        j(base + "/__stop", {"ids": [lim_id]})

        # 配置位置已内化：settings.json 固定、profiles 跟随、索引退役、UI 零配置项
        _, st_set = j(base + "/__state")
        r["settings_count"] = len(st_set.get("settings_meta") or {}) == 5
        r["build_version"] = (st_set.get("build") or {}).get("version") == APP_VERSION
        r["no_duplicate_panel"] = "settingsPath" not in PANEL
        r["pick_file_available"] = PICK_FILE_AVAILABLE
        r["app_name_default"] = st_set["settings"]["app_name"] == "Trade Proxy"
        r["no_source_ref"] = "source" not in (st_set.get("build") or {})
        r["no_location_ui"] = ('data-tab="tabL"' not in PANEL and
                               'id="locationFields"' not in PANEL and
                               '<label>保存位置</label>' not in PANEL)
        r["settings_fixed"] = (os.path.normcase(st_set["settings_path"]) ==
                               os.path.normcase(os.path.join(HOME_OVERRIDE, SETTINGS_NAME)))
        r["settings_root_ok"] = (os.path.normcase(st_set["settings_root"]) ==
                                 os.path.normcase(HOME_OVERRIDE))
        r["no_anchor_in_state"] = ("anchor_path" not in st_set and
                                   "file_locations" not in st_set and
                                   "location_defaults" not in st_set)
        r["no_index_file"] = not os.path.isfile(os.path.join(HOME_OVERRIDE, ANCHOR_NAME))
        r["two_config_files"] = (os.path.isfile(st_set["settings_path"]) and
                                 os.path.isfile(st_set["profiles_path"]))
        r["auto_follows_system"] = (os.path.normcase(resolve_location("auto")[0]) ==
                                    os.path.normcase(settings_root()))
        # 位置不再是合法设置项：UI 零配置，API 也一律拒绝
        _, bad_loc = j(base + "/__setting_set", {"key": "settings_location", "value": HOME_OVERRIDE})
        _, bad_main = j(base + "/__setting_set", {"key": "main_settings_location", "value": HOME_OVERRIDE})
        _, bad_prof = j(base + "/__setting_set", {"key": "profiles_location", "value": HOME_OVERRIDE})
        r["location_keys_rejected"] = (not bad_loc.get("ok") and not bad_main.get("ok")
                                       and not bad_prof.get("ok"))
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
        # 旧版迁移：预置旧索引（含 profiles 手动位置）+ 旧设置目录，重启后必须全部沿用
        d_profiles = os.path.join(HOME_OVERRIDE, "manual_profiles")
        old_dir = os.path.join(HOME_OVERRIDE, "old_settings_dir")
        os.makedirs(d_profiles, exist_ok=True)
        os.makedirs(old_dir, exist_ok=True)
        old_settings = os.path.join(old_dir, SETTINGS_NAME)
        _write_json(old_settings, {"app_name": "迁移前名称", "theme": "dark",
                                   "accent_color": "#123456", "font_scale": 110})
        idx_path = os.path.join(HOME_OVERRIDE, ANCHOR_NAME)
        _write_json(idx_path, {"defaults": {"profiles_location": "auto",
                                            "settings_location": "auto"},
                               "overrides": {"profiles_location": d_profiles,
                                             "settings_location": old_dir}})
        # 主文件只留一个字段，迫使迁移去旧位置补全外观
        _write_json(settings_json_path(), {"app_name": "迁移前名称"})
        load_runtime_settings()  # 模拟用户升级后首次启动
        _, st_mig = j(base + "/__state")
        r["migrate_profiles_location"] = (
            os.path.normcase(os.path.dirname(st_mig["profiles_path"])) == os.path.normcase(d_profiles))
        r["migrate_appearance"] = (st_mig["settings"]["theme"] == "dark" and
                                   st_mig["settings"]["accent_color"] == "#123456" and
                                   st_mig["settings"]["font_scale"] == 110)
        r["migrate_index_removed"] = not os.path.isfile(idx_path)
        r["migrate_written_to_settings"] = (
            (_read_json(st_mig["settings_path"]) or {}).get("profiles_location") == d_profiles)
        # 无索引情况下重启仍沿用（位置信息已并入 settings.json）
        load_runtime_settings()
        _, st_mig2 = j(base + "/__state")
        r["migrate_persisted"] = (
            os.path.normcase(os.path.dirname(st_mig2["profiles_path"])) == os.path.normcase(d_profiles))
        r["appearance_persisted"] = (st_mig2["settings"]["theme"] == "dark" and
                                     st_mig2["settings"]["accent_color"] == "#123456")
        # 旧版同步副本 / 旧位置索引都不再产生新文件
        r["no_legacy_copy"] = not os.path.isfile(
            os.path.join(HOME_OVERRIDE, MAIN_SETTINGS_NAME))
        r["no_index_regenerated"] = not os.path.isfile(idx_path)
        # 全部恢复默认：外观回默认，内部 profiles 位置仍保留（不丢用户数据）
        _, sv3 = j(base + "/__settings_reset", {})
        r["reset_ok"] = bool(sv3.get("ok"))
        _, st_reset = j(base + "/__state")
        r["reset_state"] = (st_reset["settings"]["app_name"] == "Trade Proxy" and
                            st_reset["settings"]["theme"] == "light" and
                            os.path.normcase(os.path.dirname(st_reset["profiles_path"])) ==
                            os.path.normcase(d_profiles))
        # 旧格式设置文件兼容：无关字段被忽略，回退默认但不崩
        with open(settings_json_path(), "w", encoding="utf-8") as f:
            json.dump({"save_location": "auto", "profiles_location": "auto"}, f)
        load_runtime_settings()
        _, stold = j(base + "/__state")
        r["legacy_compat"] = (stold["settings"]["app_name"] == "Trade Proxy" and
                              len(stold.get("settings_meta") or {}) == 5)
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
              r["no_location_ui"] and r["settings_fixed"] and
              r["settings_root_ok"] and r["no_anchor_in_state"] and
              r["no_index_file"] and r["two_config_files"] and
              r["auto_follows_system"] and r["location_keys_rejected"] and
              r["single_ok"] and r["theme_changed"] and
              r["others_unchanged"] and r["appearance_all"] and r["invalid_rejected"] and
              r["invalid_keeps_state"] and
              r["migrate_profiles_location"] and r["migrate_appearance"] and
              r["migrate_index_removed"] and r["migrate_written_to_settings"] and
              r["migrate_persisted"] and r["appearance_persisted"] and
              r["no_legacy_copy"] and r["no_index_regenerated"] and
              r["legacy_compat"] and r["reset_ok"] and r["reset_state"] and
              r["no_duplicate_panel"] and r["pick_file_available"] and
              r["key_encrypted_on_disk"] and r["key_plain_not_on_disk"] and
              r["key_not_in_state"] and r["key_masked_in_state"] and
              r["key_bad_reads_empty"] and r["key_bad_kept_on_disk"] and
              r["rate_defaults_in_state"] and r["rate_custom_in_state"] and
              r["rate_invalid_rejected"] and r["rate_enforced"])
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

    url = "http://127.0.0.1:%d/" % CONSOLE_PORT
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
