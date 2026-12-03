# -*- coding: utf-8 -*-
"""从源码 PANEL 生成静态 UI 预览并做硬验证（零第三方依赖）。

用系统 Edge 的 headless CLI（--screenshot / --dump-dom）替代 playwright，
避免依赖会话环境里时有时无的 Python 包。验证项：
  1. 左右分栏 + 日志等高；
  2. 深色态 .r2 整行不得有背景（原深色框 bug）；
  3. 深色态端口胶囊与模型/接口胶囊同款；
  4. 设置对话框切 外观/常规 两个 tab，.box 尺寸完全一致；
  5. 保存位置页整页移除：无 tabL / 无 locationFields / 无保存位置输入框，
     外观页 5 项设置，且 PANEL 不含任何位置配置 UI。

URL hash：默认=dark 主界面，#light=浅色，#settings=打开设置并切到保存位置，
#check=执行自检并把结果写进 <pre id="selftest"> 供 --dump-dom 读回。
"""
import io
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(r"D:\迅雷下载\Workbuddy\SenseNovaProxy\源码")
OUTDIR = Path(r"D:\迅雷下载\Workbuddy\SenseNovaProxy\界面对比")
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
sys.path.insert(0, str(SRC))
import ui_theme  # noqa: E402

text = io.open(SRC / "trade_proxy_app.py", encoding="utf-8").read()
m = re.search(r'PANEL = r"""(.*?)"""', text, re.S)
if not m:
    raise SystemExit("未能从源码提取 PANEL")
panel = (m.group(1)
         .replace("__THEME_CSS__", ui_theme.theme_css())
         .replace("__MANAGER_TOKEN__", "0" * 32))

