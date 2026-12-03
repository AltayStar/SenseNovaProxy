# -*- coding: utf-8 -*-
"""运行日志落盘（V11.39）回归测试。

覆盖：
1. 热路径零磁盘 IO：log() 不写文件，只有 flush_logs() 才落盘；
2. 无变化不写盘：相同快照重复 flush 返回 False；
3. 原子写：os.replace 后不留 .tmp，且内容为合法 JSON；
4. 重启恢复：清空内存后 load_logs() 能恢复全局与每配置独立日志；
5. 隔离性：恢复后各配置 own_logs 不串台；
6. 上限：300/600/32 条与超长行截断，防止文件无限膨胀；
7. 异常降级：目录不可写 / 文件损坏 / 字段非法都不抛异常，不影响 log()；
8. own_logs 落盘往返：真实经过 log(profile=...) → flush → 清空 → load。
"""
import json
import os
import shutil
import tempfile

import trade_proxy_app as app


def _isolate():
    """把落盘路径重定向到临时目录，并重置内存日志状态。"""
    d = tempfile.mkdtemp(prefix="tplogs_")
    path = os.path.join(d, app.LOG_STORE_NAME)
    app.cfg.logs_store_path = lambda p=path: p
    app.LOGS.clear()
    app.PROFILE_LOGS.clear()
    app.LOG_SEQ[0] = 0
    app.LOG_FLUSHED_SEQ[0] = -1
    return d, path


def test_hot_path_no_disk_io():
    d, path = _isolate()
    try:
        app.log("hello", profile="A")
        app.log("world", profile="B")
        assert not os.path.exists(path), "log() 不应写磁盘"
        assert app.LOG_SEQ[0] == 2
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_flush_writes_valid_json_and_no_tmp():
    d, path = _isolate()
    try:
        app.log("hello", profile="A")
        assert app.flush_logs() is True
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        assert data["version"] == 1
        assert any("hello" in x for x in data["logs"])
        assert any("hello" in x for x in data["profile_logs"]["A"])
        assert not [x for x in os.listdir(d) if x.endswith(".tmp")], "残留临时文件"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_no_change_no_write():
    d, path = _isolate()
    try:
        app.log("hello", profile="A")
        assert app.flush_logs() is True
        assert app.flush_logs() is False, "无变化时应跳过刷盘"
        mtime = os.path.getmtime(path)
        assert app.flush_logs() is False
        assert os.path.getmtime(path) == mtime, "无变化时不应改动文件"
        assert app.flush_logs(force=True) is True, "force 应强制重写"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_restart_restores_global_and_own_logs():
    d, path = _isolate()
    try:
        app.log("a-only", profile="A")
        app.log("b-only", profile="B")
        app.log("sys", profile=None)
        assert app.flush_logs() is True
        # 模拟进程重启：内存全部清空
        app.LOGS.clear()
        app.PROFILE_LOGS.clear()
        app.load_logs()
        a = list(app.PROFILE_LOGS["A"])
        b = list(app.PROFILE_LOGS["B"])
        assert any("a-only" in x for x in a), a
        assert all("b-only" not in x for x in a), a
        assert any("b-only" in x for x in b), b
        assert all("a-only" not in x for x in b), b
        glob = list(app.LOGS)
        assert any("a-only" in x for x in glob)
        assert any("b-only" in x for x in glob)
        assert any("sys" in x for x in glob)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_retention_and_long_line_caps():
    d, path = _isolate()
    try:
        for i in range(400):
            app.log("n%d" % i, profile="R")
        app.log("X" * 5000, profile="R")
        assert app.flush_logs() is True
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        lines = data["profile_logs"]["R"]
        assert len(lines) <= 300, len(lines)
        assert len(data["logs"]) <= 600, len(data["logs"])
        assert all(len(x) <= 2000 for x in lines)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_profile_count_cap():
    d, path = _isolate()
    try:
        for i in range(40):
            app.log("m%d" % i, profile="P%d" % i)
        assert app.flush_logs() is True
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        assert len(data["profile_logs"]) <= 32
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_corrupt_file_is_safe():
    d, path = _isolate()
    try:
        for bad in ("not-json{", '[]', '{"logs": "oops", "profile_logs": 42}',
                    '{"logs": [null, 5, "ok"], "profile_logs": {"A": "bad"}}'):
            with open(path, "w", encoding="utf-8") as f:
                f.write(bad)
            app.load_logs()       # 不得抛异常
            app.log("still-alive", profile="A")   # 日志功能仍可用
        assert any("still-alive" in x for x in app.LOGS)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_unwritable_dir_degrades_quietly():
    d, path = _isolate()
    try:
        # 指向一个不存在且无法创建的目录
        app.cfg.logs_store_path = lambda: os.path.join(d, "no_such_dir", "x.json")
        app.log("hello", profile="A")
        assert app.flush_logs() is False, "写失败应返回 False 而非抛异常"
        app.log("after-failure", profile="A")
        assert any("after-failure" in x for x in app.LOGS), "失败后日志仍可用"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_own_logs_roundtrip_via_public_log():
    d, path = _isolate()
    try:
        app.log("request-A", profile="CFG_A")
        app.log("request-B", profile="CFG_B")
        app.flush_logs(force=True)
        app.LOGS.clear()
        app.PROFILE_LOGS.clear()
        app.load_logs()
        st_prof = [
            {"id": "a", "name": "CFG_A", "port": 18001,
             "endpoint_type": "chat", "upstream": "http://x", "model": "m"},
            {"id": "b", "name": "CFG_B", "port": 18002,
             "endpoint_type": "chat", "upstream": "http://x", "model": "m"},
        ]
        saved = app.PROFILES
        app.PROFILES[:] = st_prof
        try:
            st = app.state()
            own = {p["name"]: p["own_logs"] for p in st["profiles"]}
            assert any("request-A" in x for x in own["CFG_A"]), own
            assert all("request-B" not in x for x in own["CFG_A"]), own
            assert any("request-B" in x for x in own["CFG_B"]), own
            scope, lines = app.pick_log_lines(st, "a")
            assert scope == "正在查看：CFG_A"
            assert any("request-A" in x for x in lines)
            assert all("request-B" not in x for x in lines)
        finally:
            app.PROFILES[:] = saved
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
    print("RESULT = PASS (%d tests)" % len(fns))
