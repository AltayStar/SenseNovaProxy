# -*- coding: utf-8 -*-
"""管理控制台层（console）。

在 127.0.0.1 上提供管理面板 HTML 与一组 /__xxx 管理端点，负责界面与后端之间
唯一的通信面。PANEL 是单页应用的全部前端代码（HTML+CSS+JS），设计令牌
由 ui_theme 注入，管理端随机令牌由本模块生成并校验。
"""
import ctypes
import json
import os
import threading
import urllib.parse

import ui_theme

from sn_config import *          # noqa: F401,F403
import sn_config as cfg          # noqa: F401
from sn_proxy import *           # noqa: F401,F403  启停/连接性测试由代理层提供

PANEL = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Trade Proxy</title>
<link id="favicon" rel="icon" href="data:image/svg+xml,">
<style>
__THEME_CSS__
body.dark .bar,body.dark .box,body.dark button{background:var(--card);color:var(--txt)}
body.dark .box input,body.dark .box select,body.dark pre{background:#1d2434;color:var(--txt)}
/* 自绘下拉的深色态：浮层与按钮跟随卡片色，不能沿用浅色白底 */
body.dark .csel-btn{background:#1d2434;color:var(--txt)}
body.dark .csel-btn[aria-expanded="true"]{background:#232b3d;box-shadow:0 0 0 3px rgba(91,111,237,.26)}
body.dark .csel-pop{background:var(--card);border-color:#3a4663;box-shadow:0 14px 36px rgba(0,0,0,.45)}
body.dark .csel-opt{color:var(--txt)}
body.dark .csel-opt:hover,body.dark .csel-opt[aria-selected="true"]{background:var(--brand-soft);color:var(--brand-ink)}
body.dark .stat{background:var(--brand-soft);color:var(--brand-ink)}
/* 端口胶囊不再做深浅色差异化：与模型/接口胶囊共用 .pill 品牌色，
   避免浅色主题下出现灰底灰字、与其它胶囊视觉割裂。 */
body.dark .url{background:#2a3247;border-color:#3a4663;color:var(--brand-ink)}
body.dark .badge.off{background:#333c52;color:#aeb7cc}
body.dark .logcard{background:var(--card)}
body.dark .hint,body.dark .foot{color:var(--muted)}
*{box-sizing:border-box}
html,body{height:100%;margin:0;overflow:hidden}
body{background:var(--bg);color:var(--txt);font-family:system-ui,-apple-system,"Segoe UI",sans-serif;font-size:1rem;line-height:1.6}
.wrap{max-width:1120px;margin:0 auto;padding:26px 20px;height:100vh;display:flex;flex-direction:column;overflow:hidden}
header{display:flex;align-items:center;gap:12px;margin-bottom:16px;flex-wrap:wrap;flex:0 0 auto}
h1{font-size:1.5rem;margin:0;font-weight:700}
.stat{font-size:12px;padding:4px 12px;border-radius:999px;background:var(--brand-soft);color:var(--brand-ink);font-weight:600}
.appicon{width:30px;height:30px;display:inline-flex;align-items:center;flex:none}
.appicon svg{display:block}
.console{margin-left:auto;font-size:12px;color:var(--muted)}
.bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;background:#fff;border:1px solid var(--line);border-radius:14px;padding:14px 16px;margin-bottom:16px;flex:0 0 auto}
button{font:inherit;font-size:.93rem;padding:8px 14px;border-radius:9px;border:1px solid var(--line);background:#fff;color:var(--txt);cursor:pointer;transition:.15s}
button:hover{border-color:var(--brand);color:var(--brand)}
button.primary{background:var(--brand);border-color:var(--brand);color:#fff}
button.primary:hover{background:var(--brand);color:#fff;filter:brightness(.92)}
button.danger{color:var(--warn)}
button.danger:hover{border-color:var(--warn)}
.bar label{margin-left:auto;font-size:12px;color:#586079;display:flex;align-items:center;gap:6px;cursor:pointer}
/* 主体左右分栏：左=单列配置列表，右=等高日志面板（选中联动，无需下拉） */
.main{display:grid;grid-template-columns:minmax(300px,.92fr) minmax(0,1.08fr);gap:16px;flex:1 1 auto;min-height:0}
.list{display:grid;grid-template-columns:minmax(0,1fr);gap:14px;min-height:0;overflow-y:auto;scrollbar-width:none;-ms-overflow-style:none;align-content:start}
.list::-webkit-scrollbar{width:0;height:0;display:none}
.item{position:relative;background:var(--card);border:1px solid var(--line);border-radius:var(--r-card,14px);padding:12px 16px;box-shadow:0 2px 10px rgba(30,40,90,.04);min-height:var(--card-h,116px);cursor:pointer}
.item.on{background:var(--running-card);border-color:var(--brand)}
.item.sel{border-color:var(--brand);background:var(--sel-card);box-shadow:0 0 0 3px rgba(91,111,237,.18)}
.item .r1{font-size:15px;font-weight:600;padding-right:78px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item .r2{display:flex;align-items:center;gap:8px;margin-top:8px;flex-wrap:wrap;padding-right:78px}
.item .pill{font-family:inherit;font-size:11px;color:var(--brand-ink);background:var(--brand-soft);border-radius:var(--r-pill,6px);padding:3px 9px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.item .r3{display:flex;gap:7px;margin-top:10px;flex-wrap:wrap;padding-right:78px}
.item .r3 button{padding:5px 10px;font-size:12px}
.item .toggle{position:absolute;right:14px;top:50%;transform:translateY(-50%);width:66px;padding:7px 0;font-size:12px;border:0;border-radius:var(--r-btn,9px);color:#fff;cursor:pointer}
.item .toggle.on{background:var(--warn)}
.item .toggle.off{background:var(--brand)}
.item .toggle:hover{filter:brightness(.92)}
.logbar{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.logbar #logScope{font-size:12px;color:var(--scope-fg)}
.linkbtn{background:none;border:1px solid #e3e6ef;border-radius:var(--r-link,8px);padding:3px 10px;font-size:12px;color:var(--brand);cursor:pointer}
.linkbtn:hover{background:rgba(91,111,237,.08)}
.tabs{display:flex;gap:6px;border-bottom:1px solid var(--line);margin-bottom:14px;flex:0 0 auto}
.tabs button{border:0;border-bottom:2px solid transparent;border-radius:0;background:none;color:var(--muted);padding:8px 14px}
.tabs button.active{color:var(--brand);border-bottom-color:var(--brand)}
.tabpane{flex:1 1 auto;min-height:0;overflow-y:auto}
.tabpane.hidden{display:none}
.logcard{margin-top:0;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;display:flex;flex-direction:column;min-height:0;flex:1 1 auto}
.logcard h2{font-size:14px;margin:0 0 12px;display:flex;align-items:center;gap:10px;flex:0 0 auto}
.logcard .logbar{flex:0 0 auto}
pre{margin:0;flex:1 1 auto;min-height:120px;overflow-y:auto;overflow-x:hidden;background:var(--log-bg);border:1px solid var(--line);border-radius:10px;padding:12px 14px;font-family:inherit;font-size:.86rem;line-height:1.7;color:var(--txt);white-space:pre;word-break:normal}
.foot{color:var(--muted);font-size:11px;margin-top:14px;text-align:center;line-height:1.9;flex:0 0 auto}
.foot .disclaimer{display:inline-block;max-width:760px;opacity:.85}
.modal{position:fixed;inset:0;background:rgba(28,34,54,.38);display:flex;align-items:center;justify-content:center;padding:20px;z-index:9}
.modal.hidden{display:none}
/* 固定尺寸：切换 外观/常规 时对话框不再被内容撑大，超出由 pane 内部滚动 */
.box{background:#fff;border-radius:16px;padding:24px;width:min(760px,100%);height:min(660px,88vh);display:flex;flex-direction:column;overflow:hidden;box-shadow:0 18px 50px rgba(20,30,70,.22)}
.box h2{margin:0 0 16px;font-size:17px;flex:0 0 auto}
/* form 是 overflow:auto 的可滚动容器，Chromium 会把它当作可聚焦区域并绘制
   focus ring（2px 近黑，非 CSS 定义、computed 读不到）。这里显式关闭。 */
.box form{flex:1 1 auto;min-height:0;overflow-y:auto;outline:none}
.box>.hint{flex:0 0 auto}
.box h3{margin:18px 0 10px;font-size:13px;color:#4453b8;border-top:1px solid var(--line);padding-top:14px}
.box .row{display:flex;align-items:center;gap:10px;margin-bottom:9px}
.box label{width:150px;flex:none;text-align:right;font-size:12px;color:#586079}
.box button.apply{padding:3px 8px;font-size:11px;flex:none}
.box input,.box select{flex:1;min-width:0;padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-family:inherit;font-size:12px;background:#fcfdff}
.box input:focus,.box select:focus{outline:none;border-color:var(--brand);background:#fff}
/* ---------------------------------------------------------------- 自绘下拉
   原生 <select> 的弹出列表由浏览器/系统绘制：灰白底、系统灰高亮条、黑三角箭头，
   CSS 改不动（option:hover 的高亮由 UA 绘制）。故保留原生 select 作唯一数据载体
   （value/name/form/change 语义全不变），视觉层另画按钮 + 浮层，完全走设计令牌。 */
.csel{position:relative;flex:1;min-width:0}
/* 原生 select 退居为不可见的无障碍节点：仍可被 .value / form.elements / change 使用 */
.csel-native{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none;clip-path:inset(50%)}
.csel-btn{width:100%;display:flex;align-items:center;gap:8px;padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-family:inherit;font-size:12px;color:var(--txt);background:#fcfdff;text-align:left;cursor:pointer;transition:border-color .15s,box-shadow .15s}
.csel-btn:hover{border-color:var(--brand)}
.csel-btn[aria-expanded="true"]{border-color:var(--brand);background:#fff;box-shadow:0 0 0 3px rgba(91,111,237,.14)}
.csel-val{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.csel-arrow{flex:none;width:13px;height:13px;color:var(--muted);transition:transform .16s}
.csel-btn[aria-expanded="true"] .csel-arrow{transform:rotate(180deg);color:var(--brand)}
/* 浮层用 fixed 定位，避免被 .box 的 overflow:hidden 裁切；随包裹节点一起销毁 */
.csel-pop{position:fixed;z-index:80;background:#fff;border:1px solid var(--line);border-radius:11px;box-shadow:0 14px 36px rgba(24,32,68,.18);padding:5px;max-height:248px;overflow-y:auto}
.csel-opt{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:7px 10px;border-radius:7px;font-size:12px;color:var(--txt);cursor:pointer;white-space:nowrap}
.csel-opt:hover{background:var(--brand-soft);color:var(--brand-ink)}
.csel-opt[aria-selected="true"]{background:var(--brand-soft);color:var(--brand-ink);font-weight:600}
.csel-opt[aria-selected="true"]::after{content:"";flex:none;width:11px;height:6px;margin-bottom:3px;border-left:2px solid var(--brand);border-bottom:2px solid var(--brand);transform:rotate(-45deg)}
.box .btns{display:flex;justify-content:flex-end;gap:8px;margin-top:18px;flex:0 0 auto}
.box .def{flex:none;width:96px;font-family:inherit;font-size:11px;color:#9aa1b3;word-break:break-all}
.box h3{margin:18px 0 10px;font-size:13px;color:var(--brand-ink);border-top:1px solid var(--line);padding-top:14px}
.hint{font-size:11px;color:var(--muted);margin-top:8px;line-height:1.8}
/* 窄窗口回退为上下堆叠，避免左右两栏被挤到不可用 */
@media(max-width:900px){.main{grid-template-columns:minmax(0,1fr);grid-template-rows:minmax(180px,1fr) minmax(220px,1fr);overflow-y:auto}.list,.logcard{min-height:0}}
</style></head><body>
<div class="wrap">
  <header><span class="appicon" id="appIcon"></span><h1 id="appName">Trade Proxy</h1><span class="stat" id="stat">读取中…</span><span class="console" id="console"></span></header>
  <div class="bar">
    <button class="primary" id="add">+ 添加配置</button>
    <button id="startAll">启动全部</button>
    <button id="openSettings">设置</button>
  </div>
  <div class="main">
    <div class="list" id="list"></div>
    <section class="logcard"><h2>运行日志（不记录密钥）</h2><div class="logbar"><span id="logScope">全部配置</span><button type="button" id="logAll" class="linkbtn">返回全部</button></div><pre id="log"></pre></section>
  </div>
  <div class="foot"><span class="disclaimer">免责说明：本软件仅供个人本地测试与学习使用，使用者须遵守所在地法律法规及相关服务条款，因不当使用造成的任何后果由使用者自行承担。</span><br><span id="buildinfo"></span></div>
</div>
<div class="modal hidden" id="modal"><div class="box">
  <h2 id="mtitle">添加配置</h2>
  <form id="form"><input type="hidden" name="id">
    <div class="row"><label>配置名称</label><input name="name" required></div>
    <div class="row"><label>端口</label><input name="port" type="number" required></div>
    <div class="row"><label>接口类型</label><select name="endpoint_type" id="eptype">
      <option value="chat">对话 /v1/chat/completions</option>
      <option value="generations">文生图 /v1/images/generations</option>
      <option value="edits">图片编辑 /v1/images/edits</option>
    </select></div>
    <div class="row"><label>上游地址</label><input name="upstream" required></div>
    <div class="row"><label>模型</label><input name="model" list="modellist" required><datalist id="modellist"></datalist></div>
    <div class="row"><label>API Key</label><input name="api_key" type="password" autocomplete="off" placeholder="留空则沿用已保存的密钥"></div>
    <div class="hint" id="keyHint" style="display:none"></div>
    <div class="row"><label>超时(秒)</label><input name="timeout" type="number" value="30"></div>
    <div class="row"><label>重试预算(秒)</label><input name="retry_timeout" type="number" value="30"></div>
    <h3>本地限流（按配置生效，保护上游配额）</h3>
    <div class="row"><label>窗口上限(次)</label><input name="rate_capacity" type="number" min="1" max="10000" value="12"></div>
    <div class="row"><label>窗口时长(秒)</label><input name="rate_window" type="number" min="1" max="3600" value="60"></div>
    <div class="hint">窗口内超出上限的请求会在本地排队等待（最长等一个窗口），不会直接报错；上游返回 429 时再按「重试预算」继续重试。</div>
    <h3>连接性测试设置（手动触发，一次真实请求会消耗积分）</h3>
    <div class="row"><label>测试 prompt</label><input name="test_prompt"></div>
    <div class="row" id="rowImage"><label>测试图片地址</label><input name="test_image_url" placeholder="仅图片编辑必填：公网 URL 或 data:image/...;base64,..."></div>
    <div class="row"><label>附加参数 JSON</label><input name="test_options" placeholder='例如 {"size":"1024x1024","watermark":false}'></div>
    <div class="hint">上游地址是完整端点 URL（非 Base URL）。接口类型切换会自动填入文档给出的端点与模型候选。图片接口的 prompt / images / size / watermark 等参数属请求体，由调用方提供；此处仅用于构造测试请求。</div>
    <div class="btns"><button type="button" id="cancel">取消</button><button class="primary" type="submit">保存配置</button></div>
  </form>
</div></div>
<div class="modal hidden" id="settingsModal"><div class="box">
  <h2>设置</h2>
  <div class="tabs">
    <button type="button" class="active" data-tab="tabA">外观</button>
    <button type="button" data-tab="tabG">常规</button>
  </div>
  <div class="tabpane" id="tabA"><div id="appearanceFields"></div></div>
  <div class="tabpane hidden" id="tabG">
    <div class="row"><label>控制台端口</label><input id="consolePort" type="number" min="1024" max="65535" value="8790">
      <button type="button" class="apply" id="consolePortSave">保存</button></div>
    <div class="hint" id="consolePortHint">修改后重启程序生效，端口被占用时自动顺延。</div>
    <div class="hint">API Key 以 Windows DPAPI 加密保存在本机 profiles.json（范围：当前用户）。加密文件复制到其他电脑或其他用户账户后需重新填写。</div>
  </div>
  <div class="btns"><button type="button" id="settingsClose">关闭</button></div>
</div></div>
<script>
var cache=[],EP={},lastState={},refreshTimer=null,curInterval=0,viewVersion=0,viewCaps={};
function mixHex(hex,withHex,ratio){
  function p(h){return [parseInt(h.slice(1,3),16),parseInt(h.slice(3,5),16),parseInt(h.slice(5,7),16)];}
  var a=p(hex),b=p(withHex),o=a.map(function(v,i){return Math.round(v*(1-ratio)+b[i]*ratio);});
  return '#'+o.map(function(v){return ('0'+v.toString(16)).slice(-2);}).join('').toUpperCase();
}
function iconSvg(style,color){
  var c=color||'#5B6FED';
  var head='<svg viewBox="0 0 32 32" width="30" height="30" xmlns="http://www.w3.org/2000/svg">';
  if(style==='minimal')return head+'<rect x="2" y="2" width="28" height="28" rx="8" fill="'+c+'"/><path d="M9 16h14M18 11l5 5-5 5" stroke="#fff" stroke-width="2.4" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  if(style==='mono')return head+'<rect x="2" y="2" width="28" height="28" rx="8" fill="#3b4256"/><path d="M8 12h14M17 8l5 4-5 4M24 20H10M15 16l-5 4 5 4" stroke="#fff" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  return head+'<rect x="2" y="2" width="28" height="28" rx="8" fill="'+c+'"/><path d="M7 12h13M16 8l4 4-4 4M25 20H12M16 16l-4 4 4 4" stroke="#fff" stroke-width="2.1" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>';
}
const MGR='__MANAGER_TOKEN__';
function applyAppearance(s){
  var st=s.settings||{},name=st.app_name||'Trade Proxy';
  document.title=name;
  document.getElementById('appName').textContent=name;
  var dark=st.theme==='dark'||(st.theme==='system'&&window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches);
  document.body.classList.toggle('dark',!!dark);
  var c=st.accent_color||'#5B6FED',root=document.documentElement;
  root.style.setProperty('--brand',c);
  root.style.setProperty('--brand-soft',mixHex(c,'#FFFFFF',.88));
  root.style.setProperty('--brand-ink',mixHex(c,'#1B2030',.25));
  root.style.fontSize=(14*Number(st.font_scale||100)/100)+'px';
  var svg=iconSvg(st.icon_style||'default',c);
  document.getElementById('appIcon').innerHTML=svg;
  document.getElementById('favicon').href='data:image/svg+xml,'+encodeURIComponent(svg);
}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
async function api(path,obj){try{return await (await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-TradeProxy-Manager':MGR},body:JSON.stringify(obj||{})})).json();}catch(e){return {ok:false,error:String(e)};}}
function syncEp(){
  var t=document.getElementById('eptype').value,e=EP[t]||EP.chat,f=document.getElementById('form');
  var ri=document.getElementById('rowImage');if(ri)ri.style.display=(t==='edits'?'':'none');
  f.elements['upstream'].value=e.url;
  document.getElementById('modellist').innerHTML=(e.models||[]).map(function(m){return '<option value="'+esc(m)+'">';}).join('');
  var cur=f.elements['model'].value;
  if(!cur||(e.models||[]).indexOf(cur)<0)f.elements['model'].value=(e.models||[])[0]||'';
}
function render(s){
  lastState=s;EP=s.endpoints||EP;
  var iv=Math.max(300,Math.min(60000,Number(s.refresh_interval_ms)||1500));
  if(iv!==curInterval){curInterval=iv;if(refreshTimer)clearInterval(refreshTimer);refreshTimer=setInterval(refresh,iv);}
  applyAppearance(s);
  // 视图数据全部来自后端 build_view() 契约；两端不再各自复刻日志范围/选中态逻辑
  var view=s.view||null;
  if(!view){document.getElementById('list').innerHTML='<div class="item">视图契约不可用，请升级程序</div>';return;}
  viewVersion=view.view_version||0;cache=view.cards||[];
  // 功能基线严格以契约为准：后端声明没有的能力，前端一律不渲染入口
  viewCaps=view.capabilities||{};
  var sa=document.getElementById('startAll');if(sa)sa.style.display=viewCaps.start_all?'':'none';
  var ak=document.querySelector('#form [name="api_key"]');
  if(ak)ak.type=viewCaps.password_mask?'password':'text';
  document.getElementById('buildinfo').textContent=view.build_version||'';
  var st=view.stat||{};
  document.getElementById('stat').textContent='运行中 '+(st.running||0)+' / 共 '+(st.total||0);
  document.getElementById('console').textContent='控制台端口:'+view.console_port;
  // 选中态回落由契约决定（配置被删除时后端会把 selected_id 置空）
  selProfile=view.selected_id||null;
  document.getElementById('list').innerHTML=cache.map(function(p){
    var acts=(p.actions||[]).map(function(a){
      return '<button type="button" data-act="'+esc(a.act)+'" data-id="'+esc(p.id)+'">'+esc(a.label)+'</button>';
    }).join('');
    return '<div class="item '+(p.running?'on':'')+' '+(p.selected?'sel':'')+'" data-id="'+esc(p.id)+'">'+
      '<div class="r1">'+esc(p.name)+'</div>'+
      '<div class="r2"><span class="pill">'+esc(p.model||'未设置模型')+'</span>'+
        '<span class="pill">'+esc(p.endpoint_short||p.endpoint_label)+'</span>'+
        '<span class="pill port">端口 :'+p.port+'</span></div>'+
      '<div class="r3">'+acts+'</div>'+
      '<button type="button" class="toggle '+(p.running?'on':'off')+'" data-act="'+esc(p.toggle_act)+'" data-id="'+esc(p.id)+'">'+esc(p.toggle_label)+'</button>'+
    '</div>';
  }).join('')||'<div class="item">还没有配置，点「+ 添加配置」新建一套。</div>';
  document.getElementById('logScope').textContent=view.log_scope||'全部配置';
  document.getElementById('logAll').style.display=view.selected_id?'inline-block':'none';
  var pre=document.getElementById('log');if(pre){pre.textContent=(view.log_lines||[]).join('\n');pre.scrollTop=pre.scrollHeight;}
  var cp=document.getElementById('consolePort');if(cp&&document.activeElement!==cp)cp.value=view.console_port||8790;
}
async function refresh(){try{render(await (await fetch('/__state?sel='+encodeURIComponent(selProfile||''),{headers:{'X-TradeProxy-Manager':MGR}})).json());}catch(e){}}
// 编辑表单需要完整配置（api_key / upstream / test_* 等），这些字段不下发到
// 视图契约里，必须从原始 profiles 取；cache 只用于渲染卡片。
function byId(id){var ps=(lastState&&lastState.profiles)||[];for(var i=0;i<ps.length;i++)if(ps[i].id===id)return ps[i];return null;}
async function note(msg){await api('/__log',{message:msg});refresh();}
function openForm(p){
  var f=document.getElementById('form');f.reset();
  document.getElementById('mtitle').textContent=p?'编辑配置':'添加配置';
  var d=lastState.settings||{};
  var src=p||{name:'新中转',port:d.default_port||8787,endpoint_type:d.default_endpoint_type||'chat',upstream:'',model:'',api_key:'',timeout:d.default_timeout||30,retry_timeout:30,rate_capacity:12,rate_window:60,test_prompt:d.default_test_prompt||'你好',test_image_url:'',test_options:'{}'};
  for(var k in src){if(f.elements[k]&&k!=='endpoint_type')f.elements[k].value=src[k];}
  // 明文密钥不下发到界面：编辑态一律留空，靠 placeholder 告知"已保存 / 需重填"
  var ak=f.elements['api_key'],kh=document.getElementById('keyHint');
  ak.value='';
  if(p&&p.has_key){ak.placeholder='已保存 '+p.key_hint+'，留空则不修改';kh.style.display='none';}
  else if(p&&p.key_state==='bad'){ak.placeholder='原密钥无法解密，请重新填写';kh.textContent='该密钥来自其他电脑或用户账户，已无法解密，请重新填写。';kh.style.display='';}
  else{ak.placeholder=p?'留空则不修改':'粘贴你的 API Key';kh.style.display='none';}
  f.elements['endpoint_type'].value=src.endpoint_type||'chat';
  if(!p){syncEp();}else{document.getElementById('modellist').innerHTML=((EP[src.endpoint_type]||{}).models||[]).map(function(m){return '<option value="'+esc(m)+'">';}).join('');}
  // 程序性给原生 select 赋值不会触发 change，自绘按钮文字必须手动同步
  enhanceSelects(document.getElementById('form'));
  cselSync(document.getElementById('eptype'));
  document.getElementById('modal').classList.remove('hidden');
}
function closeForm(){document.getElementById('modal').classList.add('hidden');}
var selProfile=null;
document.getElementById('eptype').onchange=syncEp;
document.getElementById('logAll').onclick=function(){selProfile=null;refresh();};
document.getElementById('list').addEventListener('click',async function(e){
  var t=e.target;
  if(t.tagName==='BUTTON'&&t.dataset.act){
    var id=t.dataset.id,act=t.dataset.act,p=byId(id);
    if(act==='start'||act==='toggle-start')await api('/__start',{ids:[id]});
    else if(act==='stop'||act==='toggle-stop')await api('/__stop',{ids:[id]});
    else if(act==='edit'){openForm(p);return;}
    else if(act==='test'){t.disabled=true;t.textContent='测试中…';await api('/__test',{id:id});t.disabled=false;t.textContent='测试连接';refresh();return;}
    else if(act==='copy'){try{await navigator.clipboard.writeText(p.url);await note('已复制接口地址：'+p.url);}catch(err){await note('复制失败，请手动复制：'+p.url);}return;}
    else if(act==='del'){await api('/__delete',{id:id});}
    refresh(); return;
  }
  // 点卡片正文 → 选中该配置；再点一次取消。视图由后端按 ui_intent 现算
  var el=t; while(el&&el!==document.getElementById('list')&&!(el.classList&&el.classList.contains('item')))el=el.parentNode;
  if(el&&el.dataset&&el.dataset.id){selProfile=(selProfile===el.dataset.id?null:el.dataset.id);refresh();}
});
// 枚举值只改显示文字；option 的 value 仍是后端英文 key，落盘契约不变
var OPT_LABEL={
  icon_style:{default:'标准',minimal:'简约',mono:'单色'},
  theme:{light:'浅色',dark:'深色',system:'跟随系统'}
};
function optLabel(k,o){return (OPT_LABEL[k]&&OPT_LABEL[k][o])||o;}
// ---------------------------------------------------------------- 自绘下拉
// 原生 <select> 的弹出层是浏览器绘制，无法使用设计令牌（灰白底、系统灰高亮、黑三角）。
// 这里做「包装式自绘」：原生 select 保留在 DOM 内作为唯一数据载体，
// value / form.elements / change 事件 / 表单提交语义全部不变，仅视觉由 .csel 承担。
var CSEL_CHEVRON='<svg class="csel-arrow" viewBox="0 0 16 16" fill="none" aria-hidden="true">'+
  '<path d="M4 6.5L8 10.5L12 6.5" stroke="currentColor" stroke-width="1.6" '+
  'stroke-linecap="round" stroke-linejoin="round"/></svg>';
function cselSync(sel){
  var wrap=sel.parentNode,btn=wrap&&wrap.querySelector('.csel-btn');
  if(!btn)return;
  var o=sel.options[sel.selectedIndex];
  btn.querySelector('.csel-val').textContent=o?o.textContent:'';
  var pop=wrap.querySelector('.csel-pop');
  if(pop)Array.prototype.forEach.call(pop.children,function(c){
    c.setAttribute('aria-selected',(+c.dataset.i===sel.selectedIndex)?'true':'false');
  });
}
function closeAllCsel(){
  document.querySelectorAll('.csel-pop').forEach(function(p){p.classList.add('hidden');});
  document.querySelectorAll('.csel-btn[aria-expanded="true"]').forEach(function(b){
    b.setAttribute('aria-expanded','false');
  });
}
function cselClose(sel){
  var wrap=sel.parentNode;
  if(!wrap)return;
  var pop=wrap.querySelector('.csel-pop'),btn=wrap.querySelector('.csel-btn');
  if(pop)pop.classList.add('hidden');
  if(btn)btn.setAttribute('aria-expanded','false');
}
function cselToggle(sel){
  var wrap=sel.parentNode,pop=wrap.querySelector('.csel-pop'),btn=wrap.querySelector('.csel-btn');
  if(!pop.classList.contains('hidden')){cselClose(sel);return;}
  closeAllCsel();
  // fixed 定位：浮层贴着按钮下沿，宽度与按钮对齐，避免被 .box 的 overflow 裁切
  var r=btn.getBoundingClientRect();
  pop.style.left=Math.round(r.left)+'px';
  pop.style.top=Math.round(r.bottom+4)+'px';
  pop.style.width=Math.round(r.width)+'px';
  pop.classList.remove('hidden');
  btn.setAttribute('aria-expanded','true');
}
function enhanceSelect(sel){
  if(!sel||sel.dataset.csel)return;
  sel.dataset.csel='1';
  sel.classList.add('csel-native');
  var wrap=document.createElement('div');wrap.className='csel';
  var btn=document.createElement('button');
  btn.type='button';btn.className='csel-btn';
  btn.setAttribute('aria-haspopup','listbox');btn.setAttribute('aria-expanded','false');
  btn.innerHTML='<span class="csel-val"></span>'+CSEL_CHEVRON;
  var pop=document.createElement('div');
  pop.className='csel-pop hidden';pop.setAttribute('role','listbox');
  pop.innerHTML=Array.prototype.map.call(sel.options,function(o,i){
    return '<div class="csel-opt" role="option" data-i="'+i+'">'+esc(o.textContent)+'</div>';
  }).join('');
  wrap.appendChild(btn);wrap.appendChild(pop);
  sel.parentNode.insertBefore(wrap,sel);
  wrap.appendChild(sel);  // 原生节点移入包裹层，仍可被 form.elements / querySelector 取到
  cselSync(sel);
  btn.addEventListener('click',function(e){e.stopPropagation();cselToggle(sel);});
  pop.addEventListener('click',function(e){
    var o=e.target.closest('.csel-opt');
    if(!o)return;
    e.stopPropagation();
    var i=+o.dataset.i;
    if(sel.selectedIndex!==i){
      sel.selectedIndex=i;
      // 派发原生 change，保持既有监听（如接口类型联动 syncEp）无需改动
      sel.dispatchEvent(new Event('change',{bubbles:true}));
    }
    cselSync(sel);cselClose(sel);
  });
}
function enhanceSelects(root){
  (root||document).querySelectorAll('select:not([data-csel])').forEach(enhanceSelect);
}
document.addEventListener('click',closeAllCsel);
document.addEventListener('keydown',function(e){if(e.key==='Escape')closeAllCsel();});
window.addEventListener('resize',closeAllCsel);
// 页面或面板滚动会让 fixed 浮层错位，滚动即关闭；浮层自身滚动除外
document.addEventListener('scroll',function(e){
  if(e.target&&e.target.classList&&e.target.classList.contains('csel-pop'))return;
  closeAllCsel();
},true);
function settingRow(k,m,cur){
  var v=cur[k],inp;
  if(m.type==='enum')inp='<select data-k="'+k+'">'+m.options.map(function(o){return '<option value="'+esc(o)+'" '+(o===v?'selected':'')+'>'+esc(optLabel(k,o))+'</option>';}).join('')+'</select>';
  else if(m.type==='color')inp='<input data-k="'+k+'" type="color" value="'+esc(v)+'">';
  else if(m.type==='int')inp='<input data-k="'+k+'" type="number" min="'+m.min+'" max="'+m.max+'" value="'+esc(v)+'">';
  else inp='<input data-k="'+k+'" value="'+esc(v)+'">';
  return '<div class="row"><label title="'+esc(m.label||k)+'">'+esc(m.label||k)+'</label>'+inp+
    '<button type="button" class="apply" data-key="'+k+'">应用</button><span class="def">默认 '+esc(optLabel(k,m.default))+'</span></div>';
}
// 保存位置已内化到程序：settings.json 固定、profiles 跟随，不再提供可配置项
function openSettings(){
  var s=lastState,meta=s.settings_meta||{},cur=s.settings||{},a=[];
  Object.keys(meta).forEach(function(k){a.push(settingRow(k,meta[k],cur));});
  document.getElementById('appearanceFields').innerHTML=a.join('');
  // innerHTML 重建会丢掉上一轮的包裹层，必须重新增强，否则下拉退回原生样式
  enhanceSelects(document.getElementById('appearanceFields'));
  document.getElementById('settingsModal').classList.remove('hidden');
}
document.getElementById('openSettings').onclick=function(){openSettings();};
document.getElementById('settingsClose').onclick=function(){document.getElementById('settingsModal').classList.add('hidden');};
document.querySelector('.tabs').addEventListener('click',function(e){
  var b=e.target.closest('button[data-tab]');if(!b)return;
  document.querySelectorAll('.tabs button').forEach(function(x){x.classList.toggle('active',x===b);});
  document.querySelectorAll('.tabpane').forEach(function(p){p.classList.toggle('hidden',p.id!==b.dataset.tab);});
});
document.getElementById('consolePortSave').onclick=async function(){
  var v=document.getElementById('consolePort').value;
  var r=await api('/__console_port',{port:v});
  await note(r.ok?('控制台端口已保存为 '+v+'，重启后生效'):('保存失败：'+(r.error||'未知错误')));
  refresh();
};
document.getElementById('settingsModal').addEventListener('click',async function(e){
  var t=e.target;
  if(!t.classList)return;
  if(t.classList.contains('apply')){
    var k=t.dataset.key,row=t.parentNode,input=row.querySelector('[data-k="'+k+'"]');
    if(!input)return;
    var val=input.value;
    var r=await api('/__setting_set',{key:k,value:val});
    await note(r.ok?('已单独更新 '+k+' = '+val):'设置修改被拒绝：'+((r.problems||[]).join('；')||'未知原因'));
    await refresh();openSettings();
  }
});
document.getElementById('add').onclick=function(){openForm(null);};
document.getElementById('cancel').onclick=closeForm;
document.getElementById('form').onsubmit=async function(e){
  e.preventDefault();var o={},f=e.target;
  for(var i=0;i<f.elements.length;i++){var el=f.elements[i];if(el.name)o[el.name]=el.value;}
  var r=await api('/__save',o);
  if(!r.ok){await note('配置保存失败：'+(r.error||'未知错误'));return;}
  closeForm();refresh();
};
document.getElementById('startAll').onclick=async function(){await api('/__start',{ids:cache.map(function(p){return p.id;})});refresh();};
// 首屏增强静态表单里的下拉（编辑弹窗的接口类型）；设置弹窗内的枚举在 openSettings 时增强
enhanceSelects();
refresh();
</script></body></html>"""

# 单一事实来源：CSS 变量与几何令牌从 ui_theme 注入，网页与 WinForms 共用一份数值
# 管理令牌也在此注入：Web 面板与本地 API 同源同进程共享同一随机值
PANEL = PANEL.replace("__THEME_CSS__", ui_theme.theme_css()) \
             .replace("__MANAGER_TOKEN__", MANAGER_VALUE)


class _OpenFileNameW(ctypes.Structure):
    _fields_ = [
        ("lStructSize", ctypes.c_ulong), ("hwndOwner", ctypes.c_void_p),
        ("hInstance", ctypes.c_void_p), ("lpstrFilter", ctypes.c_wchar_p),
        ("lpstrCustomFilter", ctypes.c_wchar_p), ("nMaxCustFilter", ctypes.c_ulong),
        ("nFilterIndex", ctypes.c_ulong), ("lpstrFile", ctypes.c_wchar_p),
        ("nMaxFile", ctypes.c_ulong), ("lpstrFileTitle", ctypes.c_wchar_p),
        ("nMaxFileTitle", ctypes.c_ulong), ("lpstrInitialDir", ctypes.c_wchar_p),
        ("lpstrTitle", ctypes.c_wchar_p), ("Flags", ctypes.c_ulong),
        ("nFileOffset", ctypes.c_ushort), ("nFileExtension", ctypes.c_ushort),
        ("lpstrDefExt", ctypes.c_wchar_p), ("lCustData", ctypes.c_void_p),
        ("lpfnHook", ctypes.c_void_p), ("lpTemplateName", ctypes.c_wchar_p),
        ("pvReserved", ctypes.c_void_p), ("dwReserved", ctypes.c_ulong),
        ("FlagsEx", ctypes.c_ulong),
    ]


try:
    _comdlg32 = ctypes.windll.comdlg32
    _comdlg32.GetSaveFileNameW.argtypes = [ctypes.POINTER(_OpenFileNameW)]
    _comdlg32.GetSaveFileNameW.restype = ctypes.c_int
    PICK_FILE_AVAILABLE = ctypes.sizeof(_OpenFileNameW) > 100
except Exception:
    _comdlg32 = None
    PICK_FILE_AVAILABLE = False

# 能力探测结果回写到 config 的统一开关表，state() 才能如实上报
cfg.FEATURES["pick_file"] = PICK_FILE_AVAILABLE


def pick_save_file(suggested):
    """弹出原生「另存为」对话框，返回用户指定的完整文件路径。"""
    if not PICK_FILE_AVAILABLE:
        return {"ok": False, "error": "当前系统不支持原生文件选择对话框，请在输入框填写完整 .json 文件路径"}
    try:
        name = os.path.basename(suggested or "config.json")
        buf = ctypes.create_unicode_buffer(1024)
        buf.value = name
        filter_buf = ctypes.create_unicode_buffer("JSON 文件 (*.json)\0*.json\0所有文件 (*.*)\0*.*\0\0")
        ofn = _OpenFileNameW()
        ofn.lStructSize = ctypes.sizeof(_OpenFileNameW)
        try:
            ofn.hwndOwner = ctypes.windll.user32.FindWindowW(None, APP.get("app_name", "Trade Proxy"))
        except Exception:
            ofn.hwndOwner = None
        ofn.lpstrFilter = ctypes.cast(filter_buf, ctypes.c_wchar_p)
        ofn.lpstrFile = ctypes.cast(buf, ctypes.c_wchar_p)
        ofn.nMaxFile = 1024
        ofn.lpstrInitialDir = data_root()
        ofn.lpstrTitle = "选择保存目标文件"
        ofn.lpstrDefExt = "json"
        ofn.Flags = 0x00000002 | 0x00000008 | 0x00000800 | 0x00080000
        ok = _comdlg32.GetSaveFileNameW(ctypes.byref(ofn))
        path = buf.value if ok else ""
        return {"ok": True, "path": path}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


# ---------------------------------------------------------------- 控制台
class ConsoleHandler(HTTPBase):
    def _is_manager(self):
        return self.headers.get(MANAGER_HEADER) == MANAGER_VALUE

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1024 * 1024:          # 管理端点只需很小的 JSON，防止内存被打满
            raise ValueError("请求体过大（上限 1 MiB）")
        return self.rfile.read(n) if n > 0 else b"{}"

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/__panel"):
            self._send(200, "text/html; charset=utf-8", PANEL.encode("utf-8"))
        elif path == "/__state":
            if not self._is_manager():
                self._json(403, {"error": {"message": "forbidden"}})
                return
            s = state()
            # ui_intent 由各端通过 query 传入（后端不持有 UI 状态）；
            # 原有字段全部保留，只追加 view，旧版前端不受影响。
            try:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                sel = (q.get("sel") or [""])[0]
            except Exception:
                sel = ""
            s["view"] = build_view(s, {"sel_id": sel or None})
            self._json(200, s)
        elif path == "/health":
            self._json(200, {"ok": True, "service": "sensenova-proxy-console"})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        # 统一异常兜底：任何端点出现未预期异常都返回结构化错误，不直接断连
        try:
            return self._do_post_impl()
        except Exception as e:
            log("[app] 控制台请求处理失败：%s" % e)
            try:
                self._json(500, {"ok": False, "error": str(e)})
            except Exception:
                pass

    def _do_post_impl(self):
        global SETTINGS
        path = self.path.split("?")[0]
        # 写端点一律校验来源标记，放在读取请求体之前，避免无标记请求消耗资源
        if path.startswith("/__") and not self._is_manager():
            self._json(403, {"ok": False, "error": "管理端点需要本机界面标记"})
            return
        try:
            data = json.loads(self._body().decode("utf-8") or "{}")
        except Exception as e:
            if "请求体过大" in str(e):
                # 先尽力排空请求体再回 413，否则客户端可能只收到连接被中止
                try:
                    left = min(int(self.headers.get("Content-Length") or 0),
                               4 * 1024 * 1024)
                    while left > 0:
                        chunk = self.rfile.read(min(65536, left))
                        if not chunk:
                            break
                        left -= len(chunk)
                except Exception:
                    pass
                self._json(413, {"ok": False, "error": str(e)})
            else:
                self._json(400, {"ok": False, "error": str(e)})
            return
        if path == "/__save":
            try:
                self._json(200, {"ok": True, "id": save_profile(data)})
            except Exception as e:
                log("[app] 配置保存失败：%s" % e)
                self._json(400, {"ok": False, "error": str(e)})
            return
        if path == "/__delete":
            try:
                delete_profile(str(data.get("id") or ""))
                self._json(200, {"ok": True})
            except Exception as e:
                self._json(400, {"ok": False, "error": str(e)})
            return
        if path == "/__start":
            self._json(200, {"ok": True, "results": start_profiles(list(data.get("ids") or []))})
            return
        if path == "/__stop":
            self._json(200, {"ok": True, "results": stop_profiles(list(data.get("ids") or []))})
            return
        if path == "/__test":
            pid = str(data.get("id") or "")
            res = run_connection_test(pid)
            p = find_profile(pid)
            tag = p["name"] if p else "未知配置"
            verdict = res.get("verdict")
            state_text = ("成功" if verdict == "success" else
                          ("未发送请求" if verdict == "blocked" else "未通过"))
            kv = "  ".join("%s=%s" % (k, v)
                          for k, v in (res.get("details") or {}).items()
                          if v is not None and v != "")
            log("连接性测试%s：%s%s" %
                (state_text, res.get("message", ""),
                 ("（" + kv + "）") if kv else ""), profile=tag)
            self._json(200, res)
            return
        if path == "/__log":
            msg = str(data.get("message") or "").strip()
            if msg:
                log("[界面] " + msg[:500])
            self._json(200, {"ok": True})
            return
        if path == "/__setting_set":
            key = str(data.get("key") or "")
            res = update_setting(key, data.get("value"))
            if res["ok"]:
                log("[设置] 已单独更新 %s = %s（其它设置保持不变）" % (key, res["value"]))
            else:
                for p in res["problems"]:
                    log("[设置] " + p)
                log("[设置] 本次修改未生效，程序继续运行")
            self._json(200, res)
            return
        if path == "/__pick_file":
            res = pick_save_file(str(data.get("suggested") or "config.json"))
            if res.get("path"):
                log("[位置] 已手动选择本地文件：%s" % res["path"])
            else:
                log("[位置] 文件选择已取消或不可用（%s）" % res.get("error", "未选择"))
            self._json(200, res)
            return
        if path == "/__location_default":
            key = str(data.get("key") or "")
            res = clear_location_override(key)
            for p in res["problems"]:
                log("[位置] " + p)
            self._json(200, res)
            return
        if path == "/__console_port":
            # 网页端「常规」页桥接：WinForms 直接调 write_console_port，
            # 网页端不能写本地文件，这里复用同一校验逻辑。
            try:
                v = int(str(data.get("port") or "").strip())
                write_console_port(v)
                log("[设置] 控制台端口已保存为 %d，重启后生效" % v)
                self._json(200, {"ok": True, "port": v})
            except Exception as e:
                self._json(200, {"ok": False, "error": str(e)})
            return
        if path == "/__settings_save":
            res = update_runtime_settings(data, reset=False)
            for p in res["problems"]:
                log("[设置] " + p)
            if res["ok"]:
                log("[设置] 批量设置已保存")
            else:
                log("[设置] 批量保存未生效，程序继续运行")
            self._json(200, res)
            return
        if path == "/__settings_reset":
            res = reset_settings()
            if res["ok"]:
                log("[设置] 已恢复全部默认外观设置")
            else:
                for p in res["problems"]:
                    log("[设置] " + p)
            self._json(200, res)
            return
        if path == "/__auto":
            # 自动恢复已永久禁用：忽略请求值，始终回写 False
            with STATE_LOCK:
                SETTINGS["auto_restore"] = False
                save_store()
            log("[app] 自动恢复已禁用：配置只能手动启动")
            self._json(200, {"ok": True, "enabled": False})
            return
        if path == "/__exit":
            self._json(200, {"ok": True})
            log("[app] 正在退出，停止所有中转")
            stop_all()
            threading.Timer(0.4, lambda: os._exit(0)).start()
            return
        self._json(404, {"error": {"message": "not found"}})


def start_console(preferred=8790, tries=20):
    for port in range(preferred, preferred + tries):
        try:
            return Server(("127.0.0.1", port), ConsoleHandler), port
        except OSError:
            continue
    raise RuntimeError("控制台端口 %d-%d 均被占用" % (preferred, preferred + tries - 1))