MOCK = r"""
var mockActions=[{act:'test',label:'测试连接'},{act:'edit',label:'编辑'},
                 {act:'copy',label:'复制地址'},{act:'del',label:'删除'}];
function mkCard(id,name,port,model,ep,sel){return {id:id,name:name,port:port,model:model,
  endpoint_type:'chat',endpoint_label:'对话',endpoint_short:ep,running:false,selected:sel,
  toggle_act:'start',toggle_label:'启动',actions:mockActions,url:'http://127.0.0.1:'+port};}
var mockView={view_version:1,
  cards:[mkCard('p1','GLM-5.3',8791,'glm-5.3','对话 chat',true),
         mkCard('p2','SenseNova 中转',8787,'sensenova-6.8-flash-lite','对话 chat',false),
         mkCard('p3','文生图测试',8792,'sensenova-image','文生图 generations',false)],
  log_scope:'正在查看：GLM-5.3',
  log_lines:['12:01 [GLM-5.3] 已启动','12:02 [GLM-5.3] 成功','12:03 [GLM-5.3] 停止'],
  selected_id:'p1',stat:{running:0,total:3},console_port:8790,
  build_version:'布局预览（mock 数据）',
  capabilities:{start_all:true,password_mask:true},geometry:{}};
var mockMeta={
  app_name:{type:'text',default:'Trade Proxy',group:'appearance',label:'软件名称'},
  icon_style:{type:'enum',default:'default',group:'appearance',label:'图标样式',options:['default','minimal','mono']},
  theme:{type:'enum',default:'light',group:'appearance',label:'主题',options:['light','dark','system']},
  accent_color:{type:'color',default:'#5B6FED',group:'appearance',label:'主色'},
  font_scale:{type:'int',default:100,min:80,max:140,group:'appearance',label:'字号(%)'}};
var mockState={settings:{app_name:'Trade Proxy',icon_style:'default',theme:'dark',
  accent_color:'#5B6FED',font_scale:100},view:mockView,
  // 编辑弹窗的 syncEp 会读 EP.chat.url，补一份最小端点避免预览抛错
  endpoints:{chat:{url:'https://api.example.com/v1/chat/completions',
                   models:['glm-5.3','glm-4.5']}},
  refresh_interval_ms:60000,profiles:[],settings_meta:mockMeta,
  settings_path:'__REALDIR__settings.json',
  profiles_path:'__REALDIR__SenseNovaProxy.profiles.json',
  settings_root:'__REALDIR__'};
render(mockState);
function setPreviewTheme(t){mockState.settings.theme=t;render(mockState);}
(function(){
  var h=location.hash;
  if(h==='#light'){setPreviewTheme('light');return;}
  if(h==='#settings'){
    openSettings();
    return;
  }
  // 展开第一个自绘下拉，用于截图核对浮层样式（浅色，对应用户实际场景）
  if(h==='#drop'){
    setPreviewTheme('light');
    openSettings();
    var db=document.querySelector('#appearanceFields .csel-btn');
    if(db)db.click();
    return;
  }
  // 编辑弹窗的「接口类型」同样必须是自绘下拉（否则两处下拉样式不一致）
  if(h==='#form'){
    setPreviewTheme('light');
    openForm(null);
    var eb=document.querySelector('#eptype');
    if(eb){var ew=eb.closest('.csel');if(ew)ew.querySelector('.csel-btn').click();}
    return;
  }
  if(h!=='#check')return;
  var out=[],g=function(s){var e=document.querySelector(s);return e?e.getBoundingClientRect():null;};
  var cs=function(s){return getComputedStyle(document.querySelector(s));};
  var li=g('.list'),lg=g('.logcard');
  out.push('r2bg='+cs('.item .r2').backgroundColor);
  // 胶囊一致性必须深浅两个主题分别验证：深色曾用独立覆盖规则掩盖了浅色差异
  // 注意：'|' 是采样协议的字段分隔符，值内部两个样式之间只能用 '~' 连接
  function pillSnap(tag){
    var a=cs('.item .pill:not(.port)'),b=cs('.item .pill.port');
    out.push(tag+'_pillbg='+a.backgroundColor+'~'+b.backgroundColor);
    out.push(tag+'_pillfg='+a.color+'~'+b.color);
    out.push(tag+'_pillradius='+a.borderRadius+'~'+b.borderRadius);
    out.push(tag+'_pillpad='+a.padding+'~'+b.padding);
    out.push(tag+'_pillfs='+a.fontSize+'~'+b.fontSize);
  }
  pillSnap('d');
  setPreviewTheme('light');
  pillSnap('l');
  setPreviewTheme('dark');
  li=g('.list');lg=g('.logcard');  // render 会重建 DOM，旧引用已失效，必须重取
  out.push('list='+[li.x,li.y,li.width,li.height].map(Math.round).join(','));
  out.push('logcard='+[lg.x,lg.y,lg.width,lg.height].map(Math.round).join(','));
  openSettings();
  ['tabA','tabG'].forEach(function(t){
    document.querySelector('.tabs button[data-tab="'+t+'"]').click();
    var r=g('#settingsModal .box');
    out.push('box_'+t+'='+Math.round(r.width)+'x'+Math.round(r.height));
  });
  document.querySelector('.tabs button[data-tab="tabA"]').click();
  var tabs=document.querySelectorAll('#settingsModal .tabs button');
  out.push('tabcount='+tabs.length);
  out.push('tabtext='+Array.prototype.map.call(tabs,function(e){return e.textContent;}).join(','));
  out.push('no_tabL='+(document.getElementById('tabL')?0:1));
  out.push('no_locationFields='+(document.getElementById('locationFields')?0:1));
  out.push('no_locrow='+(document.querySelector('.locrow')?0:1));
  out.push('no_save_label='+(Array.prototype.some.call(
    document.querySelectorAll('#settingsModal label'),function(e){return e.textContent==='保存位置';})?0:1));
  out.push('appearance_rows='+document.querySelectorAll('#appearanceFields .row').length);
  var tp=document.getElementById('tabA');
  out.push('tabA_scroll='+tp.scrollHeight);
  out.push('tabA_client='+tp.clientHeight);
  var box=document.querySelector('#settingsModal .box');
  var hint=document.querySelector('#settingsModal .box > .hint');
  out.push('boxh='+(box?Math.round(box.getBoundingClientRect().height):'-'));
  out.push('no_bottom_hint='+(hint?0:1));
  // 枚举显示文字必须为中文，option 的 value 仍为后端英文 key
  var opts=document.querySelectorAll('#appearanceFields option');
  out.push('optlabels='+Array.prototype.map.call(opts,function(e){return e.textContent;}).join(','));
  out.push('optvalues='+Array.prototype.map.call(opts,function(e){return e.value;}).join(','));
  var defs=document.querySelectorAll('#appearanceFields .def');
  out.push('deftexts='+Array.prototype.map.call(defs,function(e){return e.textContent;}).join(','));
  var lbls=document.querySelectorAll('#appearanceFields label');
  out.push('labeltitles='+Array.prototype.map.call(lbls,function(e){return e.getAttribute('title')||'';}).join(','));
  // 自绘下拉：原生 select 必须退居不可见数据载体，视觉层由 .csel 浮层承担
  out.push('csel_count='+document.querySelectorAll('#appearanceFields .csel').length);
  var nat=document.querySelector('#appearanceFields select');
  var ncs=nat?getComputedStyle(nat):null;
  out.push('csel_native_hidden='+((ncs&&ncs.opacity==='0'&&ncs.position==='absolute')?1:0));
  var cb=document.querySelector('#appearanceFields .csel-btn');
  if(cb){
    cb.click();
    var pop=document.querySelector('#appearanceFields .csel-pop');
    var opened=pop&&!pop.classList.contains('hidden');
    out.push('csel_open='+(opened?1:0));
    if(opened){
      var ps=getComputedStyle(pop);
      out.push('csel_opts='+pop.querySelectorAll('.csel-opt').length);
      out.push('csel_popbg='+ps.backgroundColor);
      out.push('csel_popradius='+ps.borderRadius);
      out.push('csel_popshadow='+(ps.boxShadow==='none'?0:1));
      var sp=pop.querySelector('.csel-opt[aria-selected="true"]');
      out.push('csel_selbg='+(sp?getComputedStyle(sp).backgroundColor:'none'));
      out.push('csel_selfg='+(sp?getComputedStyle(sp).color:'none'));
      var r1=cb.getBoundingClientRect(),r2=pop.getBoundingClientRect();
      out.push('csel_align='+((Math.abs(r2.left-r1.left)<1.5
                &&Math.abs(r2.width-r1.width)<1.5)?1:0));
      out.push('csel_below='+((r2.top>=r1.bottom-0.5)?1:0));
      // 选第 2 项：原生 select 的 value 必须同步，数据契约不能因自绘而改变
      var want=nat.options[1].value;
      pop.querySelectorAll('.csel-opt')[1].click();
      out.push('csel_pick='+nat.value+'~'+want);
      out.push('csel_closed='+(document.querySelector('#appearanceFields .csel-pop')
                .classList.contains('hidden')?1:0));
      out.push('csel_btnlabel='+document.querySelector('#appearanceFields .csel-val')
                .textContent+'~'+nat.options[1].textContent);
    }
  }
  var pre=document.createElement('pre');pre.id='selftest';
  pre.textContent='@@'+out.join('|')+'@@';
  document.body.appendChild(pre);
})();
"""

