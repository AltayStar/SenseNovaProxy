# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_all

try:
    _p = os.path.abspath(SPECPATH)
    _ROOT = _p if os.path.isdir(_p) else os.path.dirname(_p)
except NameError:
    _ROOT = os.getcwd()

datas = []
binaries = []
hiddenimports = ['clr']
tmp_ret = collect_all('pythonnet')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('clr_loader')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('cffi')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pycparser')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('proxy_tools')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('bottle')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

# WebView2 单 UI：托管 DLL + loader 随包解到 _MEIPASS/vendor/webview2
_WV_DIR = os.path.join(_ROOT, 'vendor', 'webview2')
if os.path.isdir(_WV_DIR):
    for _f in os.listdir(_WV_DIR):
        if _f.lower().endswith('.dll'):
            datas.append((os.path.join(_WV_DIR, _f),
                          os.path.join('vendor', 'webview2')))


a = Analysis(
    [os.path.join(_ROOT, 'trade_proxy_app.py')],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='SenseNovaProxy',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[os.path.join(_ROOT, 'assets', 'trade_proxy.ico')],
)
