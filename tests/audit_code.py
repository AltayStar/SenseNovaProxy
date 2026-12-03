# -*- coding: utf-8 -*-
"""trade_proxy_app.py 静态排查：定义清单 / 未使用符号 / 重复代码块 / 可疑逻辑"""
import ast, io, collections, os, re

P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "trade_proxy_app.py")
src = io.open(P, "r", encoding="utf-8").read()
lines = src.splitlines()
tree = ast.parse(src)

print("=" * 70)
print("文件: %s  行数: %d  字节: %d" % (P, len(lines), len(src)))
print("=" * 70)

# ---- 1) 定义清单 ----
defs = []
for node in ast.walk(tree):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        defs.append((node.lineno, node.end_lineno or node.lineno,
                     node.name, type(node).__name__))
defs.sort()
print("\n[1] 定义清单（%d 个）" % len(defs))
for ln, end, name, kind in defs:
    print("  %-5d %-4d  %-34s %s" % (ln, end, name, kind))

# ---- 2) 名称引用计数 ----
loads = collections.Counter()
stores = collections.Counter()
for node in ast.walk(tree):
    if isinstance(node, ast.Name):
        if isinstance(node.ctx, ast.Load):
            loads[node.id] += 1
        else:
            stores[node.id] += 1
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        pass

print("\n[2] 定义但从未被读取（候选死代码）")
dead = []
for ln, end, name, kind in defs:
    if loads.get(name, 0) == 0:
        dead.append(name)
        print("  L%-5d %-34s (%s)" % (ln, name, kind))
if not dead:
    print("  （无）")

# ---- 3) 顶层赋值常量，检查引用 ----
print("\n[3] 全局常量定义但零/一次引用")
top_assign = []
for node in tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name):
                top_assign.append((node.lineno, t.id, loads.get(t.id, 0)))
for ln, name, n in top_assign:
    if n <= 1:
        print("  L%-5d %-30s 读取次数=%d" % (ln, name, n))

# ---- 4) 重复代码块（>=6 行，去空行/纯注释） ----
print("\n[4] 重复代码块（>=6 行完全相同，按首次出现行聚合）")
seq = [(i + 1, l.strip()) for i, l in enumerate(lines)
       if l.strip() and not l.strip().startswith("#")]
W = 6
blocks = collections.defaultdict(list)
for i in range(len(seq) - W + 1):
    key = "\n".join(x[1] for x in seq[i:i + W])
    blocks[key].append(seq[i][0])
groups = [(v, k) for k, v in blocks.items() if len(v) >= 2]
groups.sort(key=lambda x: x[0][0])
# 贪心去重叠：只保留每个重复组的代表
shown = []
last_end = -1
for locs, key in groups:
    st = locs[0]
    if st <= last_end:
        continue
    shown.append((locs, key))
    last_end = st + W - 1
for locs, key in shown[:30]:
    print("  行 %s  共 %d 处" % (locs, len(locs)))
    for l in key.split("\n")[:3]:
        print("      | %s" % l[:100])
    if len(key.split("\n")) > 3:
        print("      | ...")
print("  重复组总数（去重叠前）: %d" % len(groups))

# ---- 5) 高频重复单行 ----
print("\n[5] 高频重复单行（>=8 次，排除语法关键字）")
skip = {"pass", "try:", "except Exception:", "else:", "return", "}", "{",
        "continue", "break", "if not", ""}
cnt = collections.Counter(l.strip() for l in lines)
for text, n in cnt.most_common(40):
    if n >= 8 and text not in skip and len(text) > 12:
        print("  %3d 次 | %s" % (n, text[:100]))

# ---- 6) 可疑逻辑统计 ----
print("\n[6] 可疑模式统计")
print("  except Exception: pass 次数 : %d" % len(re.findall(
    r"except Exception:\s*\n\s*pass", src)))
print("  bare 'except:' 次数         : %d" % len(re.findall(r"except:\s*\n", src)))
print("  os._exit 调用次数           : %d" % src.count("os._exit("))
print("  global 声明次数             : %d" % len(re.findall(r"^\s*global ", src, re.M)))
print("  MessageBox.Show 次数        : %d" % src.count("MessageBox.Show"))
print("  _post('/__save') 次数       : %d" % src.count('"/__save"'))
print("  .Click += 绑定次数          : %d" % src.count(".Click +="))

# ---- 7) 关键符号引用 ----
print("\n[7] 关键符号引用次数")
for name in ["SELECTED_IDS", "selected_ids", "ScrollNoBarTB", "ScrollNoBarFLP",
             "OFFC", "TRAY_QUIT", "_hide_sb", "_dlg_header", "_styled_input",
             "_styled_menu", "_styled_button", "_styled_label", "_sys_font",
             "dlgHead", "holder", "card_sig", "last_log_n"]:
    print("  %-20s %d" % (name, loads.get(name, 0) + stores.get(name, 0)))

print("\n" + "=" * 70)