# 预览改用真实 程序/ 目录路径，不再显示 D:\demo 这类 mock 假路径
PROG = Path(r"D:\迅雷下载\Workbuddy\SenseNovaProxy\程序")
realdir_js = str(PROG).replace("\\", "\\\\") + "\\\\"
MOCK = MOCK.replace("__REALDIR__", realdir_js)

needle = "refresh();\n</script></body></html>"
if needle not in panel:
    raise SystemExit("未找到末尾 refresh() 锚点，预览注入失败")
panel = panel.replace(needle, MOCK + "\n</script></body></html>")
out = OUTDIR / "网页布局预览.html"
out.write_text(panel, encoding="utf-8")
print("预览文件:", out)

profile = tempfile.mkdtemp(prefix="sn_edge_check_")
base = [EDGE, "--headless", "--disable-gpu", "--no-sandbox",
        "--user-data-dir=" + profile, "--window-size=1180,860"]


def edge(extra, timeout=60):
    return subprocess.run(base + extra, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=timeout)


def shot(frag, name):
    p = OUTDIR / name
    r = edge(["--virtual-time-budget=2500", "--screenshot=" + str(p),
              out.as_uri() + frag])
    print("  截图 %s  exit=%s  exists=%s" % (name, r.returncode, p.is_file()))
    return p.is_file() and p.stat().st_size > 1000


