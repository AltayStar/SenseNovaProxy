# -*- coding: utf-8 -*-
"""Trade Proxy 一键构建 / 发布工具。

在「源码/」目录下运行：

    python build.py                    版本号 +1 → 自检 → 打包 → 投放到 ../更新/
    python build.py --version V11.30  用指定版本号构建（可与当前相同）
    python build.py --check           只做语法检查 + 自检，不改版本、不打包
    python build.py --no-publish      打包但不投放更新包（产物留在 dist/）
    python build.py --deploy          打包并直接替换 ../程序/ 下的 exe（需先退出程序）
    python build.py --skip-e2e        跳过深色主题实跑回归（默认有桌面会话时自动跑）


改完 trade_proxy_app.py 后直接跑 `python build.py` 即可：程序下次打开会自动
安装 更新/ 里的新版本并重启。
"""
import argparse
import ast
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "trade_proxy_app.py")
SPEC = os.path.join(HERE, "SenseNovaProxy.spec")
BASE = os.path.dirname(HERE)                 # SenseNovaProxy/
DIST = os.path.join(HERE, "dist", "SenseNovaProxy.exe")
UPD = os.path.join(BASE, "更新")
PROG = os.path.join(BASE, "程序")

# 分模块后的分层顺序：越靠后越「上层」。底层不得反向 import 上层。
LAYERS = ["sn_config.py", "sn_proxy.py", "sn_console.py",
          "sn_updater.py", "sn_ui.py", "trade_proxy_app.py"]
VERSION_FILE = "sn_config.py"      # APP_VERSION 的唯一落点


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_version():
    src = os.path.join(HERE, VERSION_FILE)
    m = re.search(r'^APP_VERSION\s*=\s*"V(\d+)\.(\d+)"',
                  io.open(src, encoding="utf-8").read(), re.M)
    if not m:
        raise SystemExit("未找到 APP_VERSION，请检查 %s" % VERSION_FILE)
    return (int(m.group(1)), int(m.group(2)))


def write_version(maj, mnr):
    path = os.path.join(HERE, VERSION_FILE)
    text = io.open(path, encoding="utf-8").read()
    text2 = re.sub(r'^APP_VERSION\s*=\s*"[^"]+"',
                   'APP_VERSION = "V%d.%d"' % (maj, mnr),
                   text, count=1, flags=re.M)
    io.open(path, "w", encoding="utf-8", newline="").write(text2)


def _module_imports(tree):
    """收集一个文件里 import 到的顶层模块名。"""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if not node.level and node.module:
                out.append(node.module.split(".")[0])
    return out


def check_undefined_names():
    """静态检查每个模块里函数引用的全局名是否真的存在。

    拆分后，代码从单文件分散到多个模块，很容易出现「调用了某个函数，但
    本模块没有 import 它」的情况 —— 这类 bug 只在真正执行到那行时才报
    NameError，`--selftest` 和 `--version-out` 都可能绕过（V11.63 就因此
    带了一个 GUI 启动即崩的 bug）。本检查用字节码里的 LOAD_GLOBAL 在
    "导入后"静态验证，不依赖运行路径覆盖。
    """
    import builtins
    import dis
    import importlib
    import types

    builtin_names = set(dir(builtins))
    problems = []
    for name in LAYERS:
        mod_name = name[:-3]
        try:
            mod = importlib.import_module(mod_name)
        except Exception as e:
            raise SystemExit("导入 %s 失败：%s" % (mod_name, e))
        allowed = set(vars(mod)) | builtin_names
        for obj in list(vars(mod).values()):
            if not (isinstance(obj, types.FunctionType)
                    and obj.__module__ == mod_name):
                continue
            stack = [obj.__code__]
            while stack:
                code = stack.pop()
                for const in code.co_consts:
                    if isinstance(const, types.CodeType):
                        stack.append(const)
                for ins in dis.get_instructions(code):
                    if ins.opname in ("LOAD_GLOBAL", "LOAD_NAME"):
                        arg = ins.argval
                        if isinstance(arg, str) and arg not in allowed:
                            problems.append("%s() → %r" % (code.co_name, arg))
    # 去重保序
    seen = set()
    uniq = [p for p in problems if not (p in seen or seen.add(p))]
    if uniq:
        raise SystemExit("发现未定义全局名（拆分后漏 import）：\n  "
                         + "\n  ".join(uniq))
    print("[1/5] 未定义名检查 OK（%d 个模块）" % len(LAYERS), flush=True)


