#!/usr/bin/env python3
"""局域网大文件互传服务（纯标准库，零依赖）。

功能:
  · 手机浏览器上传/下载，流式写盘，不限单文件大小
  · 电脑端页面自动显示二维码，手机扫码直达，不用手输 IP
  · 文件列表自动刷新（2 秒轮询），上传完立刻可见
  · 自动列出所有可用局域网地址，多网卡时按热点网段优先排序

用法:
    python fileshare.py                    # 端口 8000，存到 ./shared
    python fileshare.py 8080               # 指定端口
    python fileshare.py 8080 D:\\传输       # 指定端口和目录
    python fileshare.py --no-open          # 不自动打开浏览器
"""

import html
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import qrgen  # noqa: E402  同目录的纯 Python 二维码生成器

CHUNK = 1024 * 1024
POLL_MS = 2000
RELAY_TTL = 1800  # 临时中转模式下，超过这个秒数没人下载就自动删除
RELAY_GRACE = 120  # 下载完成后先留这么久再删，给浏览器探测/续传/重复下载留窗口

# 这些关键字出现在网卡描述里，说明是虚拟/隧道网卡，手机连不上
VIRTUAL_HINTS = (
    "vpn", "virtual", "tap-", "tap ", "tun", "svn", "oray", "bluetooth", "蓝牙",
    "vmware", "hyper-v", "virtualbox", "wsl", "loopback", "teredo", "isatap",
    "docker", "npcap", "zerotier", "tailscale", "wireguard", "hamachi", "vethernet",
    "wintun", "ppp", "sangfor", "easyconnect",
)

# ---------------------------------------------------------------- 网卡探测


