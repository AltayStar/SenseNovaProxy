# -*- coding: utf-8 -*-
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
APP_VERSION = "V11.65"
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
    DEFAULTS_MAP.clear()
    DEFAULTS_MAP.update(PRESET_LOCATION_DEFAULTS)
    apply_location_state()
    for k in LOCATION_KEYS:
        result[k] = LOCATIONS[k]
    # 就地替换，不重新绑定：其它模块 star-import 拿到的是同一个 dict 对象
    APP.clear()
    APP.update(result)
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
        APP.clear()
        APP.update(snapshot)
        _sync_setting_files()
        return {"ok": False, "problems": problems}
    return {"ok": True, "problems": []}


def reset_settings():
    """恢复外观默认值；内部 profiles 位置沿用不动，避免丢用户数据。"""
    global APP, WINDOW
    loc = {k: APP.get(k, "auto") for k in LOCATION_KEYS}
    APP.clear()
    APP.update(APP_DEFAULTS)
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
# 能力开关：由上层在导入时探测后写入（就地改 dict，star-import 到的也是同一个对象）
#   pick_file —— 原生「另存为」对话框是否可用，只有 console 层知道
FEATURES = {"pick_file": os.name == "nt"}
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
    """读配置。PROFILES / SETTINGS 都是就地替换（不重新绑定），
    这样其它模块 star-import 到的始终是同一个容器对象。"""
    global PROFILES, SETTINGS
    try:
        with open(store_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        plist = data.get("profiles") or []
        for p in plist:
            if not p.get("id"):
                p["id"] = uuid.uuid4().hex[:8]
        PROFILES[:] = [migrate(p) for p in plist]
        SETTINGS.clear()
        SETTINGS.update({
            "auto_restore": False,   # 永不自动启动，忽略文件里的历史值
            "running": list(data.get("running") or []),
        })
        save_store()
    except FileNotFoundError:
        PROFILES[:] = [new_profile()]
        save_store()
    except Exception as e:
        log("[app] 配置读取失败，使用默认配置：%s" % e)
        PROFILES[:] = [new_profile()]
    if not PROFILES:
        PROFILES[:] = [new_profile()]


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
            "pick_file_available": bool(FEATURES.get("pick_file")),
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