try:
    shots_ok = (shot("", "web_layout_dark.png")
                and shot("#light", "web_layout_light.png")
                and shot("#settings", "settings_appearance.png")
                and shot("#drop", "settings_dropdown.png")
                and shot("#form", "editor_dropdown.png"))

    r = edge(["--virtual-time-budget=3000", "--dump-dom", out.as_uri() + "#check"])
    dom = (r.stdout or b"").decode("utf-8", "replace")
    # 只取 <pre id="selftest"> 的内容：--dump-dom 会把 <script> 里的
    # '@@'+...+'@@' 字面量也输出，宽泛正则会误匹配到脚本源码。
    mm = re.search(r'<pre id="selftest">@@(.*?)@@</pre>', dom, re.S)
    if not mm:
        print("自检结果读取失败（dump-dom 未返回 <pre id=selftest>）")
        print("dom 长度:", len(dom), "exit:", r.returncode)
        sys.exit(1)
    items = dict(x.split("=", 1) for x in mm.group(1).split("|") if "=" in x)
    if not items:
        print("自检结果为空，判定一律不通过")
        sys.exit(1)
    print("\n== 自检量测 ==")
    for k in sorted(items):
        print("  %-12s %s" % (k, items[k]))

    listv = [int(v) for v in items.get("list", "0,0,0,0").split(",")]
    logv = [int(v) for v in items.get("logcard", "0,0,0,0").split(",")]
    pane_ok = (listv[0] < logv[0] and abs(listv[1] - logv[1]) <= 4
               and abs(listv[3] - logv[3]) <= 4)
    r2_ok = items.get("r2bg") in ("rgba(0, 0, 0, 0)", "transparent")
    # 端口胶囊必须与模型/接口胶囊逐项同款：底色、文字色、圆角、内距、字号；
    # 深浅两个主题都要成立（历史 bug：深色有专属覆盖规则，掩盖了浅色的灰底灰字）
    def _same_pair(key):
        raw = items.get(key) or ""
        if "~" not in raw:
            return False
        a, b = raw.split("~", 1)
        return bool(a.strip()) and a == b

    pill_ok = all(_same_pair("%s_%s" % (tag, prop))
                  for tag in ("d", "l")
                  for prop in ("pillbg", "pillfg", "pillradius", "pillpad", "pillfs"))
    boxes = [items.get("box_" + t) for t in ("tabA", "tabG")]
    fixed_ok = len(set(boxes)) == 1 and all(boxes)
    page_removed_ok = (items.get("no_tabL") == "1"
                       and items.get("no_locationFields") == "1"
                       and items.get("no_locrow") == "1"
                       and items.get("no_save_label") == "1")
    tabs_ok = (items.get("tabcount") == "2"
               and items.get("tabtext") == "外观,常规")
    appearance_ok = items.get("appearance_rows") == "5"
    fits_ok = (int(items.get("tabA_scroll", "9999"))
               <= int(items.get("tabA_client", "0")))
    hint_removed_ok = items.get("no_bottom_hint") == "1"
    labels = items.get("optlabels", "").split(",")
    values = items.get("optvalues", "").split(",")
    defs = items.get("deftexts", "")
    # 枚举显示必须全中文（无 default/minimal/mono/light/dark/system 残留）
    en_ok = (all(not any(w in x for w in
                         ("default", "minimal", "mono", "light", "dark", "system"))
                 for x in labels + defs.split(","))
             and "标准" in labels and "跟随系统" in labels)
    # option 的 value 仍为英文 key，保证落盘契约不变
    contract_ok = all(w in values for w in
                      ("default", "minimal", "mono", "light", "dark", "system"))
    # label 悬浮提示不得再暴露内部英文 key
    titles = items.get("labeltitles", "")
    title_ok = (titles and not any(w in titles for w in
                ("app_name", "icon_style", "theme", "accent_color", "font_scale")))

    def pair_eq(key):
        raw = items.get(key) or ""
        if "~" not in raw:
            return False
        a, b = raw.split("~", 1)
        return bool(a.strip()) and a == b

    # 自绘下拉：原生 select 不可见、浮层用设计令牌、选值后原生 value 同步
    csel_ok = (items.get("csel_count") == "2"
               and items.get("csel_native_hidden") == "1"
               and items.get("csel_open") == "1"
               and items.get("csel_opts") == "3"
               and items.get("csel_popshadow") == "1"
               and items.get("csel_align") == "1"
               and items.get("csel_below") == "1"
               and items.get("csel_closed") == "1")
    # 浮层与选中项必须走品牌色令牌，而不是系统灰白；
    # 主色被派生覆盖，故与胶囊品牌底（--brand-soft 实际渲染值）比对，而非硬编码色值。
    # 此时 #check 已切回深色主题，故取 d_pillbg。
    brand_soft = (items.get("d_pillbg") or "").split("~")[0]
    csel_theme_ok = (items.get("csel_popradius") not in (None, "", "0px")
                     and bool(brand_soft)
                     and items.get("csel_selbg") == brand_soft)
    # 选中后原生 select.value 与按钮文字必须同步（数据契约不因自绘改变）
    csel_contract_ok = (pair_eq("csel_pick") and pair_eq("csel_btnlabel")
                        and items.get("csel_pick", "").split("~")[0] == "minimal")

    # form 是可滚动容器，Chromium 会为其绘制 focus ring（2px 近黑，computed 读不到）。
    # 这类 UA 绘制用样式查询抓不到，只能锁源码里的显式 outline:none 防回归。
    form_rule = re.search(r"\.box form\{([^}]*)\}", panel.split("</style>")[0])
    form_outline_ok = bool(form_rule) and "outline:none" in form_rule.group(1)

    print("\n== 判定 ==")
    for name, ok in (("左右分栏 + 日志等高", pane_ok),
                     ("深色 .r2 无背景（深色框已消除）", r2_ok),
                     ("端口与模型胶囊深浅色均同款", pill_ok),
                     ("设置两 tab 尺寸一致", fixed_ok),
                     ("保存位置页整页移除", page_removed_ok),
                     ("仅 外观/常规 两个 tab", tabs_ok),
                     ("外观页 5 项设置", appearance_ok),
                     ("外观页一屏可见", fits_ok),
                     ("底部说明已删除", hint_removed_ok),
                     ("枚举显示为中文", en_ok),
                     ("枚举 value 保持英文 key（契约不变）", contract_ok),
                     ("label 悬浮提示为中文", bool(title_ok)),
                     ("下拉为自绘浮层且对齐按钮", csel_ok),
                     ("浮层使用品牌色而非系统灰", csel_theme_ok),
                     ("选值后原生 value 同步", csel_contract_ok),
                     ("编辑弹窗表单无 UA 焦点黑框", form_outline_ok),
                     ("截图产出", shots_ok)):
        print("  %-32s %s" % (name, "PASS" if ok else "FAIL"))
    all_ok = all((pane_ok, r2_ok, pill_ok, fixed_ok,
                  page_removed_ok, tabs_ok, appearance_ok,
                  fits_ok, hint_removed_ok, en_ok, contract_ok,
                  bool(title_ok), csel_ok, csel_theme_ok,
                  csel_contract_ok, form_outline_ok, shots_ok))
    print("\n总计: %s" % ("全部通过" if all_ok else "存在失败"))
    sys.exit(0 if all_ok else 1)
finally:
    shutil.rmtree(profile, ignore_errors=True)
