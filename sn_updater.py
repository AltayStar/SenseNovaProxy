# -*- coding: utf-8 -*-
"""自动更新层（updater）。

约定「更新/version.json + 更新/SenseNovaProxy.exe」的投放格式：启动时比对
版本、校验 PE 头 / 体积 / SHA-256、替换自身（先改名让出路径）、清掉 _PYI_*/_MEIPASS*
环境变量后拉起重启，失败自动回滚。更新记录落盘到 更新历史/update.log。
"""
import hashlib
import json
import os
import re
import shutil
import sys
import time

from sn_config import *          # noqa: F401,F403
import sn_config as cfg          # noqa: F401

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


def after_update():
    """本次启动是否来自自动更新（ui 的单实例等待策略要用）。"""
    return bool(_AFTER_UPDATE)


def sha256_file(path):
    """分块计算 SHA-256（更新包 13 MB 级，一次性读入也无压力，分块更稳）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_package(pkg, meta):
    """校验更新包，返回 (ok, 原因)。

    四道关：PE 头（MZ）→ 体积下限 → 清单体积 → 清单 SHA-256。
    清单里没有 sha256 时退回旧格式行为（只验 MZ + 体积），这样手工投放的
    老更新包仍然装得上；只要清单带了 sha256，就按它严格比对。
    """
    try:
        size = os.path.getsize(pkg)
        with open(pkg, "rb") as f:
            head = f.read(2)
    except Exception as e:
        return False, "无法读取更新包：%s" % e
    if head != b"MZ":
        return False, "不是 PE 可执行文件"
    if size < 1024 * 1024:
        return False, "文件过小（%d 字节）" % size
    want_size = meta.get("size")
    if isinstance(want_size, int) and want_size > 0 and size != want_size:
        return False, "体积不符（清单 %d / 实际 %d）" % (want_size, size)
    want = str(meta.get("sha256") or "").strip().lower()
    if not want:
        return True, "清单未提供 sha256（旧格式），仅做 MZ/体积校验"
    try:
        got = sha256_file(pkg)
    except Exception as e:
        return False, "计算摘要失败：%s" % e
    if got != want:
        return False, "SHA-256 不符（清单 %s… / 实际 %s…）" % (want[:12], got[:12])
    return True, "sha256 校验通过"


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
        # 完整性校验：PE 头 / 体积 / 清单 SHA-256（清单给了摘要就严格比对）
        ok, why = verify_package(pkg, meta)
        if not ok:
            _update_log("更新包无效，跳过：%s（%s）" % (pkg, why))
            return False
        if meta.get("sha256"):
            _update_log("更新包校验通过：%s，%d 字节，sha256 %s…"
                        % (os.path.basename(pkg), os.path.getsize(pkg),
                           str(meta["sha256"]).strip().lower()[:12]))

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
            # 落盘后再验一次：防复制过程被中断/篡改，避免装上一个坏包
            want = str(meta.get("sha256") or "").strip().lower()
            if want and sha256_file(cur) != want:
                raise ValueError("落盘后 SHA-256 不一致")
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

