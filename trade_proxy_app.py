#!/usr/bin/env python3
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
from sn_config import _read_json, _write_json   # 自检会直接读写配置文件
import sn_config as cfg          # noqa: F401
from sn_proxy import *           # noqa: F401,F403
from sn_console import *         # noqa: F401,F403
from sn_ui import *              # noqa: F401,F403
from sn_updater import *         # noqa: F401,F403  清理/更新入口仍需裸调用
import sn_updater as upd         # noqa: F401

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
    # home 是会被重新绑定的标量，必须写回 cfg 模块（star-import 的是导入时的值）
    cfg.HOME_OVERRIDE = tempfile.mkdtemp(prefix="snproxy_v6_test_")
    home = cfg.HOME_OVERRIDE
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
        console, port = start_console(18900)
        cfg.CONSOLE_PORT = port
        threading.Thread(target=console.serve_forever,
                         kwargs={"poll_interval": 0.1}, daemon=True).start()
        base = "http://127.0.0.1:%d" % port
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

        # ---- 更新包 SHA-256 清单校验：正确摘要放行、篡改/体积不符拒绝、旧清单兼容 ----
        updir = os.path.join(home, "updtest")
        os.makedirs(updir, exist_ok=True)
        fake = os.path.join(updir, "fake_pkg.exe")
        with open(fake, "wb") as f:
            f.write(b"MZ" + b"\x00" * (1024 * 1024 + 16))
        good_hash = upd.sha256_file(fake)
        r["update_sha_ok"] = upd.verify_package(fake, {"sha256": good_hash})[0]
        r["update_sha_rejected"] = not upd.verify_package(
            fake, {"sha256": "0" * 64})[0]
        r["update_sha_legacy_ok"] = upd.verify_package(fake, {"version": "V1.0"})[0]
        r["update_size_rejected"] = not upd.verify_package(
            fake, {"sha256": good_hash, "size": 123})[0]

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
                               os.path.normcase(os.path.join(home, SETTINGS_NAME)))
        r["settings_root_ok"] = (os.path.normcase(st_set["settings_root"]) ==
                                 os.path.normcase(home))
        r["no_anchor_in_state"] = ("anchor_path" not in st_set and
                                   "file_locations" not in st_set and
                                   "location_defaults" not in st_set)
        r["no_index_file"] = not os.path.isfile(os.path.join(home, ANCHOR_NAME))
        r["two_config_files"] = (os.path.isfile(st_set["settings_path"]) and
                                 os.path.isfile(st_set["profiles_path"]))
        r["auto_follows_system"] = (os.path.normcase(resolve_location("auto")[0]) ==
                                    os.path.normcase(settings_root()))
        # 位置不再是合法设置项：UI 零配置，API 也一律拒绝
        _, bad_loc = j(base + "/__setting_set", {"key": "settings_location", "value": home})
        _, bad_main = j(base + "/__setting_set", {"key": "main_settings_location", "value": home})
        _, bad_prof = j(base + "/__setting_set", {"key": "profiles_location", "value": home})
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
        d_profiles = os.path.join(home, "manual_profiles")
        old_dir = os.path.join(home, "old_settings_dir")
        os.makedirs(d_profiles, exist_ok=True)
        os.makedirs(old_dir, exist_ok=True)
        old_settings = os.path.join(old_dir, SETTINGS_NAME)
        _write_json(old_settings, {"app_name": "迁移前名称", "theme": "dark",
                                   "accent_color": "#123456", "font_scale": 110})
        idx_path = os.path.join(home, ANCHOR_NAME)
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
            os.path.join(home, MAIN_SETTINGS_NAME))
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
              r["rate_invalid_rejected"] and r["rate_enforced"] and
              r["update_sha_ok"] and r["update_sha_rejected"] and
              r["update_sha_legacy_ok"] and r["update_size_rejected"])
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

def main():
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
        console, port = start_console(read_console_port(), 20)
    except Exception as e:
        try:
            with open(os.path.join(real_dir(), "startup_error.txt"), "w", encoding="utf-8") as f:
                f.write("控制台启动失败：%s\n" % e)
        except Exception:
            pass
        os._exit(2)

    cfg.CONSOLE_PORT = port
    log("[app] 管理控制台已就绪 http://127.0.0.1:%d/" % port)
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