def _ipconfig_raw() -> bytes:
    try:
        proc = subprocess.run(["ipconfig", "/all"], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return b""
    return proc.stdout or b""


def _decode_candidates(raw: bytes):
    """ipconfig 的中文输出可能是 UTF-8 也可能是 GBK，逐个试。"""
    for enc in ("utf-8", "gbk", "cp936", "latin-1"):
        try:
            yield raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue


def _rank(item):
    """热点/家用网段优先：192.168 > 172.16-31 > 10 > 其它。"""
    ip = item["ip"]
    parts = ip.split(".")
    try:
        second = int(parts[1])
    except (IndexError, ValueError):
        return (4, ip)
    if ip.startswith("192.168."):
        return (0, ip)
    if parts[0] == "172" and 16 <= second <= 31:
        return (1, ip)
    if parts[0] == "10":
        return (2, ip)
    return (3, ip)


def _parse_adapters(text: str, port: int):
    """从 ipconfig 文本里抽出物理网卡地址，过滤虚拟/隧道网卡。

    注意：ipconfig 的网卡标题和明细之间也有空行，不能按空行切块，
    要按「非缩进且以冒号结尾」的行识别网卡标题。
    """
    adapters = []
    cur = None

    def flush():
        if not cur:
            return
        desc = cur["desc"].strip()
        if not desc:
            return
        low = desc.lower()
        if any(h in low for h in VIRTUAL_HINTS):
            return
        for ip in cur["ips"]:
            if ip.startswith(("127.", "169.254.")):
                continue
            adapters.append({"ip": ip, "desc": desc, "url": f"http://{ip}:{port}/"})

    for raw_line in text.splitlines():
        if not raw_line.strip():
            continue
        indented = raw_line[:1] in (" ", "\t")
        line = raw_line.strip()

        if not indented and line.endswith(":"):
            flush()
            if re.search(r"(tunnel|隧道|loopback|回环|isatap|teredo|pseudo)", line, re.I):
                cur = None
            else:
                cur = {"header": line, "desc": "", "ips": []}
            continue
        if not indented:
            flush()
            cur = None
            continue
        if cur is None:
            continue

        m = re.match(r"(?:描述|Description)[\s.．]*[:：]\s*(.+)$", line, re.I)
        if m and not cur["desc"]:
            cur["desc"] = m.group(1).strip()
        m = re.match(
            r"(?:IPv4 地址|IPv4 Address)[\s.．]*[:：]\s*(\d+\.\d+\.\d+\.\d+)", line, re.I
        )
        if m:
            cur["ips"].append(m.group(1))

    flush()
    return adapters


def _default_route_metrics():
    """接口 IP -> 默认路由跃点数（越小越优先）。

    手机连的是热点，电脑此时用无线那条上外网，它的跃点数通常最小——
    所以按这个排序，二维码第一张才是手机真能扫通的那张。
    """
    metrics = {}
    try:
        proc = subprocess.run(["route", "print", "-4"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return metrics
    raw = proc.stdout or b""
    text = ""
    for enc in ("gbk", "utf-8", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[0] != "0.0.0.0" or fields[1] != "0.0.0.0":
            continue
        ip = fields[3]
        try:
            metric = int(fields[4])
        except ValueError:
            continue
        if ip not in metrics or metric < metrics[ip]:
            metrics[ip] = metric
    return metrics


def detect_addresses(port: int):
    """返回 [{ip, desc, url}, ...]，已过滤虚拟网卡并按可用性排序。"""
    raw = _ipconfig_raw()
    found = []
    if raw:
        for text in _decode_candidates(raw):
            found = _parse_adapters(text, port)
            if found:  # 用第一个能解析出结果的解码方式
                break

    seen, uniq = set(), []
    for item in found:
        if item["ip"] in seen:
            continue
        seen.add(item["ip"])
        uniq.append(item)

    if not uniq:  # 兜底：靠路由猜测出口地址
        guesses = set()
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                guesses.add(info[4][0])
        except OSError:
            pass
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            guesses.add(s.getsockname()[0])
            s.close()
        except OSError:
            pass
        for ip in guesses:
            if ip.startswith(("127.", "169.254.")):
                continue
            uniq.append({"ip": ip, "desc": "自动检测", "url": f"http://{ip}:{port}/"})

    metrics = _default_route_metrics()

    def key(a):
        m = metrics.get(a["ip"])
        # 有默认路由的优先；同类里跃点数小的优先；再按网段习惯排序
        return (0 if m is not None else 1, m if m is not None else 99999, _rank(a))

    uniq.sort(key=key)
    return uniq


# ---------------------------------------------------------------- 目录选择框

# 放到独立子进程里跑：tkinter 在 HTTP 工作线程里容易出问题，隔离掉最稳
_PICK_SCRIPT = r"""
import sys
import tkinter as tk
from tkinter import filedialog

init = sys.argv[1] if len(sys.argv) > 1 else ""
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
root.update()
try:
    chosen = filedialog.askdirectory(title="选择保存目录", initialdir=init or None)
except Exception as exc:  # noqa: BLE001
    sys.stderr.write(str(exc))
    chosen = ""
sys.stdout.write(chosen or "")
"""


def pick_folder(initial: str = ""):
    """弹出系统文件夹选择框，返回 (路径, 错误)。取消则路径为 None、错误为 None。"""
    try:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", _PICK_SCRIPT, initial or ""],
            capture_output=True,
            timeout=900,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    err = proc.stderr.decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        return None, err or "选择窗口打开失败"
    chosen = proc.stdout.decode("utf-8", "replace").strip()
    return (chosen or None), None


# ---------------------------------------------------------------- 二维码缓存

_QR_CACHE = {}


def qr_svg(url: str, target_px: int = 280) -> str:
    """生成固定视觉大小的二维码 SVG，静区 6 模块（手机识别更稳）。"""
    key = (url, target_px)
    if key in _QR_CACHE:
        return _QR_CACHE[key]
    try:
        matrix, _, _ = qrgen.make_matrix(url, "M")
        border = 6
        n = len(matrix)
        scale = max(2, min(14, target_px // (n + border * 2)))
        svg, _, _ = qrgen.to_svg(url, scale=scale, border=border, level="M")
    except Exception:
        svg = ""
    _QR_CACHE[key] = svg
    return svg


# ---------------------------------------------------------------- 页面

CSS = """
*{box-sizing:border-box}
body{margin:0;padding:22px 16px 40px;background:#f6f7f9;color:#1a1d21;
     font:14px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
     -webkit-font-smoothing:antialiased}
.wrap{max-width:1320px;margin:0 auto}
header{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:14px;padding:0 2px}
header h1{margin:0;font-size:16px;font-weight:650;letter-spacing:.2px}
.logo{display:block;flex:0 0 auto;border-radius:6px}
.spacer{flex:1}
/* 顶部设置条 */
.setrow{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.setrow+.setrow{margin-top:8px}
.main{display:grid;grid-template-columns:1fr;gap:12px;align-items:start}
@media(min-width:900px){.main{grid-template-columns:298px minmax(0,1fr)}}
.qrcard{display:flex;flex-direction:column;align-items:center;gap:14px;padding:16px}
@media(min-width:900px){.qrcard{position:sticky;top:16px}}
.qritem{display:flex;flex-direction:column;align-items:center;gap:5px;width:100%}
.qrcard svg{display:block;max-width:100%;height:auto;border-radius:6px}
.qraddr{font:12px/1.4 Consolas,Menlo,monospace;color:#3d444d;word-break:break-all;
        text-align:center;background:none;border:1px solid transparent;
        border-radius:7px;padding:2px 8px;cursor:pointer;transition:.15s}
.qraddr:hover{background:#f2f4f7;border-color:#e8ebef}
.qraddr:active{background:#e9edf2}
.qdesc{font-size:11px;line-height:1.35;color:#aab2bc;text-align:center;
       word-break:break-word}
.col{min-width:0;display:flex;flex-direction:column}
.chip{display:inline-flex;align-items:center;gap:6px;height:26px;padding:0 10px;
      border-radius:999px;background:#fff;border:1px solid #e8ebef;font-size:12px;
      color:#7d8792;cursor:pointer;transition:.15s}
button.chip{font:inherit;font-size:12px}
.chip:hover{border-color:#ccd4de;color:#3d444d}
.chip b{color:#3d444d;font-weight:600;font-variant-numeric:tabular-nums}
.card{background:#fff;border:1px solid #e8ebef;border-radius:14px;padding:14px;
      margin-bottom:12px}
#drop{position:relative;display:flex;flex-direction:column;align-items:center;
      justify-content:center;gap:7px;min-height:134px;padding:18px;
      border:1.5px dashed #d3dae3;border-radius:12px;background:#fbfcfd;
      color:#6b7480;cursor:pointer;transition:.18s;text-align:center}
#drop:hover{border-color:#a9bdd8;background:#f7fafd}
#drop.on{border-color:#2f6fed;background:#f2f7ff}
.arrow{font-size:19px;line-height:1;color:#9aa6b4;transition:.18s}
#drop.on .arrow{color:#2f6fed}
.dz{font-size:15px;font-weight:600;color:#3d444d;transition:.18s}
#drop.on .dz{color:#2f6fed}
#upto{position:absolute;left:10px;top:10px;max-width:70%;overflow:hidden;
      text-overflow:ellipsis;white-space:nowrap;font:11px/1.6 Consolas,Menlo,monospace;
      color:#98a2ae;background:#fff;border:1px solid #eceff3;border-radius:999px;
      padding:0 8px}
.bar{height:5px;background:#eef1f5;border-radius:99px;overflow:hidden;margin-top:10px}
.bar>i{display:block;height:100%;width:0;background:#2f6fed;transition:width .12s}
#log{font-size:12.5px;color:#6b7480;margin-top:8px;min-height:17px;word-break:break-all}
.lhead{display:flex;align-items:center;gap:8px;margin-bottom:8px;flex-wrap:wrap}
.lhead .t{font-size:13px;font-weight:600;color:#3d444d}
.lhead .c{font-size:12px;color:#98a2ae}
.tools{display:flex;gap:6px;align-items:center;margin-left:auto;flex-wrap:wrap}
.crumbs{display:flex;flex-wrap:wrap;align-items:center;gap:3px;font-size:12.5px;
        color:#98a2ae;margin-bottom:6px;min-height:18px;word-break:break-all}
.crumbs a{color:#2f6fed;text-decoration:none}
.crumbs a:hover{text-decoration:underline}
.crumbs .sep{color:#ccd4de}
.row{display:flex;align-items:center;gap:10px;padding:9px 8px;margin:0 -8px;
     border-radius:8px;transition:background .5s}
.row+.row{box-shadow:inset 0 1px 0 #f2f4f7}
.row:hover{background:#f7f9fc}
.row.flash{background:#eaf2ff}
.row.dir{cursor:pointer}
.ico{width:20px;flex:0 0 auto;text-align:center;font-size:15px}
.name{flex:1;min-width:0;word-break:break-all}
.name a{color:#1a1d21;text-decoration:none}
.name a:hover{color:#2f6fed}
.sz{font-size:12px;color:#98a2ae;white-space:nowrap;min-width:62px;text-align:right;
    font-variant-numeric:tabular-nums}
.tm{font-size:12px;color:#aab2bc;white-space:nowrap;min-width:104px;text-align:right;
    font-variant-numeric:tabular-nums}
.met{font-size:12px;color:#2f6fed;white-space:nowrap}
.empty{padding:22px 0;text-align:center;font-size:13px;color:#aab2bc}
.pager{display:flex;align-items:center;justify-content:center;gap:8px;margin-top:10px}
.pg{font-size:12px;color:#98a2ae;min-width:96px;text-align:center;
    font-variant-numeric:tabular-nums}
button{font:inherit;cursor:pointer}
.btn{height:32px;padding:0 12px;border-radius:8px;border:1px solid #e2e7ee;
      background:#fff;color:#3d444d;font-size:12.5px;transition:.15s;line-height:1}
.btn:hover{border-color:#ccd4de;background:#f7f9fc}
.btn:disabled{color:#c2cad3;background:#fafbfc;border-color:#eef1f5;cursor:default}
.btn.primary{background:#2f6fed;border-color:#2f6fed;color:#fff}
.btn.primary:hover{background:#2a63d4;border-color:#2a63d4}
.sel{height:32px;border-radius:8px;border:1px solid #e2e7ee;background:#fff;
     color:#3d444d;font:inherit;font-size:12.5px;padding:0 6px}
.inp{height:32px;border-radius:8px;border:1px solid #e2e7ee;background:#fff;
     font:inherit;font-size:12.5px;padding:0 9px;color:#3d444d;min-width:0}
.inp:focus,.sel:focus,.btn:focus-visible{outline:2px solid #cfe0ff;outline-offset:1px}
.btnrow{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px}
.lbl{font-size:12px;color:#98a2ae;white-space:nowrap}
.path{font:12px/1.4 Consolas,Menlo,monospace;color:#6b7480;word-break:break-all;
      flex:1;min-width:140px}
.num{width:86px}
.warn{display:none;background:#fff5f4;border:1px solid #ffd5cf;color:#b42318;
      font-size:12px;padding:7px 10px;border-radius:8px;margin-bottom:8px}
.badge{font-size:11.5px;font-weight:500;padding:1px 8px;border-radius:999px;
       background:#f1f4f8;color:#7d8792}
.badge.relay{background:#fff8ec;color:#93651a}
@media(max-width:560px){
  body{padding:14px 12px 30px}
  .tm{display:none}
  .sz{min-width:52px}
  #drop{min-height:112px}
  .tools{margin-left:0;width:100%}
  .btnrow>.btn,.btnrow>.inp,.btnrow>.sel{flex:1 1 auto}
  .setrow>.sel,.setrow>.inp{flex:1 1 auto}
}
"""

_LIST_CARD_HTML = """
<div class="card">
  <div class="lhead">
    <span class="t">文件</span><span class="c" id="count"></span>
    <div class="tools">
      <button class="btn" id="upbtn" onclick="goUp()" title="上一级">↑</button>
      <button class="btn" onclick="reloadList()" title="刷新">⟳</button>
      <select id="sortsel" class="sel" title="排序方式">
        <option value="mtime">时间</option>
        <option value="name">名称</option>
        <option value="type">类型</option>
        <option value="size">大小</option>
      </select>
      <button class="btn" id="orderbtn" onclick="toggleOrder()" title="切换升降序">↓</button>
      <select id="pagesize" class="sel" title="每页数量">
        <option value="20">20</option>
        <option value="50">50</option>
        <option value="100">100</option>
      </select>
    </div>
  </div>
  <div class="crumbs" id="crumbs"></div>
  <div id="list"><div class="empty">加载中…</div></div>
  <div class="pager">
    <button class="btn" id="prevbtn" onclick="goPage(-1)">上一页</button>
    <span class="pg" id="pageinfo"></span>
    <button class="btn" id="nextbtn" onclick="goPage(1)">下一页</button>
  </div>
</div>"""

_LIST_JS = """
const S = {path:'', sort:'mtime', order:'desc', page:1, size:20};
let knownFiles = null, lastPath = null;

function fmt(n){const u=['B','KB','MB','GB','TB'];let i=0;
  while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(i?1:0)+u[i]}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function pad2(n){return String(n).padStart(2,'0')}
function ts(t){const d=new Date(t*1000);
  return d.getFullYear()+'-'+pad2(d.getMonth()+1)+'-'+pad2(d.getDate())+' '
    +pad2(d.getHours())+':'+pad2(d.getMinutes())}
function icon(t){
  t=String(t||'').toLowerCase();
  if(t==='文件夹')return '📁';
  if(['zip','rar','7z','gz','tar','apk','iso'].includes(t))return '📦';
  if(['jpg','jpeg','png','gif','webp','bmp','heic','tif','tiff'].includes(t))return '🖼️';
  if(['mp4','mkv','avi','mov','wmv','flv','m4v','ts'].includes(t))return '🎬';
  if(['mp3','wav','flac','aac','m4a','ogg','ape'].includes(t))return '🎵';
  if(['doc','docx','pdf','txt','md','xls','xlsx','ppt','pptx','csv'].includes(t))return '📄';
  if(['exe','msi','bat','cmd','ps1'].includes(t))return '⚙️';
  return '📄';
}

async function loadList(){
  const qs='/api/files?path='+encodeURIComponent(S.path)
    +'&sort='+encodeURIComponent(S.sort)+'&order='+encodeURIComponent(S.order)
    +'&page='+S.page+'&size='+S.size;
  try{
    const r=await fetch(qs,{cache:'no-store'});
    if(r.ok) renderList(await r.json());
  }catch(e){}
}

function renderList(d){
  if(S.path!==lastPath){knownFiles=null;lastPath=S.path;}
  S.page=d.page;

  document.getElementById('crumbs').innerHTML=(d.crumbs||[]).map((c,i)=>
    (i?'<span class="sep">/</span>':'')
    +'<a href="javascript:void 0" data-path="'+esc(c.rel)+'">'+esc(c.name)+'</a>').join('');

  const up=document.getElementById('upbtn');
  up.disabled=(d.parent===null);

  const cur=new Set(d.entries.filter(e=>!e.is_dir).map(e=>e.name));
  const wrap=document.getElementById('list');
  if(!d.entries.length){
    wrap.innerHTML='<div class="empty">'
      +(d.path?'这个文件夹是空的':'还没有文件，把文件拖到上面即可上传')+'</div>';
  }else{
    wrap.innerHTML=d.entries.map(f=>{
      if(f.is_dir){
        return '<div class="row dir" data-rel="'+esc(f.rel)+'">'
          +'<span class="ico">📁</span>'
          +'<span class="name">'+esc(f.name)+'</span>'
          +'<span class="met dirtag">文件夹</span>'
          +'<span class="tm">'+ts(f.mtime)+'</span></div>';
      }
      const isnew = knownFiles!==null && !knownFiles.has(f.name);
      const href='/download?path='+encodeURIComponent(S.path)
        +'&name='+encodeURIComponent(f.name);
      return '<div class="row'+(isnew?' flash':'')+'">'
        +'<span class="ico">'+icon(f.type)+'</span>'
        +'<span class="name"><a href="'+href+'">'+esc(f.name)+'</a></span>'
        +'<span class="sz">'+fmt(f.size)+'</span>'
        +'<span class="tm">'+ts(f.mtime)+'</span></div>';
    }).join('');
  }

  const bits=[];
  if(d.total_file) bits.push(d.total_file+' 个文件');
  if(d.total_dir) bits.push(d.total_dir+' 个文件夹');
  document.getElementById('count').textContent=bits.join(' · ');

  document.getElementById('pageinfo').textContent =
    d.total_file?('第 '+d.page+' / '+d.pages+' 页'):'';
  document.getElementById('prevbtn').disabled=d.page<=1;
  document.getElementById('nextbtn').disabled=d.page>=d.pages;

  document.getElementById('sortsel').value=S.sort;
  document.getElementById('orderbtn').textContent=(S.order==='desc'?'↓':'↑');
  document.getElementById('orderbtn').title=(S.order==='desc'?'当前降序':'当前升序');
  document.getElementById('pagesize').value=String(S.size);

  const upto=document.getElementById('upto');
  if(upto) upto.textContent = d.path ? ('/'+d.path) : '/';
  if(typeof onPathChanged==='function') onPathChanged(d);

  knownFiles=cur;
}

function enterPath(p){S.path=p||'';S.page=1;loadList();}
function goUp(){
  const segs=(S.path||'').split('/').filter(Boolean);
  segs.pop();
  enterPath(segs.join('/'));
}
function goPage(delta){
  const next=Math.max(1,S.page+delta);
  if(next===S.page)return;
  S.page=next;loadList();
}
function toggleOrder(){S.order=(S.order==='desc'?'asc':'desc');S.page=1;loadList();}
function reloadList(){knownFiles=null;loadList();}

document.getElementById('crumbs').addEventListener('click',e=>{
  const a=e.target.closest('[data-path]');
  if(a) enterPath(a.getAttribute('data-path'));
});
document.getElementById('list').addEventListener('click',e=>{
  const row=e.target.closest('.row.dir');
  if(row) enterPath(row.getAttribute('data-rel'));
});
document.getElementById('sortsel').addEventListener('change',e=>{
  S.sort=e.target.value;S.page=1;loadList();
});
document.getElementById('pagesize').addEventListener('change',e=>{
  S.size=parseInt(e.target.value,10)||20;S.page=1;loadList();
});
function poll(){if(!document.hidden)loadList();setTimeout(poll,__POLL__)}
setTimeout(poll,150);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)loadList()});
""".replace("__POLL__", str(POLL_MS))


_UPLOAD_HTML = """
<div class="card">
  <div id="drop">
    <span id="upto">/</span>
    <span class="arrow">↓</span>
    <span class="dz">拖文件到这里，或点击选择</span>
  </div>
  <input id="file" type="file" multiple hidden>
  <div id="barwrap" style="display:none"><div class="bar"><i id="bar"></i></div></div>
  <div id="log"></div>
</div>"""

_UPLOAD_JS = """
const drop=document.getElementById('drop'),input=document.getElementById('file'),
      barwrap=document.getElementById('barwrap'),bar=document.getElementById('bar'),
      log=document.getElementById('log');
drop.onclick=()=>input.click();
drop.ondragover=e=>{e.preventDefault();drop.classList.add('on')};
drop.ondragleave=()=>drop.classList.remove('on');
drop.ondrop=e=>{e.preventDefault();drop.classList.remove('on');send([...e.dataTransfer.files])};
input.onchange=()=>send([...input.files]);

function put(f){
  return new Promise((res,rej)=>{
    const x=new XMLHttpRequest();
    x.open('PUT','/upload?name='+encodeURIComponent(f.name)
      +'&path='+encodeURIComponent(S.path));
    x.upload.onprogress=e=>{
      if(e.lengthComputable){
        const p=e.loaded/e.total*100;bar.style.width=p+'%';
        log.textContent='上传 '+f.name+'  '+fmt(e.loaded)+' / '+fmt(e.total)
          +' ('+p.toFixed(0)+'%)';
      }
    };
    x.onload=()=>x.status<300?res():rej(new Error('HTTP '+x.status));
    x.onerror=()=>rej(new Error('连接中断'));
    x.send(f);
  });
}
async function send(files){
  if(!files.length)return;
  barwrap.style.display='block';
  for(const f of files){
    log.textContent='准备上传 '+f.name+' ('+fmt(f.size)+') …';
    try{await put(f);log.textContent='✓ '+f.name+' 已上传';}
    catch(e){log.textContent='✗ '+f.name+' 失败：'+e.message;}
    bar.style.width='0%';
  }
  barwrap.style.display='none';
  input.value='';
  loadList();
}
"""


LOGO_SVG = """<svg class="logo" viewBox="0 0 256 256" width="26" height="26" aria-hidden="true">
<defs><linearGradient id="lgLogo" x1="0" y1="0" x2="0" y2="1">
<stop offset="0" stop-color="#4D94FA"/><stop offset="1" stop-color="#2962D6"/>
</linearGradient></defs>
<rect width="256" height="256" rx="59" fill="url(#lgLogo)"/>
<polygon points="232,34 26,120 110,152" fill="#fff"/>
<polygon points="110,152 232,34 130,226" fill="#fff" opacity=".76"/>
<path d="M232 34 L110 152" stroke="#2962D6" stroke-opacity=".28" stroke-width="6"/>
</svg>"""


def mobile_page(addrs):
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#f6f7f9">
<link rel="icon" href="/favicon.ico"><title>传文件</title><style>{CSS}</style></head><body>
<div class="wrap">
  <header>
    {LOGO_SVG}
    <h1>传文件</h1>
    <span class="spacer"></span>
    <span class="badge" id="modebadge">…</span>
  </header>

  {_UPLOAD_HTML}

  {_LIST_CARD_HTML}
</div>

<script>
{_LIST_JS}
{_UPLOAD_JS}
fetch('/api/settings',{{cache:'no-store'}}).then(r=>r.json()).then(s=>{{
  const b=document.getElementById('modebadge');
  b.textContent = s.mode==='custom' ? '存到电脑' : '临时中转';
  b.className='badge'+(s.mode==='custom'?'':' relay');
  b.title = (s.mode==='custom'?s.dir:'中转目录 '+s.relay_dir)+' · '+s.retention_label;
}}).catch(()=>{{}});
</script></body></html>"""


def desktop_page(addrs):
    blocks = []
    for a in addrs:
        svg = qr_svg(a["url"], target_px=230)
        if not svg:
            continue
        addr_text = a["url"].rstrip("/")
        blocks.append(
            f'<div class="qritem">{svg}'
            f'<button class="qraddr" data-addr="{html.escape(a["url"])}" '
            f'onclick="copyAddr(this)" title="点击复制">{html.escape(addr_text)}</button>'
            f'<div class="qdesc" title="{html.escape(a["desc"])}">'
            f'{html.escape(a["desc"])}</div></div>'
        )
    qr_html = "".join(blocks) if blocks else '<span class="lbl">未连接网络</span>'

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="/favicon.ico"><title>传文件</title><style>{CSS}</style></head><body>
<div class="wrap">
  <header>
    {LOGO_SVG}
    <h1>传文件</h1>
    <span class="spacer"></span>
    <span class="badge" id="modebadge">…</span>
  </header>

  <div class="main">
    <div class="card qrcard" id="qrcard">{qr_html}</div>
    <div class="col">
      <div class="card" id="setcard">
        <div id="degraded" class="warn"></div>
        <div class="setrow">
          <span class="lbl">保存位置</span>
          <select id="dirsel" class="sel" style="flex:1;min-width:180px;max-width:520px"
                  title="选择保存位置"></select>
        </div>
        <div class="setrow">
          <span class="lbl">保留</span>
          <select id="retsel" class="sel" style="min-width:126px"></select>
          <span class="lbl">上限</span>
          <input id="maxmb" class="inp num" type="number" min="0" step="256"
                 onchange="applyCap()" onkeydown="if(event.key==='Enter')applyCap()">
          <span class="lbl">MB</span>
          <span class="spacer"></span>
          <button class="btn" onclick="openFolder()" title="在资源管理器打开当前文件夹">打开文件夹</button>
        </div>
        <div class="setrow" id="msgrow" style="display:none"><span class="lbl" id="dirmsg"></span></div>
      </div>

      {_UPLOAD_HTML}
      {_LIST_CARD_HTML}
    </div>
  </div>
</div>

<script>
{_LIST_JS}
{_UPLOAD_JS}

function copyAddr(btn){{
  const text = btn.getAttribute('data-addr') || '';
  const flash = ok => {{
    const old = btn.textContent;
    btn.textContent = ok ? '已复制' : '复制失败';
    setTimeout(()=>{{ btn.textContent = old; }}, 1200);
  }};
  const legacy = () => {{
    const ta=document.createElement('textarea');
    ta.value=text; ta.style.position='fixed'; ta.style.opacity='0';
    document.body.appendChild(ta); ta.select();
    let ok=false;
    try {{ ok=document.execCommand('copy'); }} catch(e) {{ ok=false; }}
    document.body.removeChild(ta);
    flash(ok);
  }};
  if (navigator.clipboard && window.isSecureContext) {{
    navigator.clipboard.writeText(text).then(()=>flash(true)).catch(legacy);
  }} else {{
    legacy();
  }}
}}

function onPathChanged(d){{window.__curPath = d.path || '';}}
async function openFolder(){{
  try{{
    const r=await fetch('/open-folder',{{method:'POST',
      headers:{{'Content-Type':'application/json'}},
      body:JSON.stringify({{path:window.__curPath||''}})}});
    const d=await r.json();
    if(!d.ok) setMsg('打开失败：'+(d.error||'仅本机可用'));
  }}catch(e){{setMsg('打开文件夹失败');}}
}}
const badge=document.getElementById('modebadge'),
      dirsel=document.getElementById('dirsel'),
      dirmsg=document.getElementById('dirmsg'),retsel=document.getElementById('retsel'),
      maxmb=document.getElementById('maxmb'),
      degradedEl=document.getElementById('degraded');

const PICK_VALUE = '__pick__';

const msgRow=document.getElementById('msgrow');
function setMsg(text){{
  dirmsg.textContent = text || '';
  msgRow.style.display = text ? 'flex' : 'none';
}}

function fillRecent(s){{
  const cur = s.mode==='custom' ? s.dir : '';
  let html='<option value="" title="'+esc(s.relay_dir||'')+'">临时中转</option>';
  const list=(s.recent||[]).slice();
  if(s.mode==='custom' && !list.some(v=>v.toLowerCase()===s.dir.toLowerCase())) list.unshift(s.dir);
  list.forEach(d=>{{html+='<option value="'+esc(d)+'">'+esc(d)+'</option>';}});
  html+='<option value="'+PICK_VALUE+'">选择文件夹…</option>';
  dirsel.innerHTML=html;
  dirsel.value=cur;
  if(dirsel.value!==cur) dirsel.value='';
}}
async function loadSettings(){{
  try{{
    const s=await (await fetch('/api/settings',{{cache:'no-store'}})).json();
    const isCustom = s.mode==='custom';
    badge.textContent = isCustom ? '存到电脑' : '临时中转';
    badge.className = 'badge'+(isCustom?'':' relay');
    badge.title = (isCustom?s.dir:s.relay_dir)+' · '+s.retention_label;
    fillRecent(s);
    retsel.innerHTML=(s.retention_choices||[]).map(c=>
      '<option value="'+c.value+'">'+c.label+'</option>').join('');
    retsel.value=s.retention;
    maxmb.value=s.relay_max_mb;
    if(s.degraded){{
      degradedEl.style.display='block';
      degradedEl.textContent='⚠ '+s.degraded;
    }}else{{
      degradedEl.style.display='none';
    }}
  }}catch(e){{}}
}}
async function saveSettings(payload){{
  try{{
    const r=await fetch('/api/settings',{{method:'POST',
      headers:{{'Content-Type':'application/json'}},
      body:JSON.stringify(payload)}});
    const d=await r.json();
    if(r.status===409 && d.need_confirm){{
      if(confirm(d.error+'\\n\\n仍然要切换吗？')){{
        return await saveSettings(Object.assign({{}},payload,{{force:true}}));
      }}
      setMsg('已取消切换');
      return {{ok:false,cancelled:true}};
    }}
    return d;
  }}catch(e){{return {{ok:false,error:'网络错误'}};}}
}}
async function afterChange(d,okText){{
  if(d && d.ok){{
    setMsg(okText);
    await loadSettings();
    reloadList();
  }}else if(d && !d.cancelled){{
    setMsg('失败：'+(d.error||'未知错误'));
  }}
}}
async function chooseDir(dir){{
  const d=await saveSettings({{dir:dir}});
  await afterChange(d, dir?('已切换'):'已切回中转');
}}
async function applyRetention(){{
  const d=await saveSettings({{retention:retsel.value}});
  await afterChange(d,'保留策略：'+retsel.options[retsel.selectedIndex].text);
}}
async function applyCap(){{
  const v=parseInt(maxmb.value,10);
  const d=await saveSettings({{relay_max_mb:isNaN(v)?0:v}});
  await afterChange(d,'上限 '+(isNaN(v)?0:v)+' MB');
}}
dirsel.addEventListener('change',e=>{{
  const v=e.target.value;
  if(v===PICK_VALUE){{ browseDir(); return; }}
  chooseDir(v);
}});
retsel.addEventListener('change',applyRetention);
async function browseDir(){{
  dirsel.disabled=true;
  try{{
    const d=await (await fetch('/pick-folder',{{cache:'no-store'}})).json();
    if(d.ok){{ await chooseDir(d.dir); }}
    else if(d.error!=='已取消') setMsg('打开选择窗口失败：'+(d.error||'未知错误'));
  }}catch(e){{setMsg('打开选择窗口失败');}}
  dirsel.disabled=false;
}}
loadSettings();
</script></body></html>"""


# ---------------------------------------------------------------- HTTP 处理


def safe_name(raw: str):
    name = os.path.basename(urllib.parse.unquote(raw or "")).strip()
    name = name.replace("\\", "_")
    name = "".join(ch for ch in name if ch not in '<>:"|?*\x00')
    if name in ("", ".", ".."):
        return None
    return name


# ---- 配置持久化 / 目录健康检查 ----

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, ".share_config.json")

# 保留策略：键 -> (显示名, 秒数)。after_download / forever 由独立逻辑处理
RETENTION = {
    "after_download": ("下载完成后删除", 0),
    "10m": ("保留 10 分钟", 600),
    "1h": ("保留 1 小时", 3600),
    "1d": ("保留 1 天", 86400),
    "forever": ("永久保留", 0),
}

DEFAULT_CONFIG = {
    "mode": "relay",  # relay（用中转目录）| custom（用指定目录）
    "dir": "",
    "retention": "after_download",
    "relay_dir": "",  # 空 = 系统临时文件夹下的 fileshare-relay
    "relay_max_mb": 4096,  # 中转目录容量上限，0 = 不限
}


def default_relay_dir():
    """中转目录放在系统临时文件夹里，随系统清理策略一起走。"""
    return os.path.join(tempfile.gettempdir(), "fileshare-relay")


def migrate_legacy_relay(new_dir):
    """把旧版放在程序目录下的 .relay 里的文件挪到新的临时中转目录。"""
    legacy = os.path.join(BASE_DIR, ".relay")
    if os.path.abspath(legacy) == os.path.abspath(new_dir):
        return
    if not os.path.isdir(legacy):
        return
    try:
        names = os.listdir(legacy)
    except OSError:
        return
    if not names:
        try:
            os.rmdir(legacy)  # 空目录直接删掉
        except OSError:
            pass
        return
    print(f"  迁移旧中转文件 {len(names)} 个 -> {new_dir}")
    for name in names:
        src = os.path.join(legacy, name)
        dst = os.path.join(new_dir, name)
        if not os.path.isfile(src):
            continue
        try:
            if os.path.exists(dst):
                stem, ext = os.path.splitext(name)
                i = 1
                while os.path.exists(dst):
                    dst = os.path.join(new_dir, f"{stem}({i}){ext}")
                    i += 1
            shutil.move(src, dst)
        except OSError:
            traceback.print_exc()
    try:
        os.rmdir(legacy)
    except OSError:
        pass


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            for k in DEFAULT_CONFIG:
                if k in data:
                    cfg[k] = data[k]
    except (OSError, ValueError):
        pass
    if cfg["mode"] not in ("relay", "custom"):
        cfg["mode"] = "relay"
    if cfg["retention"] not in RETENTION:
        cfg["retention"] = "after_download"
    try:
        cfg["relay_max_mb"] = max(0, int(cfg["relay_max_mb"]))
    except (TypeError, ValueError):
        cfg["relay_max_mb"] = DEFAULT_CONFIG["relay_max_mb"]
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def root_usable(path):
    """目录存在且真的可写（真写一个探针文件，光看权限位不准）。"""
    if not path:
        return False
    try:
        if not os.path.isdir(path):
            return False
        probe = os.path.join(path, ".fs_health_probe")
        with open(probe, "wb") as fh:
            fh.write(b"1")
        os.remove(probe)
        return True
    except OSError:
        return False


def current_root(server):
    """返回当前实际可用的保存目录；指定目录失效时自动回退到中转目录。"""
    now = time.time()
    if now - getattr(server, "health_ts", 0) < 5:
        return server.root

    server.health_ts = now
    if server.mode != "custom":
        return server.root

    configured = server.cfg.get("dir") or ""
    if root_usable(configured):
        if server.degraded:  # 目录恢复了
            server.root = configured
            server.degraded = None
            print(f"  ✓ 保存目录已恢复：{configured}")
        else:
            server.root = configured
    else:
        if not server.degraded:
            server.root = server.relay_dir
            server.degraded = f"保存目录不可用（可能被移除或没权限）：{configured}"
            print(f"  ⚠ {server.degraded}，已临时回退到中转目录")
    return server.root


def bootstrap_server(server, port, cli_dir=None, addrs=None):
    """按配置文件初始化服务端的全部运行参数（主程序与托盘共用）。"""
    cfg = load_config()
    if cli_dir:  # 命令行给了目录：视为指定目录，并记住
        cfg["mode"] = "custom"
        cfg["dir"] = os.path.abspath(cli_dir)
        save_config(cfg)

    relay_dir = cfg.get("relay_dir") or default_relay_dir()
    os.makedirs(relay_dir, exist_ok=True)
    if not cfg.get("relay_dir"):
        migrate_legacy_relay(relay_dir)

    server.cfg = cfg
    server.port = port
    server.relay_dir = relay_dir
    server.mode = cfg["mode"]
    server.custom_dir = cfg["dir"] if cfg["mode"] == "custom" else None
    server.retention = cfg["retention"]
    server.relay_max_mb = cfg["relay_max_mb"]

    if cfg["mode"] == "custom" and cfg["dir"]:
        try:
            os.makedirs(cfg["dir"], exist_ok=True)
        except OSError:
            pass
        if root_usable(cfg["dir"]):
            server.root = cfg["dir"]
        else:
            server.root = relay_dir
            server.degraded = f"保存目录不可用（可能被移除或没权限）：{cfg['dir']}"
    else:
        server.root = relay_dir

    if not hasattr(server, "degraded"):
        server.degraded = None
    server.health_ts = 0
    server.relay = cfg["mode"] == "relay"
    server.pending = {}
    server.pending_lock = threading.Lock()
    server.active = 0
    server.active_lock = threading.Lock()
    server.addrs = addrs or []
    return server


# ---- 子目录 / 最近目录 ----


def resolve_path(root, rel):
    """把前端传来的相对路径安全地解析到 root 之下，越界或非法返回 None。"""
    root_abs = os.path.abspath(root)
    rel = (rel or "").replace("\\", "/").strip("/")
    if not rel:
        return root_abs
    parts = []
    for seg in rel.split("/"):
        seg = seg.strip()
        if seg in ("", "."):
            continue
        if seg == ".." or any(ch in seg for ch in '<>:"|?*\x00'):
            return None
        parts.append(seg)
    target = os.path.abspath(os.path.join(root_abs, *parts))
    if target != root_abs and not target.startswith(root_abs + os.sep):
        return None
    return target


def join_rel(rel, name):
    rel = (rel or "").strip("/")
    return f"{rel}/{name}" if rel else name


def build_crumbs(rel):
    out = [{"name": "根目录", "rel": ""}]
    acc = []
    for seg in [s for s in (rel or "").split("/") if s]:
        acc.append(seg)
        out.append({"name": seg, "rel": "/".join(acc)})
    return out


def parent_rel(rel):
    segs = [s for s in (rel or "").split("/") if s]
    if not segs:
        return None
    segs.pop()
    return "/".join(segs)


RECENT_MAX = 5
RECENT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".recent.json")


def load_recent():
    try:
        with open(RECENT_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return [d for d in data if isinstance(d, str) and d][:RECENT_MAX]
    except (OSError, ValueError):
        pass
    return []


def save_recent(items):
    try:
        with open(RECENT_PATH, "w", encoding="utf-8") as fh:
            json.dump(items[:RECENT_MAX], fh, ensure_ascii=False)
    except OSError:
        pass


def push_recent(directory):
    items = [x for x in load_recent() if os.path.normcase(x) != os.path.normcase(directory)]
    items.insert(0, directory)
    items = items[:RECENT_MAX]
    save_recent(items)
    return items


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FileShare/2.0"

    # ---- 工具 ----
    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _text(self, code, body: bytes, ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _is_local(self) -> bool:
        addr = self.client_address[0]
        return addr.startswith("127.") or addr in ("::1", "::ffff:127.0.0.1")

    def _current_addrs(self):
        """每次出页面时重算地址（IP 变了二维码不会失效），10 秒内复用结果。"""
        srv = self.server
        now = time.time()
        cache = getattr(srv, "addrs_cache", None)
        if cache and now - cache[0] < 10:
            return cache[1]
        try:
            fresh = detect_addresses(getattr(srv, "port", 8000) or 8000)
        except Exception:
            fresh = getattr(srv, "addrs", []) or []
        srv.addrs_cache = (now, fresh)
        srv.addrs = fresh
        return fresh

    def log_message(self, fmt, *args):
        msg = fmt % args
        if "favicon" in msg:
            return
        sys.stdout.write("  %s\n" % msg)

    # ---- GET ----
    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/api/files":
            rel = (query.get("path") or [""])[0]
            sort = (query.get("sort") or ["name"])[0]
            if sort not in ("name", "mtime", "type", "size"):
                sort = "name"
            order = (query.get("order") or ["asc"])[0]
            order = "desc" if order == "desc" else "asc"
            try:
                page = max(1, int((query.get("page") or ["1"])[0]))
            except ValueError:
                page = 1
            try:
                per = int((query.get("size") or ["20"])[0])
            except ValueError:
                per = 20
            per = min(200, max(1, per))

            base = resolve_path(current_root(self.server), rel)
            if base is None or not os.path.isdir(base):
                return self._json(404, {"error": "目录不存在"})

            dirs, files = [], []
            try:
                with os.scandir(base) as it:
                    for entry in it:
                        try:
                            st = entry.stat()
                        except OSError:
                            continue
                        if entry.is_dir():
                            dirs.append(
                                {
                                    "name": entry.name,
                                    "rel": join_rel(rel, entry.name),
                                    "is_dir": True,
                                    "size": 0,
                                    "mtime": int(st.st_mtime),
                                    "type": "文件夹",
                                }
                            )
                        elif entry.is_file():
                            ext = os.path.splitext(entry.name)[1].lstrip(".").upper()
                            files.append(
                                {
                                    "name": entry.name,
                                    "rel": join_rel(rel, entry.name),
                                    "is_dir": False,
                                    "size": st.st_size,
                                    "mtime": int(st.st_mtime),
                                    "type": ext or "文件",
                                }
                            )
            except OSError as exc:
                return self._json(500, {"error": str(exc)})

            keys = {
                "name": lambda f: f["name"].lower(),
                "mtime": lambda f: f["mtime"],
                "type": lambda f: (f["type"].lower(), f["name"].lower()),
                "size": lambda f: f["size"],
            }
            files.sort(key=keys[sort], reverse=(order == "desc"))
            dirs.sort(key=lambda f: f["name"].lower())

            total_file = len(files)
            pages = max(1, (total_file + per - 1) // per)
            page = min(page, pages)
            start = (page - 1) * per

            return self._json(
                200,
                {
                    "path": (rel or "").strip("/"),
                    "parent": parent_rel(rel),
                    "crumbs": build_crumbs(rel),
                    "sort": sort,
                    "order": order,
                    "page": page,
                    "pages": pages,
                    "size": per,
                    "total_file": total_file,
                    "total_dir": len(dirs),
                    "entries": dirs + files[start:start + per],
                },
            )

        if path in ("/favicon.ico", "/favicon.png"):
            ico = os.path.join(BASE_DIR, "fileshare.ico")
            try:
                with open(ico, "rb") as fh:
                    body = fh.read()
            except OSError:
                return self._text(404, b"no icon")
            self.send_response(200)
            self.send_header("Content-Type", "image/x-icon")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return

        if path == "/pick-folder":
            if not self._is_local():
                return self._json(403, {"ok": False, "error": "仅本机可用"})
            chosen, err = pick_folder(current_root(self.server))
            if err:
                return self._json(500, {"ok": False, "error": err})
            if not chosen:
                return self._json(200, {"ok": False, "error": "已取消"})
            return self._json(200, {"ok": True, "dir": chosen})

        if path == "/qr.svg":
            data = (query.get("data") or [""])[0]
            if not data.startswith(("http://", "https://")) or len(data) > 300:
                return self._text(400, b"bad data")
            svg = qr_svg(data, target_px=int((query.get("px") or ["240"])[0] or 240))
            if not svg:
                return self._text(500, b"qr failed")
            body = svg.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return

        if path == "/api/settings":
            return self._json(200, self._settings_payload())

        if path in ("/", "/index.html"):
            view = (query.get("view") or [""])[0]
            if view not in ("desktop", "mobile"):
                view = "desktop" if self._is_local() else "mobile"
            page = (
                desktop_page(self._current_addrs())
                if view == "desktop"
                else mobile_page(self._current_addrs())
            )
            return self._text(200, page.encode("utf-8"), "text/html; charset=utf-8")

        if path == "/download":
            name = safe_name((query.get("name") or [""])[0])
            rel = (query.get("path") or [""])[0]
            folder = resolve_path(current_root(self.server), rel) if name else None
            if not name or folder is None:
                return self._text(400, b"bad request")
            full = os.path.join(folder, name)
            if not os.path.isfile(full):
                return self._text(404, b"file not found")
            return self._serve_file(full, name)

        return self._text(404, b"not found")

    # ---- 文件下载（支持 Range 断点续传） ----
    def _serve_file(self, full, name):
        size = os.path.getsize(full)
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        start, end, partial = 0, size - 1, False

        rng = (self.headers.get("Range") or "").strip()
        if rng.startswith("bytes=") and size > 0:
            m = re.match(r"(\d*)\s*-\s*(\d*)$", rng[6:].strip())
            if m:
                g1, g2 = m.group(1), m.group(2)
                if g1:
                    start = int(g1)
                    end = int(g2) if g2 else size - 1
                elif g2:  # 最后 N 字节
                    start = max(0, size - int(g2))
                start = max(0, min(start, size - 1))
                end = max(0, min(end, size - 1))
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = True

        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header(
            "Content-Disposition",
            "attachment; filename*=UTF-8''" + urllib.parse.quote(name),
        )
        self.end_headers()
        if self.command == "HEAD":
            return

        complete = False
        srv = self.server
        with srv.active_lock:
            srv.active += 1
        try:
            with open(full, "rb") as fh:
                fh.seek(start)
                remain = length
                while remain > 0:
                    block = fh.read(min(CHUNK, remain))
                    if not block:
                        break
                    self.wfile.write(block)
                    remain -= len(block)
            complete = remain == 0
        except (BrokenPipeError, ConnectionResetError, OSError):
            complete = False
        finally:
            with srv.active_lock:
                srv.active -= 1

        # 只有「从头到尾整份传完」才安排删除。
        # 有些浏览器会用 Range: bytes=0- 拿整份文件，所以这里不排除 partial，
        # 只要求区间确实覆盖了 [0, size-1]。
        if complete and size > 0 and start == 0 and end == size - 1:
            self._schedule_delete(full)

    def _schedule_delete(self, full):
        """按保留策略安排删除：只有「下载完成后删除」才登记延迟删除任务。"""
        srv = self.server
        if getattr(srv, "retention", "forever") != "after_download":
            return
        pending = getattr(srv, "pending", None)
        if pending is None:
            return
        due = time.time() + RELAY_GRACE
        lock = getattr(srv, "pending_lock", None)
        if lock:
            with lock:
                pending[full] = due
        else:
            pending[full] = due
        print(f"  ⏳ {os.path.basename(full)} 传输完成，{RELAY_GRACE} 秒后删除")

    # ---- 把本机文件挂进共享目录（资源管理器右键「发送到手机」用） ----
    def _add_to_share(self, src):
        """把 src 放进当前保存目录，返回 (是否成功, 文件名或错误信息)。

        同一磁盘优先建硬链接：秒完成、不额外占空间，删除链接也不会动原文件；
        跨盘才退回复制。
        """
        root = os.path.abspath(current_root(self.server))
        name = os.path.basename(src)
        if os.path.dirname(src).lower() == root.lower():
            return True, name  # 已经在共享目录里了

        target = os.path.join(root, name)
        stem, ext = os.path.splitext(name)
        i = 1
        while os.path.exists(target):
            try:
                if os.path.samefile(src, target):
                    return True, os.path.basename(target)
            except OSError:
                pass
            target = os.path.join(root, f"{stem}({i}){ext}")
            i += 1

        try:
            os.link(src, target)  # 硬链接：同一卷内几乎零成本
            how = "硬链接"
        except OSError:
            try:
                shutil.copy2(src, target)
                how = "复制"
            except OSError as exc:
                return False, f"放入共享目录失败：{exc}"

        size = os.path.getsize(target)
        print(f"  ↗ 已加入发送列表 {name}  {size / 1048576:.2f} MB（{how}）")
        return True, os.path.basename(target)

    do_HEAD = do_GET

    # ---- 上传 ----
    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path

        if path == "/api/send":
            if not self._is_local():
                return self._json(403, {"ok": False, "error": "仅本机可用"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, OSError):
                return self._json(400, {"ok": False, "error": "参数解析失败"})
            src = (payload.get("path") or "").strip()
            if not src or not os.path.isfile(src):
                return self._json(400, {"ok": False, "error": "文件不存在"})
            ok, info = self._add_to_share(os.path.abspath(src))
            if not ok:
                return self._json(400, {"ok": False, "error": info})
            return self._json(200, {"ok": True, "name": info})

        if path == "/api/settings":
            if not self._is_local():
                return self._json(403, {"ok": False, "error": "仅本机可设置目录"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, OSError):
                return self._json(400, {"ok": False, "error": "参数解析失败"})
            return self._apply_settings(payload)

        if path == "/open-folder":
            if not self._is_local():
                return self._json(403, {"ok": False, "error": "仅本机可用"})
            folder = current_root(self.server)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if payload.get("relay"):
                        folder = self.server.relay_dir  # 明确要看中转目录
                    else:
                        resolved = resolve_path(folder, payload.get("path") or "")
                        if resolved and os.path.isdir(resolved):
                            folder = resolved
            except (ValueError, OSError):
                pass
            try:
                if hasattr(os, "startfile"):
                    os.startfile(folder)  # noqa: S606  Windows 专用
                else:
                    raise OSError("当前系统不支持自动打开")
            except OSError as exc:
                return self._json(500, {"ok": False, "error": str(exc)})
            return self._json(200, {"ok": True})
        return self.do_PUT()

    # ---- 设置读写 ----
    def _settings_payload(self):
        srv = self.server
        cfg = srv.cfg
        return {
            "dir": srv.root,
            "mode": srv.mode,
            "relay": srv.relay,
            "custom": srv.mode == "custom",
            "default_dir": srv.relay_dir,
            "relay_dir": srv.relay_dir,
            "relay_max_mb": srv.relay_max_mb,
            "retention": srv.retention,
            "retention_label": RETENTION.get(srv.retention, ("", 0))[0],
            "retention_choices": [
                {"value": k, "label": v[0]} for k, v in RETENTION.items()
            ],
            "degraded": srv.degraded,
            "active": getattr(srv, "active", 0),
            "configured_dir": cfg.get("dir") or "",
            "recent": load_recent(),
        }

    def _apply_settings(self, payload):
        srv = self.server
        cfg = srv.cfg
        changed_mode = False
        want_dir = payload.get("dir", None)
        want_mode = (payload.get("mode") or "").strip()

        # 切换保存位置/模式前先看有没有传输在跑
        switching = ("dir" in payload) or (want_mode in ("relay", "custom"))
        if switching and getattr(srv, "active", 0) > 0 and not payload.get("force"):
            return self._json(
                409,
                {
                    "ok": False,
                    "need_confirm": True,
                    "active": srv.active,
                    "error": f"正在传输 {srv.active} 个文件，现在切换可能让文件落到不同目录",
                },
            )

        if "retention" in payload:
            value = (payload.get("retention") or "").strip()
            if value not in RETENTION:
                return self._json(400, {"ok": False, "error": "未知的保留策略"})
            cfg["retention"] = value
            srv.retention = value

        if "relay_max_mb" in payload:
            try:
                cap = max(0, int(payload.get("relay_max_mb")))
            except (TypeError, ValueError):
                return self._json(400, {"ok": False, "error": "容量上限要是数字"})
            cfg["relay_max_mb"] = cap
            srv.relay_max_mb = cap

        if want_mode == "relay" or (want_dir is not None and not str(want_dir).strip()):
            cfg["mode"] = "relay"
            srv.mode = "relay"
            srv.relay = True
            srv.custom_dir = None
            srv.root = srv.relay_dir
            srv.degraded = None
            srv.health_ts = 0
            os.makedirs(srv.root, exist_ok=True)
            changed_mode = True
        elif want_dir is not None or want_mode == "custom":
            want = str(want_dir or cfg.get("dir") or "").strip()
            if not want:
                return self._json(400, {"ok": False, "error": "请选择一个目录"})
            try:
                target = os.path.abspath(os.path.expanduser(want))
                os.makedirs(target, exist_ok=True)
            except OSError as exc:
                return self._json(400, {"ok": False, "error": f"目录不可用：{exc}"})
            if not root_usable(target):
                return self._json(400, {"ok": False, "error": f"目录不可写：{target}"})
            cfg["mode"] = "custom"
            cfg["dir"] = target
            srv.mode = "custom"
            srv.custom_dir = target
            srv.relay = False
            srv.root = target
            srv.degraded = None
            srv.health_ts = 0
            changed_mode = True
            push_recent(target)

        save_config(cfg)
        payload_out = {"ok": True}
        payload_out.update(self._settings_payload())
        if changed_mode:
            payload_out["changed_mode"] = True
        return self._json(200, payload_out)

    def do_PUT(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != "/upload":
            return self._text(404, b"not found")

        params = urllib.parse.parse_qs(parsed.query)
        name = safe_name((params.get("name") or [""])[0])
        if not name:
            return self._text(400, b"bad name")
        rel = (params.get("path") or [""])[0]
        folder = resolve_path(current_root(self.server), rel)
        if folder is None or not os.path.isdir(folder):
            return self._text(400, b"bad path")

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._text(411, b"length required")

        target = os.path.join(folder, name)
        stem, ext = os.path.splitext(name)
        i = 1
        while os.path.exists(target):
            target = os.path.join(folder, f"{stem}({i}){ext}")
            i += 1

        received = 0
        srv = self.server
        with srv.active_lock:
            srv.active += 1
        try:
            with open(target, "wb") as out:
                while received < length:
                    block = self.rfile.read(min(CHUNK, length - received))
                    if not block:
                        break
                    out.write(block)
                    received += len(block)
        except (OSError, ConnectionResetError) as exc:
            with srv.active_lock:
                srv.active -= 1
            try:
                if os.path.exists(target):
                    os.remove(target)
            except OSError:
                pass
            return self._text(500, f"write failed: {exc}".encode("utf-8"))

        with srv.active_lock:
            srv.active -= 1

        if received != length:
            try:
                os.remove(target)
            except OSError:
                pass
            return self._text(400, b"incomplete upload")

        print(f"  ✓ 收到 {os.path.basename(target)}  {received / 1048576:.2f} MB")
        return self._text(200, b"ok")


# ---------------------------------------------------------------- 启动


def parse_args(argv):
    port, root, open_browser = 8000, None, True
    positional = []
    for arg in argv[1:]:
        if arg in ("--no-open", "-n"):
            open_browser = False
        else:
            positional.append(arg)
    if positional:
        port = int(positional[0])
    if len(positional) > 1:
        root = positional[1]  # 命令行给了目录 = 持久保存
    return port, (os.path.abspath(root) if root else None), open_browser


def enforce_retention(server, now=None):
    """按「保留时长」删除过期文件；after_download / forever 不在此处理。"""
    seconds = RETENTION.get(getattr(server, "retention", ""), ("", 0))[1]
    if not seconds:
        return 0
    root = getattr(server, "root", None)
    if not root or not os.path.isdir(root):
        return 0
    now = now or time.time()
    pending = getattr(server, "pending", None)
    removed = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = os.path.join(dirpath, name)
            if pending is not None and full in pending:
                continue
            try:
                if now - os.path.getmtime(full) > seconds:
                    os.remove(full)
                    removed += 1
                    print(f"  ⌫ 已删除（超过保留时长） {name}")
            except OSError:
                pass
    return removed


def enforce_capacity(server):
    """中转目录容量上限：超了就按最旧优先删。只作用于中转目录。"""
    cap_mb = int(getattr(server, "relay_max_mb", 0) or 0)
    root = getattr(server, "root", None)
    if cap_mb <= 0 or not root or not os.path.isdir(root):
        return 0
    if os.path.abspath(root) != os.path.abspath(server.relay_dir):
        return 0  # 绝不删用户指定目录里的东西
    pending = getattr(server, "pending", None)
    entries, total = [], 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, full))
            total += st.st_size
    cap = cap_mb * 1048576
    if total <= cap:
        return 0
    entries.sort()
    removed = 0
    for _mtime, size, full in entries:
        if total <= cap:
            break
        if pending is not None and full in pending:
            continue
        try:
            os.remove(full)
            total -= size
            removed += 1
            print(f"  ⌫ 已删除（中转目录超过 {cap_mb} MB 上限） {os.path.basename(full)}")
        except OSError:
            pass
    return removed


def sweeper(server):
    """后台维护：

    1. 每 5 秒：处理到期的「下载完成后删除」；
    2. 每 5 秒：检查保存目录是否可用（失效回退、恢复切回）；
    3. 每 60 秒：按保留时长清理，并执行中转目录容量上限。
    """
    rounds = 0
    while True:
        time.sleep(5)
        rounds += 1
        now = time.time()

        pending = getattr(server, "pending", None)
        lock = getattr(server, "pending_lock", None)
        due = []
        if pending is not None:
            if lock:
                with lock:
                    due = [p for p, t in pending.items() if t <= now]
                    for p in due:
                        pending.pop(p, None)
            else:
                due = [p for p, t in pending.items() if t <= now]
                for p in due:
                    pending.pop(p, None)
        for full in due:
            try:
                if os.path.isfile(full):
                    os.remove(full)
                    print(f"  ⌫ 已删除（对方已下载） {os.path.basename(full)}")
            except OSError:
                pass

        try:  # 目录健康检查：失效自动回退、恢复自动切回
            current_root(server)
        except Exception:
            traceback.print_exc()

        if rounds % 12:  # 下面这些一分钟跑一次就够
            continue
        enforce_retention(server, now=now)
        enforce_capacity(server)


def port_free(port: int) -> bool:
    """Windows 上 SO_REUSEADDR 允许两个进程绑同一端口，所以先用裸 socket 探测。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def main():
    port, custom_dir, open_browser = parse_args(sys.argv)

    # 端口被占用时自动往后找，双击启动不会因为上一次没关干净而失败
    server = None
    start_port = port
    for candidate in range(start_port, start_port + 20):
        if not port_free(candidate):
            continue
        try:
            server = ThreadingHTTPServer(("0.0.0.0", candidate), Handler)
            port = candidate
            break
        except OSError:
            continue
    if server is None:
        print(f"  端口 {start_port}-{start_port + 19} 都被占用，换个端口重试：python fileshare.py 9000")
        return
    if port != start_port:
        print(f"  ℹ 端口 {start_port} 已被占用（可能上一次的服务还在跑），本次改用 {port}")

    bootstrap_server(server, port, cli_dir=custom_dir, addrs=detect_addresses(port))

    print("=" * 62)
    print("  局域网传文件服务")
    print("=" * 62)
    if server.mode == "custom":
        print(f"  保存目录 : {server.cfg.get('dir')}")
    else:
        print("  保存位置 : 临时中转")
        print(f"  中转目录 : {server.relay_dir}")
    print(f"  保留策略 : {RETENTION.get(server.retention, ('', 0))[0]}")
    if server.degraded:
        print(f"  ⚠ {server.degraded}")
    print(f"  监听端口 : {port}")
    print()
    if server.addrs:
        print("  手机扫码 / 手动访问:")
        for a in server.addrs:
            print(f"    {a['url']}   ({a['desc'][:38]})")
    else:
        print("  ⚠ 没检测到可用地址，请先连上手机热点")
    print()
    print(f"  电脑端页面: http://127.0.0.1:{port}/?view=desktop")
    print("  目录可在页面里改，Ctrl+C 停止服务")
    print("=" * 62)
    sys.stdout.flush()

    threading.Thread(target=sweeper, args=(server,), daemon=True).start()

    if open_browser:
        try:
            webbrowser.open(f"http://127.0.0.1:{port}/?view=desktop")
        except Exception:
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