def step_check():
    # 语法 + 分层契约：底层反向 import 上层会立刻报错，避免循环依赖悄悄长回来
    order = {name[:-3]: i for i, name in enumerate(LAYERS)}
    for name in LAYERS:
        path = os.path.join(HERE, name)
        tree = ast.parse(io.open(path, encoding="utf-8").read())
        if name == "trade_proxy_app.py":     # 入口负责装配，允许 import 所有层
            continue
        for mod in _module_imports(tree):
            if mod in order and mod != name[:-3] and order[mod] > order[name[:-3]]:
                raise SystemExit("分层被打破：%s 反向 import 了上层 %s" % (name, mod))
    print("[1/5] 语法 + 分层契约 OK（%d 个文件）" % len(LAYERS), flush=True)
    check_undefined_names()
    # 自检会启停本地 mock 端口，偶尔因端口释放时序偶发失败，重试一次
    for attempt in (1, 2):
        subprocess.run([sys.executable, "trade_proxy_app.py", "--selftest"],
                       cwd=HERE, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=180)
        log_path = os.path.join(HERE, "selftest.log")
        tail = (io.open(log_path, encoding="utf-8", errors="replace").read()[-300:]
                if os.path.isfile(log_path) else "")
        if "RESULT=PASS" in tail:
            print("[2/5] 核心自检 PASS%s" %
                  ("（重试后通过）" if attempt > 1 else ""), flush=True)
            return
        if attempt == 1:
            time.sleep(1.5)
    raise SystemExit("自检两次未通过，请查看 selftest.log")


