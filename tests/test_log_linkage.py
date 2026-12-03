# -*- coding: utf-8 -*-
"""「选中联动」回归测试（V11.38）。

覆盖：
1. pick_log_lines：未选中 / 选中 / 选中项被删 / 空状态 / 空独立日志 / 返回副本；
2. 源码静态断言：WinForms 端下拉框已彻底移除、选中联动要素齐备；
3. 源码静态断言：Web 端选中联动要素仍齐备，且两端都支持「再点一次取消」。
"""
import io
import os
import re

import trade_proxy_app as app

SRC = None  # 分层后源码分散在多个模块，_text() 负责拼接


def _text():
    """拼接全部模块源码；静态契约要跨模块检查。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parts = []
    for name in ("sn_config.py", "sn_proxy.py", "sn_console.py",
                 "sn_updater.py", "sn_ui.py", "trade_proxy_app.py"):
        parts.append(io.open(os.path.join(root, name),
                             encoding="utf-8").read())
    return "\n".join(parts)


def _state(profiles, logs):
    return {"profiles": profiles, "logs": logs}


def _pf(pid, name, own):
    return {"id": pid, "name": name, "own_logs": own}


def test_no_selection_returns_global():
    s = _state([_pf("a", "A", ["own-a"]), _pf("b", "B", ["own-b"])],
               ["sys-1", "sys-2"])
    scope, lines = app.pick_log_lines(s, None)
    assert scope == "全部配置", scope
    assert lines == ["sys-1", "sys-2"], lines


def test_selected_returns_only_own_logs():
    s = _state([_pf("a", "A", ["own-a"]), _pf("b", "B", ["own-b"])],
               ["sys-1", "sys-2"])
    scope, lines = app.pick_log_lines(s, "b")
    assert scope == "正在查看：B", scope
    assert lines == ["own-b"], lines          # 不得串入全局或其它配置日志
    assert "sys-1" not in lines and "own-a" not in lines


def test_selected_but_empty_own_logs_stays_empty():
    # 配置存在但还没产生日志：必须显示空，而不是回退到全局日志
    s = _state([_pf("a", "A", [])], ["sys-1"])
    scope, lines = app.pick_log_lines(s, "a")
    assert scope == "正在查看：A", scope
    assert lines == [], lines


def test_deleted_profile_falls_back_to_global():
    s = _state([], ["sys-1"])
    scope, lines = app.pick_log_lines(s, "gone")
    assert scope == "全部配置", scope
    assert lines == ["sys-1"], lines


def test_missing_fields_are_safe():
    for s in ({}, {"profiles": None, "logs": None},
              {"profiles": [{}], "logs": []}):
        scope, lines = app.pick_log_lines(s, "x")
        assert scope in ("全部配置", "正在查看："), scope
        assert isinstance(lines, list), lines


def test_returns_copies_not_references():
    global_logs = ["sys-1"]
    own = ["own-a"]
    s = _state([_pf("a", "A", own)], global_logs)
    _, g = app.pick_log_lines(s, None)
    _, o = app.pick_log_lines(s, "a")
    g.append("polluted-g")
    o.append("polluted-o")
    assert global_logs == ["sys-1"], global_logs
    assert own == ["own-a"], own


def test_source_winforms_dropdown_removed():
    text = _text()
    # 下拉框相关的三处旧实现必须全部消失
    for dead in ("logSel", "log_sel_sig", "ComboBoxStyle.DropDownList",
                 "logSel.Items.Add"):
        assert dead not in text, "残留旧下拉框实现: %s" % dead


def test_source_single_ui_linkage_present():
    """单 UI 收敛后，选中联动只在 PANEL 与 build_view 契约里存在一份。

    旧断言守护的是 WinForms GDI 端那一份副本；GDI 退役后改为守护
    「契约仍在 + 不再有第二份 WinForms 实现」。
    """
    text = _text()
    needed = ("build_view", "返回全部", "view.log_lines", "view.selected_id",
              "'/__state?sel='+encodeURIComponent")
    for token in needed:
        assert token in text, "缺少选中联动/契约要素: %s" % token
    for dead in ("apply_log_view(view)",
                 "logScope.Text = view.get(\"log_scope\")",
                 "repaint_selection", "child.Click +=",
                 "_on_card_click(p[\"id\"])", "selProfile[0] == p[\"id\"]"):
        assert dead not in text, "GDI 退役后仍残留 WinForms 联动副本: %s" % dead


def test_source_web_linkage_intact():
    text = _text()
    needed = (".item.sel{", "id=\"logScope\"", "id=\"logAll\"",
              "p.selected?'sel':''", "view.log_lines",
              "view.selected_id", "selProfile=(selProfile===el.dataset.id?null:el.dataset.id)",
              "'/__state?sel='+encodeURIComponent")
    for token in needed:
        assert token in text, "Web 端契约消费被破坏: %s" % token
    # 两端都不得回退成下拉筛选，也不得再复刻视图逻辑
    assert "logFilter" not in text, "误引入下拉筛选"
    assert "pf.own_logs" not in text, "Web 端又复刻了日志范围逻辑"
    assert "selected=new Set()" not in text, "误恢复批量勾选（功能应严格对齐 WinForms）"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
    print("RESULT = PASS (%d tests)" % len(fns))
