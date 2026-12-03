# -*- coding: utf-8 -*-
"""共用设计令牌 + 视图契约回归测试（V11.40）。

目标：功能/布局以 WinForms 为准、风格以网页为准、业务逻辑只算一次。
覆盖：
1. 令牌 LIGHT/DARK 键一致、CSS 变量与 Python 取值一致；
2. PANEL 已注入令牌，且不再含第二份硬编码 :root；
3. WinForms 不再硬编码 Color.FromArgb(0x..)；
4. build_view 无状态、字段完整、选中态回落、运行中禁编辑、单键启停；
5. 能力基线严格对齐 WinForms（无批量勾选/退出等）；
6. /__state 携带 view 且原字段向后兼容；
7. 两端不再各自复刻视图计算。
"""
import io
import os
import re

import trade_proxy_app as app
import ui_theme

def _text():
    """分层后源码分散在多个模块，静态契约检查需拼接全部文件。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parts = []
    for name in ("sn_config.py", "sn_proxy.py", "sn_console.py", "sn_updater.py", "sn_ui.py", "trade_proxy_app.py"):
        parts.append(io.open(os.path.join(root, name),
                             encoding="utf-8").read())
    return "\n".join(parts)


def _state(profiles=None, logs=None):
    return {"profiles": profiles if profiles is not None else [],
            "logs": logs or [], "console_port": 8790,
            "build": {"version": "V11.40"},
            "endpoints": {}, "settings": {}, "settings_meta": {},
            "file_locations": [], "refresh_interval_ms": 1500}


def _pf(pid, name, running=False):
    return {"id": pid, "name": name, "port": 8791, "model": "m",
            "endpoint_type": "chat", "endpoint_label": "对话",
            "timeout": 30, "url": "http://127.0.0.1:8791/v1/chat/completions",
            "running": running, "own_logs": ["own-" + name]}


def test_theme_keys_aligned():
    assert set(ui_theme.LIGHT) == set(ui_theme.DARK)
    assert set(ui_theme.LIGHT) == set(ui_theme.REQUIRED_KEYS)
    for key in ui_theme.LIGHT:
        assert re.match(r"^#[0-9a-fA-F]{6}$", ui_theme.hex_color(key))
        assert re.match(r"^#[0-9a-fA-F]{6}$", ui_theme.hex_color(key, dark=True))
        assert len(ui_theme.rgb(key)) == 3
        assert all(0 <= v <= 255 for v in ui_theme.rgb(key))


def test_theme_css_matches_python():
    css = ui_theme.theme_css()
    assert ":root{" in css and "body.dark{" in css
    assert "--brand:#5B6FED;" in css
    assert "--r-card:%dpx" % ui_theme.RADIUS_CARD in css
    # Python 侧取到的 RGB 必须与 CSS 里的 hex 完全一致
    h = ui_theme.hex_color("brand").lstrip("#")
    assert ui_theme.rgb("brand") == (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def test_panel_injected_and_single_source():
    assert "__THEME_CSS__" not in app.PANEL
    assert "--brand:#5B6FED" in app.PANEL
    # PANEL 里不得再出现第二份 :root 变量声明（注入的那一份除外）
    assert app.PANEL.count(":root{") == 2  # theme_css: css_block 的 :root + geometry 的 :root
    assert app.PANEL.count("body.dark{") == 1


def test_single_ui_uses_theme_tokens():
    """GDI 退役后取色唯一来源是 ui_theme 注入 PANEL 的 CSS 变量。"""
    text = _text()
    assert "Color.FromArgb(0x" not in text, "仍有硬编码色值"
    assert "import ui_theme" in text
    assert "ui_theme.theme_css()" in text, "PANEL 未注入设计令牌"
    assert "body.dark" in text, "深色主题令牌未注入网页"


def test_build_view_stateless_and_complete():
    s = _state([_pf("a", "甲"), _pf("b", "乙", running=True)], ["sys"])
    v1 = app.build_view(s, {"sel_id": "a"})
    v2 = app.build_view(s, {"sel_id": None})
    assert app.build_view(s, {"sel_id": "a"}) == v1, "build_view 必须无状态可复现"
    assert v1["view_version"] == app.VIEW_VERSION
    assert v1["selected_id"] == "a" and v2["selected_id"] is None
    assert v1["log_scope"] == "正在查看：甲" and v1["log_lines"] == ["own-甲"]
    assert v2["log_scope"] == "全部配置" and v2["log_lines"] == ["sys"]
    assert v1["stat"] == {"running": 1, "total": 2}
    assert set(("cards", "log_scope", "log_lines", "selected_id", "stat",
                "console_port", "build_version", "capabilities", "geometry")) <= set(v1)
    # 输入 state 不得被修改
    assert s["profiles"][0]["name"] == "甲" and "selected" not in s["profiles"][0]


def test_deleted_selection_falls_back():
    s = _state([_pf("a", "甲")], ["sys"])
    v = app.build_view(s, {"sel_id": "gone"})
    assert v["selected_id"] is None
    assert v["log_scope"] == "全部配置" and v["log_lines"] == ["sys"]


def test_cards_align_winforms():
    s = _state([_pf("a", "甲"), _pf("b", "乙", running=True)])
    cards = app.build_view(s)["cards"]
    stopped, running = cards[0], cards[1]
    assert stopped["toggle_act"] == "start" and stopped["toggle_label"] == "启动"
    assert running["toggle_act"] == "stop" and running["toggle_label"] == "停止"
    # 运行中禁止编辑（WinForms 守卫）
    assert "edit" not in [a["act"] for a in running["actions"]]
    assert "edit" in [a["act"] for a in stopped["actions"]]
    # 卡片不显示完整 URL / timeout 由 capabilities 声明，但字段仍供复制/编辑使用
    assert stopped["url"].startswith("http://")
    assert stopped["endpoint_short"] == "对话 chat"
    assert all(c["selected"] is False for c in cards)


def test_capabilities_strictly_winforms():
    cap = app.VIEW_CAPABILITIES
    for key in ("multi_select", "batch_start", "batch_stop", "exit_button",
                "auto_restore", "url_display", "timeout_display", "run_badge",
                "edit_when_running", "native_dialog", "tray"):
        assert cap[key] is False, "能力 %s 不该在网页端出现" % key
    assert cap["start_all"] is True and cap["password_mask"] is True


def test_state_endpoint_carries_view():
    text = _text()
    assert 's["view"] = build_view(s, {"sel_id": sel or None})' in text
    assert "urllib.parse.parse_qs" in text
    # 原字段保留（向后兼容）
    assert '"profiles": items, "logs": lines' in text


def test_no_duplicated_view_logic():
    text = _text()
    # 网页端不得再自行查找 pf / 计算 own_logs
    assert "pf.own_logs" not in text
    assert "var lines=pf?" not in text
    # 单 UI 收敛后渲染层只有 PANEL：宿主不得再复刻任何视图/GDI 逻辑
    region = text[text.index("def run_native_ui():"):
                  text.index("def run_native_ui_host():")]
    for token in ("pick_log_lines(", "build_view(", "apply_theme(", "build_card("):
        assert token not in region, "单 UI 宿主仍残留视图复刻: %s" % token
    assert "WebView2" in region, "单 UI 宿主未使用 WebView2"


def test_web_two_pane_layout_and_feature_parity():
    """网页端为左右分栏（左单列配置列表 / 右等高日志），功能基线仍对齐 WinForms。

    布局不再与 WinForms 的「两列卡片 + 底部日志横条」一致：这是按「选中联动」
    草图做的产品决策，只改网页渲染层。本用例守护新的布局契约，并继续守护
    「网页不出现 WinForms 没有的功能入口」这条既有基线。
    """
    text = _text()
    for token in (".main{display:grid;grid-template-columns:minmax(300px,.92fr)",
                  ".list{display:grid;grid-template-columns:minmax(0,1fr)",
                  ".logcard{margin-top:0;", "flex:1 1 auto",
                  "@media(max-width:900px)", '<div class="main">',
                  'class="toggle ', ".tabs button.active",
                  'id="consolePort"', 'name="api_key" type="password"'):
        assert token in text, "缺少网页布局/功能基线要素: %s" % token
    # 旧的「两列卡片 + 卡片下方日志横条」不得回归
    assert "grid-template-columns:repeat(2,minmax(0,1fr))" not in text, \
        "网页端又回到两列卡片网格"
    assert ".logcard{margin-top:16px;" not in text, "日志区又回到卡片下方横条"
    # 结构：.main 必须同时包住配置列表与日志面板
    region = text[text.index('<div class="main">'):text.index('<div class="foot">')]
    assert 'id="list"' in region and 'class="logcard"' in region, \
        "左右两栏没有被 .main 包住"
    for removed in ('id="startSel"', 'id="stopSel"', 'id="exit"',
                    'id="auto"', 'id="settingsReset"', "selected=new Set()"):
        assert removed not in text, "网页端仍存在 WinForms 没有的功能: %s" % removed
    assert 'path == "/__console_port"' in text


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
    print("RESULT = PASS (%d tests)" % len(fns))
