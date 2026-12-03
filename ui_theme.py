# -*- coding: utf-8 -*-
"""UI 设计令牌：网页 CSS 与 WinForms GDI 的唯一配色/圆角来源。

设计约束（V11.40）：
  - 系统下限 Win10 / Windows Server 2012，不能依赖 WebView2。
  - 功能与布局以 WinForms 为准，视觉风格以网页为准。
  - 因此渲染层仍是两套（HTML+CSS / GDI），但所有颜色、圆角数值只在这里定义一次。

用法：
  - 网页端：PANEL 里的 __THEME_CSS__ 占位符由 css_block() 注入。
  - WinForms：Color.FromArgb(*rgb("brand"))。
  - 修改任何配色只需改本文件，两端同时生效。
"""
import re

# 浅色主题（当前默认，WinForms 主界面使用的就是这一套）
LIGHT = {
    "bg": "#f6f7fb",
    "card": "#ffffff",
    "line": "#e6e9f2",
    "txt": "#232838",
    "muted": "#7c8398",
    "sub": "#586079",
    "brand": "#5B6FED",
    "brand-soft": "#e9edff",
    "brand-ink": "#4453b8",
    "brand-d": "#4a5cd8",
    "ok": "#168c50",
    "warn": "#c84646",
    "hover": "#eef1f8",
    "hover-r": "#fbe9e9",
    "log-bg": "#fbfcff",
    "list-bg": "#f6f7fb",
    "running-card": "#f3f6ff",
    "badge-off-bg": "#f1f2f6",
    "badge-off-fg": "#8a90a2",
    "badge-on-bg": "#e6f6ed",
    "input-bg": "#eef1fd",
    "menu-hover": "#d6dffb",
    "menu-down": "#c9d4f8",
    "scope-fg": "#6b7280",
    "sel-glow": "#cfd8fb",
    "sel-card": "#eef1fd",
}

# 深色主题：网页端已支持；WinForms 实时套用留待第二阶段，
# 令牌先集中在此，避免以后再出现第二份硬编码。
DARK = {
    "bg": "#191e2d",
    "card": "#242b3d",
    "line": "#39435c",
    "txt": "#eef1fa",
    "muted": "#9aa4bd",
    "sub": "#9aa4bd",
    "brand": "#5B6FED",
    "brand-soft": "#333d59",
    "brand-ink": "#c9d3ff",
    "brand-d": "#4a5cd8",
    "ok": "#4ade80",
    "warn": "#f87171",
    "hover": "#2a3247",
    "hover-r": "#3a2630",
    "log-bg": "#1d2434",
    "list-bg": "#191e2d",
    "running-card": "#2a3247",
    "badge-off-bg": "#333c52",
    "badge-off-fg": "#aeb7cc",
    "badge-on-bg": "#1d3a2a",
    "input-bg": "#333d59",
    "menu-hover": "#3a4663",
    "menu-down": "#445278",
    "scope-fg": "#9aa4bd",
    "sel-glow": "#5b6fed",
    "sel-card": "#333d59",
}

# 几何令牌：CSS px 与 WinForms 圆角半径共用同一数值
RADIUS_CARD = 14
RADIUS_BAR = 14
RADIUS_BUTTON = 9
RADIUS_LINK = 8
RADIUS_PILL = 6
CARD_HEIGHT = 116          # WinForms 卡片高度，网页端按三行布局对齐
LOG_PANEL_HEIGHT = 220     # WinForms 底部日志区高度

_HEX = re.compile(r"^#([0-9a-fA-F]{6})$")


def rgb(name, dark=False):
    """返回 (r, g, b) 整数三元组，供 System.Drawing.Color.FromArgb 使用。"""
    value = (DARK if dark else LIGHT).get(name)
    if value is None:
        raise KeyError("未知设计令牌: %s" % name)
    m = _HEX.match(value)
    if not m:
        raise ValueError("令牌 %s 不是 #RRGGBB: %r" % (name, value))
    h = m.group(1)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def hex_color(name, dark=False):
    """返回 #RRGGBB 字符串。"""
    value = (DARK if dark else LIGHT).get(name)
    if value is None:
        raise KeyError("未知设计令牌: %s" % name)
    return value


def _decl(mapping):
    return "".join("--%s:%s;" % (k, v) for k, v in mapping.items())


def css_block():
    """生成注入 PANEL <style> 顶部的 :root 与 body.dark 两行。

    只产出「变量声明」；依赖变量的选择器级覆盖规则仍留在 PANEL 里，
    这样 CSS 结构不被拆散，改动面最小。
    """
    return ":root{%s}\nbody.dark{%s}" % (_decl(LIGHT), _decl(DARK))


def geometry_css():
    """生成几何令牌对应的 CSS 变量，供卡片/按钮圆角引用。"""
    return ":root{--r-card:%dpx;--r-bar:%dpx;--r-btn:%dpx;--r-link:%dpx;--r-pill:%dpx;--card-h:%dpx;--log-h:%dpx}" % (
        RADIUS_CARD, RADIUS_BAR, RADIUS_BUTTON, RADIUS_LINK,
        RADIUS_PILL, CARD_HEIGHT, LOG_PANEL_HEIGHT)


def theme_css():
    return css_block() + "\n" + geometry_css()


# 网页端 CSS 里引用到的变量名必须全部在 LIGHT/DARK 中定义，
# 否则浏览器拿到 undefined 变量会静默回退，测试用此集合做一致性校验。
REQUIRED_KEYS = tuple(LIGHT.keys())
