# -*- coding: utf-8 -*-
"""构建脚本防呆回归测试（V11.38）。

背景：曾因用错解释器（无 PyInstaller）打包失败，但 dist/ 残留旧 exe，
旧版 step_build 只判断「文件存在」就放行，把 V11.37 的包当 V11.38 投放。

本测试通过静态断言锁定三重防呆，避免以后被改回去。
"""
import io
import os

HERE = os.path.dirname(os.path.abspath(__file__))
BUILD_PY = os.path.join(os.path.dirname(HERE), "build.py")


def _text():
    return io.open(BUILD_PY, encoding="utf-8").read()


def test_pick_build_python_exists():
    text = _text()
    assert "def pick_build_python():" in text
    assert "import PyInstaller, clr_loader, pythonnet" in text
    assert "TP_BUILD_PYTHON" in text
    # 必须真的用探测结果去跑 PyInstaller，而不是仍用 sys.executable
    assert "[build_py, \"-m\", \"PyInstaller\"" in text


def test_returncode_checked():
    text = _text()
    assert "r.returncode != 0" in text
    assert "PyInstaller 退出码" in text


def test_stale_dist_rejected():
    text = _text()
    assert "old_mtime" in text
    assert "未被重新生成" in text
    assert "拒绝投放旧产物" in text


def test_exe_version_probe_guard():
    text = _text()
    assert "def verify_exe_version(version):" in text
    assert '"--version-out"' in text
    assert "got != version" in text
    assert "拒绝投放" in text
    assert "TimeoutExpired" in text
    assert "verify_exe_version(version)" in text  # step_publish 里真的调用了


def test_app_has_version_probe():
    src = io.open(os.path.join(os.path.dirname(HERE),
                               "trade_proxy_app.py"), encoding="utf-8").read()
    assert '"--version-out" in sys.argv' in src
    assert "f.write(APP_VERSION)" in src
    # 探针必须排在自动更新之前，否则校验会消费更新包
    i_probe = src.index('"--version-out" in sys.argv')
    i_update = src.index("    check_and_apply_update()")
    assert i_probe < i_update, "版本探针必须早于自动更新"


def test_build_py_syntax():
    import ast
    ast.parse(_text())


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
    print("RESULT = PASS (%d tests)" % len(fns))
