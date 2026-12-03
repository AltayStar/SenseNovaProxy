# -*- coding: utf-8 -*-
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


class HTTPBase(BaseHTTPRequestHandler):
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

    class ProxyHandler(HTTPBase):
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