def pick_build_python():
    """选出真正装了 PyInstaller 的解释器；spec 依赖 pythonnet/clr_loader，
    用错解释器会打不出可用的 exe。可用环境变量 TP_BUILD_PYTHON 覆盖。"""
    candidates = [os.environ.get("TP_BUILD_PYTHON"),
                  r"D:\Work Files\python\python.exe",
                  sys.executable]
    for py in candidates:
        if not py or not os.path.isfile(py):
            continue
        try:
            probe = subprocess.run(
                [py, "-c", "import PyInstaller, clr_loader, pythonnet"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            if probe.returncode == 0:
                return py
        except Exception:
            continue
    return None


def step_build():
    # 曾经用错解释器（无 PyInstaller）时打包直接失败，但 dist/ 里残留着上一版
    # exe，旧逻辑只判断「文件存在」就放行，把旧包当新版投放。这里三重防呆：
    build_py = pick_build_python()
    if not build_py:
        raise SystemExit(
            "未找到带 PyInstaller + pythonnet 的解释器，无法打包。\n"
            "请安装依赖或用 TP_BUILD_PYTHON 指定，例如：\n"
            '  "D:\\Work Files\\python\\python.exe" build.py')
    if os.path.normcase(build_py) != os.path.normcase(sys.executable):
        print("[3/5] 使用打包解释器: %s" % build_py, flush=True)

    old_mtime = os.path.getmtime(DIST) if os.path.isfile(DIST) else 0
    r = subprocess.run([build_py, "-m", "PyInstaller", "--clean",
                        "--noconfirm", SPEC], cwd=HERE,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=900)
    # 防呆 1：打包进程必须成功退出
    if r.returncode != 0:
        print((r.stdout or b"").decode("utf-8", "replace")[-3000:])
        raise SystemExit("PyInstaller 退出码 %d，打包失败" % r.returncode)
    if not os.path.isfile(DIST):
        print((r.stdout or b"").decode("utf-8", "replace")[-2000:])
        raise SystemExit("打包失败，未生成 dist/SenseNovaProxy.exe")
    # 防呆 2：产物必须被真正重写，禁止复用残留的旧 exe
    if os.path.getmtime(DIST) <= old_mtime:
        raise SystemExit("dist/SenseNovaProxy.exe 未被重新生成（时间戳未变），"
                         "拒绝投放旧产物")
    print("[3/5] 打包完成  md5=%s" % md5(DIST), flush=True)


def verify_exe_version(version):
    """启动刚打出的 exe，让它写出内嵌 APP_VERSION，校验与待投放版本一致。

    exe 的 --version-out 分支在自动更新/控制台/界面之前就退出，因此本校验
    不会消费「更新/」里的包，也不会占用端口或单实例互斥锁。
    """
    fd, tmp = tempfile.mkstemp(prefix="tpver_", suffix=".txt")
    os.close(fd)
    try:
        r = subprocess.run([DIST, "--version-out", tmp],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=120)
        got = ""
        try:
            got = io.open(tmp, encoding="utf-8").read().strip()
        except Exception:
            pass
        if r.returncode != 0 or got != version:
            out = (r.stdout or b"").decode("utf-8", "replace")[-1000:]
            raise SystemExit(
                "exe 内嵌版本校验失败：期望 %s，实际 %r（退出码 %s），拒绝投放。\n%s"
                % (version, got, r.returncode, out))
        print("[4/5] 版本校验 OK（exe 内嵌 %s）" % got, flush=True)
    except subprocess.TimeoutExpired:
        raise SystemExit("exe 版本探针超时（120s），拒绝投放")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def step_publish(version, args):
    if args.skip_version_probe:
        # 环境逃逸阀：无交互桌面/CLR 初始化 hang 的会话里，windowed exe 连纯
        # Python 的 --version-out 探针都会挂住。产物内嵌版本已由 write_version
        # 写入 sn_config.py 且经 step_check 校验，此处跳过运行期探针。
        print("[4/5] 已跳过 exe 版本运行期探针（--skip-version-probe）", flush=True)
    else:
        verify_exe_version(version)   # 无论投放 / 部署 / 仅打包，都先验产物
    if args.no_publish:
        print("[4/5] 已跳过投放（--no-publish）", flush=True)
        return
    if args.deploy:
        dst = os.path.join(PROG, "SenseNovaProxy.exe")
        try:
            shutil.copy2(DIST, dst)
        except Exception as e:
            raise SystemExit("替换失败（程序可能仍在运行，请先退出）：%s" % e)
        print("[4/5] 已直接部署到 程序/  md5=%s" % md5(dst), flush=True)
    else:
        os.makedirs(UPD, exist_ok=True)
        pkg = os.path.join(UPD, "SenseNovaProxy.exe")
        shutil.copy2(DIST, pkg)
        digest = sha256(pkg)
        with io.open(os.path.join(UPD, "version.json"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"version": version,
                                "file": "SenseNovaProxy.exe",
                                "size": os.path.getsize(pkg),
                                "sha256": digest},
                               ensure_ascii=False, indent=2) + "\n")
        print("[4/5] 更新包已投放到 更新/（体积 %d，sha256 %s…）"
              % (os.path.getsize(pkg), digest[:12]), flush=True)


def has_desktop_session():
    """判断当前是否为可显示 GUI 的交互桌面会话（非 headless/服务）。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        u = ctypes.windll.user32
        if u.GetSystemMetrics(0) <= 0:        # SM_CXSCREEN
            return False
        if u.GetDesktopWindow() == 0:
            return False
        return True
    except Exception:
        return False


def pick_e2e_python():
    """选一个能跑 dark_e2e 的解释器：需要 ctypes(stdlib) + Pillow。"""
    cands = [os.environ.get("TP_E2E_PYTHON"),
             sys.executable,
             os.environ.get("TP_BUILD_PYTHON"),
             r"D:\Work Files\python\python.exe"]
    for py in cands:
        if not py or not os.path.isfile(py):
            continue
        try:
            r = subprocess.run(
                [py, "-c",
                 "import PIL, ctypes; ctypes.windll.user32.GetDesktopWindow()"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            if r.returncode == 0:
                return py
        except Exception:
            continue
    return None


def step_dark_e2e(version, args):
    """发布前自检：启动刚打出的 exe，切换深色主题并截图像素校验实时套用。

    仅在有交互桌面会话且存在带 Pillow 的 Python 时执行；否则跳过且不阻断发版。
    """
    if args.skip_e2e:
        print("[5/5] 已跳过深色主题实跑回归（--skip-e2e）", flush=True)
        return
    if not has_desktop_session():
        print("[5/5] 当前无交互桌面会话，跳过深色主题实跑回归"
              "（需 Windows 桌面 + Pillow）", flush=True)
        return
    py = pick_e2e_python()
    if not py:
        print("[5/5] 未找到带 Pillow 的 Python，跳过深色主题实跑回归"
              "（pip install Pillow 或用 TP_E2E_PYTHON 指定）", flush=True)
        return
    env = os.environ.copy()
    env["SN_EXE"] = DIST                      # 直接校验刚打出的产物
    print("[5/5] 深色主题实跑回归：启动 exe + 截图像素校验实时套用...", flush=True)
    r = subprocess.run([py, "-m", "tests.dark_e2e"], cwd=HERE, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
    print((r.stdout or b"").decode("utf-8", "replace"), flush=True)
    if r.returncode != 0:
        raise SystemExit("深色主题实跑回归未通过，拒绝发版（见上方结果）")
    print("[5/5] 深色主题实跑回归 PASS", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Trade Proxy 构建与发布")
    ap.add_argument("--version", help="指定版本号，如 V11.30")
    ap.add_argument("--check", action="store_true", help="仅语法检查 + 自检")
    ap.add_argument("--no-publish", action="store_true", help="打包但不投放更新包")
    ap.add_argument("--deploy", action="store_true", help="打包并直接替换程序目录的 exe")
    ap.add_argument("--skip-e2e", action="store_true", help="跳过深色主题实跑回归")
    ap.add_argument("--skip-version-probe", action="store_true",
                    help="跳过 exe 版本运行期探针（无桌面/CLR hang 的会话用）")
    args = ap.parse_args()

    maj, mnr = read_version()
    print("当前版本: V%d.%d" % (maj, mnr), flush=True)

    if args.check:
        step_check()
        print("DONE: 检查通过，未改动版本、未打包", flush=True)
        return

    if args.version:
        m = re.fullmatch(r"V(\d+)\.(\d+)", args.version)
        if not m:
            raise SystemExit("版本号格式应为 V数字.数字，例如 V11.30")
        version = args.version
        write_version(int(m.group(1)), int(m.group(2)))
    else:
        version = "V%d.%d" % (maj, mnr + 1)
        write_version(maj, mnr + 1)
    print("构建版本: %s（已写回 %s）" % (version, VERSION_FILE), flush=True)

    step_check()
    step_build()
    step_dark_e2e(version, args)
    step_publish(version, args)
    print("DONE: %s" % version, flush=True)


if __name__ == "__main__":
    main()
