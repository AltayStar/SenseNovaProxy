"""每个配置运行日志独立（PROFILE_LOGS）的回归测试。

验证：
1. 两个配置的日志互不混入对方的 own_logs；
2. 全局 LOGS 仍含全部（向后兼容"全部配置"视图）；
3. state() 返回的每个 profile 带 own_logs 字段；
4. 单配置独立保留约 300 行（maxlen）；
5. 可独立清空某配置日志而不影响其他配置与全局视图。
"""
import trade_proxy_app as app


def _reset():
    app.LOGS.clear()
    app.PROFILE_LOGS.clear()


def test_separation():
    _reset()
    app.log("msgA", profile="CFG_A")
    app.log("msgB", profile="CFG_B")
    app.log("sys-event", profile=None)
    a = list(app.PROFILE_LOGS["CFG_A"])
    b = list(app.PROFILE_LOGS["CFG_B"])
    assert any("msgA" in x and "[CFG_A]" in x for x in a), a
    assert all("msgB" not in x for x in a), a
    assert any("msgB" in x and "[CFG_B]" in x for x in b), b
    assert all("msgA" not in x for x in b), b
    glob = list(app.LOGS)
    assert any("msgA" in x for x in glob)
    assert any("msgB" in x for x in glob)
    assert any("sys-event" in x for x in glob)


def test_own_logs_in_state():
    _reset()
    app.log("hello", profile="Z1")
    saved = app.PROFILES
    app.PROFILES[:] = [{"id": "z1", "name": "Z1", "port": 18001,
                     "endpoint_type": "chat", "upstream": "http://x",
                     "model": "m", "running": False}]
    try:
        st = app.state()
        prof = st["profiles"][0]
        assert "own_logs" in prof
        assert any("hello" in x and "[Z1]" in x for x in prof["own_logs"]), prof["own_logs"]
    finally:
        app.PROFILES[:] = saved


def test_retention_maxlen():
    _reset()
    for i in range(400):
        app.log("n%d" % i, profile="R")
    dq = app.PROFILE_LOGS["R"]
    assert len(dq) == 300, len(dq)
    assert "n399" in dq[-1], dq[-1]
    assert "n0" not in dq


def test_independent_clear():
    _reset()
    app.log("a", profile="C1")
    app.log("b", profile="C2")
    app.PROFILE_LOGS["C1"].clear()
    assert len(app.PROFILE_LOGS["C1"]) == 0
    assert len(app.PROFILE_LOGS["C2"]) == 1
    g = list(app.LOGS)
    assert any("a" in x for x in g) and any("b" in x for x in g)


if __name__ == "__main__":
    test_separation()
    test_own_logs_in_state()
    test_retention_maxlen()
    test_independent_clear()
    print("RESULT = PASS")
