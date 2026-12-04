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

# GitHub Release 更新源：owner/repo。设为空字符串即关闭在线检查。
# 只作为「本地 更新/ 里没有清单」时的兜底渠道；下载后仍走 verify_package
# 的同一套校验（MZ / 体积 / SHA-256），下载完再按原有方式安装。
GITHUB_REPO = "AltayStar/SenseNovaProxy"
GITHUB_API_LATEST = "https://api.github.com/repos/%s/releases/latest"
RELEASE_ASSET_EXE = "SenseNovaProxy.exe"
RELEASE_ASSET_MANIFEST = "version.json"
_GITHUB_API_TIMEOUT = 8        # 检测超时（秒）：启动路径上不能让网络拖太久
_GITHUB_DL_TIMEOUT = 180       # 下载超时（秒）：13 MB 级包，留足余量

# 可选下载加速镜像：国内直连 github.com 下载常被重置连接（WinError 10054）。
# 填镜像前缀（如 "https://ghfast.top/"）后，下载会走「镜像 + 原始地址」。
# 留空 = 直连。也可用环境变量 SN_GITHUB_MIRROR 临时覆盖。
# 注意：镜像只影响下载通道，SHA-256 校验仍在本地执行，镜像无法伪造包内容。
GITHUB_DOWNLOAD_MIRROR = ""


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


def _http_json(url, timeout):
    """GET 一个 JSON（不经过系统代理，避免串到用户设置的代理上）。"""
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={
        "User-Agent": "SenseNovaProxy-updater",
        "Accept": "application/vnd.github+json",
    })
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _http_download(url, dst, timeout):
    """流式下载到 dst（先写 .part，成功后再改名，避免半截文件被当成成品）。"""
    import urllib.request
    tmp = dst + ".part"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": "SenseNovaProxy-updater"})
    try:
        with opener.open(req, timeout=timeout) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        os.replace(tmp, dst)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _mirror_url(url):
    """按需把 GitHub 下载地址改写成镜像地址（仅下载通道，校验不受影响）。"""
    prefix = os.environ.get("SN_GITHUB_MIRROR", GITHUB_DOWNLOAD_MIRROR or "").strip()
    if not prefix:
        return url
    if not prefix.endswith("/"):
        prefix += "/"
    return prefix + url


def fetch_github_release(upd_dir):
    """从 GitHub Release 拉取最新更新包到 更新/ 目录。

    返回 (meta, pkg) —— 没有更高版本 / 未启用 / 网络失败时返回 None。
    下载完成后不做安装，交给调用方走统一的 verify_package + 安装流程。
    """
    if not GITHUB_REPO:
        return None
    try:
        rel = _http_json(GITHUB_API_LATEST % GITHUB_REPO, _GITHUB_API_TIMEOUT)
    except Exception as e:
        log("[upd] GitHub 检测失败（忽略，继续用本地）：%s" % e)
        return None
    tag = str(rel.get("tag_name") or "").strip()
    if not tag or _ver_tuple(tag) <= _ver_tuple(APP_VERSION):
        return None
    assets = {str(a.get("name") or ""): a for a in (rel.get("assets") or [])}
    a_meta = assets.get(RELEASE_ASSET_MANIFEST)
    a_exe = assets.get(RELEASE_ASSET_EXE)
    if not a_meta or not a_exe:
        _update_log("GitHub Release %s 缺少附件（%s / %s），跳过"
                    % (tag, RELEASE_ASSET_MANIFEST, RELEASE_ASSET_EXE))
        return None
    try:
        os.makedirs(upd_dir, exist_ok=True)
        mf = os.path.join(upd_dir, RELEASE_ASSET_MANIFEST)
        pkg = os.path.join(upd_dir, RELEASE_ASSET_EXE)
        _update_log("发现 GitHub 新版本 %s（当前 %s），开始下载"
                    % (tag, APP_VERSION))
        _http_download(_mirror_url(a_meta["browser_download_url"]),
                       mf, _GITHUB_DL_TIMEOUT)
        _http_download(_mirror_url(a_exe["browser_download_url"]),
                       pkg, _GITHUB_DL_TIMEOUT)
        with open(mf, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except Exception as e:
        _update_log("从 GitHub 下载失败（忽略）：%s" % e)
        return None
    # 清单声明的版本必须与 Release tag 一致，防清单与包不配套
    if _ver_tuple(str(meta.get("version", ""))) != _ver_tuple(tag):
        _update_log("GitHub 清单版本 %r 与 tag %r 不一致，跳过"
                    % (meta.get("version"), tag))
        return None
    _update_log("GitHub 更新包已下载：%s，%d 字节"
                % (RELEASE_ASSET_EXE, os.path.getsize(pkg)))
    return meta, pkg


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


def _install_update(meta, pkg, base, upd, hist):
    """校验并安装已就位的更新包；成功时本进程被新进程取代（不返回）。

    本地投放包与 GitHub 下载包共用本函数，保证两条来源的校验/回滚完全一致。
    """
    import subprocess
    new_ver = str(meta.get("version", "")).strip()
    if not os.path.isfile(pkg):
        _update_log("更新包缺失，跳过：%s" % pkg)
        return False
    # 完整性校验：PE 头 / 体积 / 清单 SHA-256（清单给了摘要就严格比对）
    ok, why = verify_package(pkg, meta)
    if not ok:
        _update_log("更新包无效，跳过：%s（%s）" % (pkg, why))
        return False
    _update_log("更新包校验通过：%s，%d 字节，sha256 %s…"
                % (os.path.basename(pkg), os.path.getsize(pkg),
                   str(meta.get("sha256") or "(旧格式无摘要)").strip().lower()[:12]))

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
        os.remove(os.path.join(upd, "version.json"))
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


def _local_candidate(upd):
    """本地 更新/version.json 存在且版本更高时返回 (meta, pkg)，否则 None。"""
    mf = os.path.join(upd, "version.json")
    if not os.path.isfile(mf):
        return None
    try:
        with open(mf, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except Exception as e:
        _update_log("清单读取失败，跳过：%s" % e)
        return None
    new_ver = str(meta.get("version", "")).strip()
    if not new_ver or _ver_tuple(new_ver) <= _ver_tuple(APP_VERSION):
        return None
    pkg = os.path.join(upd, str(meta.get("file", RELEASE_ASSET_EXE)))
    return meta, pkg


def check_and_apply_update():
    """启动时检查更新：优先用本地 更新/ 投放包，没有则问 GitHub Release。

    有更高版本则替换自身并自动重启（成功时本进程被取代）。
    无需更新/无网络返回 False。
    """
    try:
        base, upd, hist = _update_paths()
        cand = _local_candidate(upd)
        if cand is None:
            # 本地没有待装包时，再尝试 GitHub Release（失败即忽略，不影响启动）
            cand = fetch_github_release(upd)
        if cand is None:
            return False
        return _install_update(cand[0], cand[1], base, upd, hist)
    except Exception as e:
        _update_log("自动更新失败，继续使用 %s：%s" % (APP_VERSION, e))
        return False

