# server.py - ComfyUI 稳定服务（HTTP API）
# 常驻监视 XDN 状态 + 待机 + 任务触发开机 + 生图/生视频 + 目录管理
import http.server
import json
import os
import sys
import time
import threading
import shutil
import subprocess
import urllib.request
import urllib.error
import urllib.parse
import base64
import uuid
from datetime import datetime

import config
import template_engine
from xdn_client import XDNStatus, ComfyUIGenerator

# [2026-10-26] 产物扩展名 → 浏览器可直接预览的 Content-Type。
# /view 用它修正上游的 octet-stream（否则一点就下载），/view 的本地兜底分支也复用它，
# 所以提到模块级，别再写成函数内局部变量（异常分支里取不到）。
_INLINE_CT = {
    # 图片
    'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
    'webp': 'image/webp', 'gif': 'image/gif', 'bmp': 'image/bmp',
    'avif': 'image/avif', 'svg': 'image/svg+xml',
    # 音乐 / 音频
    'flac': 'audio/flac', 'mp3': 'audio/mpeg', 'wav': 'audio/wav',
    'ogg': 'audio/ogg', 'm4a': 'audio/mp4', 'aac': 'audio/aac',
    # 视频
    'mp4': 'video/mp4', 'webm': 'video/webm',
    'mov': 'video/quicktime', 'mkv': 'video/x-matroska',
}

# 上游 output 已按媒体类型分子目录（img/video/audio）。/view 拿到不带 subfolder 的
# 旧链接时按扩展名补猜一次，历史链接不至于 404。
_EXT_SUBDIR = {
    'png': 'img', 'jpg': 'img', 'jpeg': 'img', 'webp': 'img', 'gif': 'img',
    'bmp': 'img', 'avif': 'img', 'svg': 'img',
    'mp4': 'video', 'webm': 'video', 'mov': 'video', 'mkv': 'video',
    'mp3': 'audio', 'wav': 'audio', 'flac': 'audio', 'ogg': 'audio',
    'm4a': 'audio', 'aac': 'audio',
}

# [2026-10-26] /preview 网页预览页模板。用占位符 replace 拼装（不用 % 格式化）：
# 页面里 CSS/JS 的百分号极多，走 % 拼接要逐个写 %%，改一次页面就踩一次坑。
# 占位符：{{TITLE}} {{PLAYER}} {{HINT}} {{NAME}} {{KIND}} {{DL}}
_PREVIEW_HTML = r'''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{TITLE}}</title><style>
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:#0f1115;color:#e8eaed;
font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{min-height:100vh;display:flex;flex-direction:column;align-items:center;
justify-content:center;padding:24px 16px 40px}
.card{max-width:min(1200px,96vw);width:100%;background:#171a21;border:1px solid #262b36;
border-radius:14px;padding:16px;box-shadow:0 8px 32px rgba(0,0,0,.45)}
.stage{display:flex;align-items:center;justify-content:center;min-height:200px}
.stage img,.stage video{max-width:100%;max-height:78vh;border-radius:10px;display:block}
.stage audio{width:min(620px,100%)}
.zoomable{cursor:zoom-in;transition:filter .15s ease,transform .15s ease}
.zoomable:hover{filter:brightness(1.07)}
.hint{margin-top:10px;text-align:center;color:#7f8899;font-size:12px;letter-spacing:.2px}
.meta{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:14px;
padding-top:14px;border-top:1px solid #262b36}
.name{flex:1 1 240px;word-break:break-all;font-weight:600;color:#fff}
.tag{background:#202634;color:#8ab4f8;border-radius:999px;padding:2px 10px;font-size:12px}
.btn{display:inline-block;text-decoration:none;background:#1a73e8;color:#fff;
padding:8px 16px;border-radius:8px;font-weight:600}
.btn:hover{background:#1765cc}
.unknown{color:#f0a04b}
/* ── 放大层 ── */
#ov{position:fixed;inset:0;z-index:9999;display:none;background:rgba(6,8,12,.95);
overflow:hidden;touch-action:none}
#ov.on{display:block}
#ovStage{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
overflow:hidden;cursor:zoom-out}
#ovImg{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);
transform-origin:center center;max-width:none;max-height:none;border-radius:6px;
box-shadow:0 20px 64px rgba(0,0,0,.7);cursor:grab;user-select:none;
-webkit-user-drag:none;will-change:transform}
#ovImg.dragging{cursor:grabbing}
#ovClose{position:absolute;top:16px;right:18px;width:40px;height:40px;border:none;
border-radius:50%;background:rgba(255,255,255,.16);color:#fff;font-size:22px;
line-height:1;cursor:pointer;z-index:2}
#ovClose:hover{background:rgba(255,255,255,.3)}
#ovBar{position:absolute;left:0;right:0;bottom:0;display:flex;gap:8px;align-items:center;
justify-content:center;flex-wrap:wrap;padding:14px 12px;
background:linear-gradient(transparent,rgba(0,0,0,.72));color:#cfd5e2;font-size:13px}
#ovBar button{background:rgba(255,255,255,.14);color:#fff;border:none;border-radius:8px;
padding:6px 12px;font-size:14px;cursor:pointer}
#ovBar button:hover{background:rgba(255,255,255,.26)}
.pct{min-width:56px;text-align:center;font-variant-numeric:tabular-nums;color:#fff}
.tip{opacity:.6}
@media (max-width:620px){.hint{display:none}.tip{display:none}}
</style></head><body>
<div class="wrap"><div class="card">
<div class="stage">{{PLAYER}}</div>
<div class="hint">{{HINT}}</div>
<div class="meta"><span class="name">{{NAME}}</span>
<span class="tag">{{KIND}}</span>
<a class="btn" href="{{DL}}">下载原文件</a></div>
</div></div>
<div id="ov" role="dialog" aria-label="放大预览">
<div id="ovStage"><img id="ovImg" alt=""></div>
<button id="ovClose" aria-label="关闭" title="关闭（Esc）">&times;</button>
<div id="ovBar">
<button id="ovOut" title="缩小">&minus;</button>
<span class="pct" id="ovPct">100%</span>
<button id="ovIn" title="放大">+</button>
<button id="ovFit" title="恢复适应窗口">适应</button>
<button id="ovReal" title="按原始像素显示">1:1</button>
<span class="tip">滚轮缩放 · 拖动平移 · 双击复位 · Esc 关闭</span>
</div></div>
<script>
(function(){
  var pv=document.getElementById('pvImg');
  if(!pv) return;
  var ov=document.getElementById('ov'), st=document.getElementById('ovStage'),
      oi=document.getElementById('ovImg'), pct=document.getElementById('ovPct');
  var s=1, tx=0, ty=0, fitK=1, opened=false;
  function apply(){
    oi.style.transform='translate(-50%,-50%) translate('+tx+'px,'+ty+'px) scale('+s+')';
    pct.textContent=Math.round(s*100)+'%';   /* 100% = 适应窗口；点「1:1」才会跳到原始像素倍数 */
  }
  /* 等比适应视口；fitK = 显示尺寸/原始像素，用来让「1:1」按钮和百分比是真实像素口径 */
  function fit(){
    var nw=oi.naturalWidth||1, nh=oi.naturalHeight||1;
    var vw=window.innerWidth*0.94, vh=(window.innerHeight-110)*0.94;
    var k=Math.min(vw/nw, vh/nh, 1);
    fitK=k;
    oi.style.width=Math.round(nw*k)+'px';
    oi.style.height=Math.round(nh*k)+'px';
    s=1; tx=0; ty=0; apply();
  }
  function zoomAt(ns, cx, cy){
    ns=Math.min(10, Math.max(0.1, ns));
    var r=st.getBoundingClientRect();
    var mx=(cx===undefined? r.left+r.width/2 : cx)-r.left-r.width/2;
    var my=(cy===undefined? r.top+r.height/2 : cy)-r.top-r.height/2;
    var k=ns/s;
    tx=mx*(1-k)+tx*k;
    ty=my*(1-k)+ty*k;
    s=ns; apply();
  }
  function open(){
    if(opened) return;
    opened=true;
    oi.src=pv.currentSrc||pv.src;
    ov.classList.add('on');
    document.body.style.overflow='hidden';
    if(oi.complete && oi.naturalWidth>0) fit(); else oi.onload=fit;
  }
  function close(){
    opened=false;
    ov.classList.remove('on');
    document.body.style.overflow='';
  }
  pv.addEventListener('click', open);
  document.getElementById('ovClose').addEventListener('click', close);
  st.addEventListener('click', function(e){
    if(e.target===ov||e.target===st) close();   /* 点黑边收回；点图本身不关（防拖动误触） */
  });
  document.addEventListener('keydown', function(e){
    if(!opened) return;
    if(e.key==='Escape'){ close(); return; }
    if(e.key==='+'||e.key==='='){ zoomAt(s*1.25); }
    if(e.key==='-'||e.key==='_'){ zoomAt(s/1.25); }
    if(e.key==='0'){ s=1;tx=0;ty=0;apply(); }
  });
  /* 滚轮：以鼠标位置为锚点缩放（鼠标下的那个像素不动） */
  st.addEventListener('wheel', function(e){
    if(!opened) return;
    e.preventDefault();
    zoomAt(e.deltaY<0 ? s*1.18 : s/1.18, e.clientX, e.clientY);
  }, {passive:false});
  /* 拖动平移（pointer 统一鼠标/触摸/笔） */
  var dragging=false, lx=0, ly=0, moved=false;
  oi.addEventListener('pointerdown', function(e){
    if(!opened) return;
    dragging=true; moved=false; lx=e.clientX; ly=e.clientY;
    oi.classList.add('dragging');
    try{ oi.setPointerCapture(e.pointerId); }catch(_){}
  });
  oi.addEventListener('pointermove', function(e){
    if(!dragging) return;
    var dx=e.clientX-lx, dy=e.clientY-ly;
    if(Math.abs(dx)+Math.abs(dy)>2) moved=true;
    tx+=dx; ty+=dy; lx=e.clientX; ly=e.clientY;
    apply();
  });
  function endDrag(){ if(!dragging) return; dragging=false; oi.classList.remove('dragging'); }
  oi.addEventListener('pointerup', endDrag);
  oi.addEventListener('pointercancel', endDrag);
  /* 双击：放大↔复位 */
  oi.addEventListener('dblclick', function(e){
    e.preventDefault();
    if(s>1.02){ s=1;tx=0;ty=0;apply(); } else { zoomAt(2.2, e.clientX, e.clientY); }
  });
  /* 双指捏合（手机走 tailscale 也能用） */
  var pd=0, ps=1;
  function dist(t){ var dx=t[0].clientX-t[1].clientX, dy=t[0].clientY-t[1].clientY;
    return Math.sqrt(dx*dx+dy*dy); }
  st.addEventListener('touchstart', function(e){
    if(e.touches.length===2){ pd=dist(e.touches); ps=s; dragging=false;
      oi.classList.remove('dragging'); }
  }, {passive:true});
  st.addEventListener('touchmove', function(e){
    if(e.touches.length===2 && pd>0){
      e.preventDefault();
      var cx=(e.touches[0].clientX+e.touches[1].clientX)/2;
      var cy=(e.touches[0].clientY+e.touches[1].clientY)/2;
      zoomAt(ps*dist(e.touches)/pd, cx, cy);
    }
  }, {passive:false});
  st.addEventListener('touchend', function(e){
    if(e.touches.length<2) pd=0;
  }, {passive:true});
  document.getElementById('ovIn').addEventListener('click', function(){ zoomAt(s*1.25); });
  document.getElementById('ovOut').addEventListener('click', function(){ zoomAt(s/1.25); });
  document.getElementById('ovFit').addEventListener('click', function(){ s=1;tx=0;ty=0;apply(); });
  document.getElementById('ovReal').addEventListener('click', function(){ zoomAt(1/fitK); });
  window.addEventListener('resize', function(){
    if(opened && s<1.02){ fit(); }
  });
})();
</script>
</body></html>'''

# 全局
status = XDNStatus()
generator = ComfyUIGenerator(status)

# 输出文件映射：任务 id -> 本地文件路径
OUTPUTS = {}

# [2026-10-04 CDTV] 火山 Ark v3 视频任务协议兼容层（CDTV 即梦桌面壳的视频模型只认 ark task 格式）：
# POST /api/v3/contents/generations/tasks → {id}，GET 同路径/{id} 轮询 status+content.video_url。
# 任务在本机线程里跑 H3（gen_video / gen_video_ref2v），产物经 /output/<file> 供 CDTV 下载。
ARK_JOBS = {}
ARK_LOCK = threading.Lock()

# 任务历史（磁盘持久化，重启不丢失；最多 15 条，新顶旧）
# 每项: {id, type: image|video, prompt, task_id, file, ts, ok}
TASKS = []
MAX_TASKS = 15

# mijia 状态缓存（模块级，线程共享）
_MIJIA_CACHE = None
_MIJIA_CACHE_TS = 0
_POWER_ON_SINCE = None  # XDN 开机时刻（epoch 秒，检测到 power_on=true 时记录，false 清零）
LAST_BOOT = 0  # 最近一次 ensure_xdn_ready 的开机等待秒数（0=已开机）
_PSTAT_CACHE = None
_PSTAT_CACHE_TS = 0

# ---------- 目录管理 ----------


def _randomize_seeds(api, pin=None):
    """[2026-10-05] 音乐模板种子焊死会导致每次出同一首（minimax/ace seed=42）——提交前随机化所有 seed 输入。
    pin（body.seed）显式指定时钉死该值（复刻旧单用，如 #16 的 42）。"""
    import random as _rnd
    try:
        pin_v = int(pin) if pin not in (None, '') else None
    except (TypeError, ValueError):
        pin_v = None
    try:
        for _n in (api.values() if isinstance(api, dict) else []):
            if isinstance(_n, dict) and isinstance(_n.get('inputs'), dict) and 'seed' in _n['inputs']:
                _n['inputs']['seed'] = pin_v if pin_v is not None else _rnd.randint(1, 2**31 - 1)
    except Exception as e:
        print('[audio] seed 处理失败（保持原值）:', e, flush=True)
    return api

def _strip_negations(style_text):
    """[2026-10-05] 音乐模型无否定语义："不要电子，不要rap" 的 rap 会作为 token 进条件→说唱感。
    曲风关键词里的"不要X"短语一律剥离，只留正向描述。"""
    import re as _re
    t = str(style_text or '')
    # 整个"不要X"短句连标点一起删（X 到下一个分隔符为止），避免否定词残段回渗
    t = _re.sub(r'[，,、；;]?\s*不要[^，。；;、\n]*', '', t)
    t = _re.sub(r'[，,、；;]{2,}', '，', t).strip(' ，,、；;.')
    return t

def _split_style_lyrics(text, instructions=None):
    """[2026-10-04 CDTV/BeefTV] 画布既定格式 "[曲风关键词] 歌词正文"：方括号进曲风槽（caption/
    style_prompt/tags 需要短关键词，混入长歌词会稀释编曲控制），其余进歌词槽。
    instructions（BeefTV 节点声音指令）仍最高优先。无方括号时全文兜底。"""
    import re as _re
    t = str(text or '')
    m = _re.search(r'\[([^\]]{1,80})\]', t)
    if m:
        style = m.group(1).strip()
        rest = (t[:m.start()] + ' ' + t[m.end():]).strip()
        # 余文为空 = 纯器乐意图：歌词槽置空，不回退原文（否则括号会被唱出来）
        return (instructions or _strip_negations(style) or t), rest
    # [2026-10-05] 实验B 格式：首段短关键词 + 空行 + 歌词正文。
    # 🔴 不能见空行就切：多段歌词的诗第一段会被误当曲风吃掉（实测四段诗翻车）。
    # 守卫：首段 ≤60 字 且 含音乐词汇（乐器/人声/节拍 或英文音乐词）才切。
    parts = _re.split(r'\r?\n\s*\r?\n', t, maxsplit=1)
    if len(parts) == 2 and 0 < len(parts[0].strip()) <= 60 and _re.search(
            r'鼓|二胡|古筝|弦乐|琴|笛|箫|唢呐|贝斯|吉他|鼓点|节拍|BPM|慢板|快板|男声|女声|和声|独唱|合唱|演唱|vocal|drum|guitar|violin|piano|bass|erhu|guzheng|orchestral|instrumental|ballad|folk|rap|pop|rock|jazz',
            parts[0], _re.I):
        return (instructions or _strip_negations(parts[0].strip())), parts[1].strip()
    return (instructions or _strip_negations(t)), t

def _ensure_ace_sections(lyric_text):
    """[2026-10-05 实测定案] ACE-Step 1.5 歌词必须带段落标签才出人声（无标签=纯伴奏，
    XDN 能跑单实证 [第1节]/[合唱] 格式）。用户没写标签时自动按段落包上；已有标签原样放行。"""
    import re as _re3
    t = str(lyric_text or '').strip()
    if not t or _re3.search(r'^\s*\[[^\]]{1,12}\]\s*$', t, _re3.M):
        return t
    stanzas = [s.strip() for s in _re3.split(r'\n\s*\n', t) if s.strip()]
    if len(stanzas) <= 1:
        # [2026-10-05 修正] 整段无空行的歌词：只包一个 [第1节]，不逐行强切主副歌
        # （逐行切会把歌唱散——d35f1f6b 实测教训）
        return '[第1节]\n' + t
    labels = ['[第1节]', '[合唱]', '[第2节]', '[合唱]', '[桥梁]']
    out = []
    for i, s in enumerate(stanzas):
        tag = labels[i] if i < len(labels) else ('[合唱]' if i % 2 == 1 else '[第%d节]' % (i // 2 + 1))
        out.append(tag + '\n' + s)
    return '\n'.join(out)

def _apply_audio_duration(api, lyric_text, body=None, style_text=None):
    """[2026-10-27 老大令] 出歌一律按「唱完整首」算时长，禁止出短歌。

    旧策略（2026-10-05）三个坑，全部废弃：
    1) 按 3字/秒 估算且封顶 150s —— 中速人声实际 2~2.5 字/秒，长歌词必然被截在半句；
    2) AR 模型（YuE2）虽走 EOS，却把估算值也算进 max_duration，保险给 240s，长歌被硬顶；
    3) body.duration 显式值优先 —— 派工单里随手写个"60秒"就把整首歌砍成小样。

    新策略：
    - AR 模型（YuE2，EOS 自停）：**不写秒数**，只把 max_duration 抬到 600s 当保险，唱完自停；
    - 定长模型（ACE-Step / StableAudio3，无 EOS）：按实测拟合 34.8 + 0.96×字数（再 ×1.05 余量）算足，上限 480s；
    - 带歌词的歌：body.duration 只能往上抬（取 max），不许把歌砍短；纯音乐/BGM 才尊重显式值。
    """
    import re as _re2
    nodes = [n for n in (api.values() if isinstance(api, dict) else []) if isinstance(n, dict)]
    is_ar = any(isinstance(n.get('inputs'), dict) and 'max_duration' in n['inputs'] for n in nodes) \
        or any(str(n.get('class_type', '')).startswith('YuE2') for n in nodes)
    _is_ace = any(str(n.get('class_type', '')).startswith('EmptyAceStep') for n in nodes)
    # 有效歌词字数（去掉 [Verse]/[Chorus] 这类段落标签和空白）
    _plain = _re2.sub(r'\[[^\]]{1,20}\]|\s', '', str(lyric_text or ''))
    chars = len(_plain)
    has_vocal = chars > 0
    # [2026-10-27 实测校准] 旧公式「3 字/秒」是快歌速率，慢板差 3 倍。
    # 两样本精确拟合（47 字→79.96s、148 字→176.96s）：时长 ≈ 34.8 + 0.96 × 字数，
    # 这里再乘 1.05 留 5% 余量（定长模型宁可多几秒静音，也不许把歌截断）。
    need = (round((34.8 + 0.96 * chars) * 1.05)) if has_vocal else 0.0
    explicit = 0.0
    if body:
        try:
            explicit = float(body.get('duration') or body.get('seconds') or 0)
        except (TypeError, ValueError):
            explicit = 0.0
    _AR_MAX, _FIXED_MAX = 600.0, 480.0
    if is_ar:
        # 只算保险上限，不写死秒数（YuE2 的 seconds 是 max_duration 连线，写死=硬限时）
        sec = max(explicit, need, 60.0)
        cap = float(min(_AR_MAX, max(300.0, sec + 60)))
    else:
        if explicit > 0 and not has_vocal:
            sec = explicit                    # 纯音乐/BGM 尊重显式时长
        else:
            sec = max(need, explicit, 60.0 if _is_ace else 30.0)
        sec = float(min(_FIXED_MAX, sec))
        cap = float(min(_AR_MAX, max(sec + 60, 300.0)))   # 模板若同时带 max_duration 也一并抬
    print('[audio/duration] ar=%s ace=%s chars=%d vocal=%s explicit=%.0f -> sec=%.0f cap=%.0f'
          % (is_ar, _is_ace, chars, has_vocal, explicit, sec, cap), flush=True)
    for _n in nodes:
        if not isinstance(_n.get('inputs'), dict):
            continue
        for _k, _v in _n['inputs'].items():
            if _v is None or isinstance(_v, list):
                continue
            if _k in ('seconds', 'duration'):
                # AR 模型不写秒数（否则等于硬限时，长歌半句断）
                if not is_ar:
                    _n['inputs'][_k] = sec
            elif _k == 'max_duration':
                _n['inputs'][_k] = cap
            elif _k == 'language' and str(_v).lower() in ('en', 'english') \
                    and any('\u4e00' <= c <= '\u9fff' for c in str(lyric_text or '')):
                # [2026-10-05] ACE-Step 模板 language=en 写死：中文歌词自动切 zh
                _n['inputs'][_k] = 'zh'
            elif _k == 'bpm' and style_text:
                # [2026-10-05] 风格句里写「95 BPM」自动提取节拍（ACE-Step 用）
                mb = _re2.search(r'(\d{2,3})\s*(?:bpm|BPM|节拍)', str(style_text))
                if mb:
                    _n['inputs'][_k] = int(mb.group(1))
    return api

def _add_lora_knobs(params, body):
    """[2026-10-28] Z-Image 三旋钮：把请求体里的 lora_fqwz / lora_nipp / lora_baipi
    透传进模板注入参数。只认这三个键，缺省不传 = 用模板内置强度。

    语义见 skills/comfyui-ops/references/zimage.md：
      FQWZ 管细节量（甜点 0.65）、nipp 管五官立体（0.5）、白皮管漂白（默认 0，上限 0.3）
    """
    for _k in ('lora_fqwz', 'lora_nipp', 'lora_baipi'):
        _v = body.get(_k)
        if _v is not None:
            try:
                params[_k] = float(_v)
            except (TypeError, ValueError):
                pass
    return params


# [2026-10-28 老大令] z-image 架构高分辨率会**结构性崩坏**，不是模糊是重影/分身。
# 实测（同词同 seed，逐张人工确认）：
#   2048x1152 (2.36MP 16:9) ✅   2304x1296 (2.99MP 16:9) ✅
#   2048x1536 (3.15MP 4:3)  ✅   1536x2048 (3.15MP 3:4)  ✅   2048x2048 (4.19MP 1:1) ✅
#   2560x1440 (3.69MP 16:9) ❌ 3/3 右缘冒出第二个人影
#   3840x2160 (8.29MP 16:9) ❌ 2/2 右 2/3 大面积模糊重影
# 规律：宽幅（宽高比≥1.7）比方形/竖版更早崩，故宽幅另受单边 2304 约束。
_ZIMG_SAFE_MP = 4.2        # 总像素上限（2048x2048=4.19MP 实测正常，必须放行）
_ZIMG_WIDE_RATIO = 1.7     # 宽/高 达到此值算宽幅
_ZIMG_WIDE_MAX_SIDE = 2304  # 宽幅单边上限


def _clamp_zimage_size(w, h):
    """z-image 超安全区时等比降到上限。返回 (w, h, warn或None)。
    为什么降级而不是 400：上游 agent 拿到 400 会卡死重试，降级至少给一张能用的图。"""
    try:
        w, h = int(w), int(h)
    except (TypeError, ValueError):
        return w, h, None
    if w <= 0 or h <= 0:
        return w, h, None
    mp = w * h / 1e6
    ratio = max(w, h) / min(w, h)
    cap_mp = _ZIMG_SAFE_MP
    if ratio >= _ZIMG_WIDE_RATIO:
        long_side, short_side = (w, h) if w >= h else (h, w)
        wide_cap = _ZIMG_WIDE_MAX_SIDE * (_ZIMG_WIDE_MAX_SIDE / ratio) / 1e6
        cap_mp = min(cap_mp, wide_cap)
    if mp <= cap_mp:
        return w, h, None
    scale = (cap_mp / mp) ** 0.5
    nw = max(64, int(w * scale) // 8 * 8)
    nh = max(64, int(h * scale) // 8 * 8)
    warn = (f'z-image 不支持 {w}x{h}（{mp:.1f}MP，实测该尺寸会出重影/分身），'
            f'已自动降到 {nw}x{nh}（{nw*nh/1e6:.1f}MP）。需要更大尺寸请改用 qwen-image-2.1。')
    print(f'[zimage-clamp] {w}x{h}({mp:.1f}MP) -> {nw}x{nh} ratio={ratio:.2f}', flush=True)
    return nw, nh, warn


def make_run_dir(kind='img'):
    """返回固定输出目录（图片 runs/img、视频 runs/video），不按日期分类"""
    sub = 'img' if kind == 'img' else ('audio' if kind == 'audio' else 'video')
    d = os.path.join(config.RUNS_DIR, sub)
    os.makedirs(d, exist_ok=True)
    return d

def cleanup_runs():
    """清理策略 [2026-10-26 改，老大定 3 天]：
    - 任务历史引用的文件永不清理（预览不破损）；
    - 文件已缺失的任务记录移除（避免历史显示破损图标）；
    - runs/ 全树递归扫描（含 img/openai、audio 子目录与历史遗留目录），
      未被任何任务引用的孤儿文件超过 RUN_TTL_SECONDS（3 天）删除；
    - tasks.json / prompt_hist.json 白名单永不删；清完回收空目录。"""
    now = time.time()
    global TASKS
    keep = set()
    valid = []
    for t in TASKS:
        f = t.get('file')
        if f:
            keep.add(os.path.normpath(f))
            if os.path.exists(f):
                valid.append(t)
            else:
                print(f'[cleanup] 移除文件缺失的任务记录: {t.get("task_id", "")}', flush=True)
        else:
            valid.append(t)
    if len(valid) != len(TASKS):
        TASKS = valid
        _save_tasks()
    root = config.RUNS_DIR
    protect = {'tasks.json', 'prompt_hist.json', 'xdn_alias.json'}
    for dp, _dns, fns in os.walk(root):
        for name in fns:
            if name in protect:
                continue
            p = os.path.join(dp, name)
            try:
                if os.path.isfile(p) and os.path.normpath(p) not in keep \
                        and now - os.path.getmtime(p) > config.RUN_TTL_SECONDS:
                    os.remove(p)
                    print(f'[cleanup] 删除孤儿文件: {p}', flush=True)
            except Exception:
                pass
    for dp, _dns, _fns in os.walk(root, topdown=False):
        if dp != root and not os.listdir(dp):
            try:
                os.rmdir(dp)
            except Exception:
                pass

def cleanup_loop():
    while True:
        try:
            cleanup_runs()
        except Exception as e:
            print(f'[cleanup] 错误: {e}', flush=True)
        # 🔴 不清理上游 ComfyUI 的 output/temp：老大 2026-10-26 明确要求保留，
        #    他要在 ComfyUI 原生界面里翻看历史产物。
        time.sleep(3600)  # 每小时清一次

# ---------- 产物规格探测（真实宽高 / 时长）----------
# [2026-10-27] 老大第一次点评就要求：iss 里必须写清图片分辨率、视频分辨率+时长。
# 之前 /generate 只回文件名，agent 想写也没数据、只能瞎猜 → 帖子信息永远不全。
# 这里落盘后真读一次规格，跟着响应和任务历史一起回出去。
_FFPROBE = None
_MEDIA_META = {}  # path -> ((mtime, size), meta) 缓存，避免重复探测同一个文件


def _ffprobe_bin():
    """找 ffprobe：先 PATH，再常见安装位置（nssm 服务的 PATH 和登录会话不一定一致）。"""
    global _FFPROBE
    if _FFPROBE is not None:
        return _FFPROBE or None
    _FFPROBE = shutil.which('ffprobe') or ''
    if not _FFPROBE:
        for _c in (r'C:\Users\oadan\AppData\Local\Microsoft\WinGet\Links\ffprobe.exe',
                   r'C:\ffmpeg\bin\ffprobe.exe',
                   r'C:\Program Files\ffmpeg\bin\ffprobe.exe'):
            if os.path.exists(_c):
                _FFPROBE = _c
                break
    return _FFPROBE or None


def _png_size(path):
    """不依赖外部程序兜底读 PNG 宽高（ffprobe 缺失时仍能出分辨率）。"""
    try:
        with open(path, 'rb') as f:
            h = f.read(33)
        if h[:8] == b'\x89PNG\r\n\x1a\n' and h[12:16] == b'IHDR':
            import struct
            w, ht = struct.unpack('>II', h[16:24])
            return int(w), int(ht)
    except Exception:
        pass
    return None


def probe_media(path):
    """读产物真实规格，返回 {'width','height','duration'}（拿不到的键不出现）。
    图片/视频给宽高+时长，音乐给时长。失败返回空 dict，绝不影响主流程。"""
    if not path or not os.path.exists(path):
        return {}
    key = None
    try:
        st = os.stat(path)
        key = (st.st_mtime, st.st_size)
        hit = _MEDIA_META.get(path)
        if hit and hit[0] == key:
            return hit[1]
    except Exception:
        key = None
    meta = {}
    exe = _ffprobe_bin()
    if exe:
        try:
            r = subprocess.run([exe, '-v', 'error',
                                '-show_entries', 'stream=width,height,duration',
                                '-show_entries', 'format=duration',
                                '-of', 'json', path],
                               capture_output=True, text=True, timeout=25)
            d = json.loads(r.stdout or '{}') or {}
            for s in (d.get('streams') or []):
                if s.get('width') and s.get('height'):
                    meta['width'] = int(s['width'])
                    meta['height'] = int(s['height'])
                    break
            dur = None
            for s in (d.get('streams') or []):
                if s.get('duration'):
                    try:
                        dur = float(s['duration'])
                        break
                    except Exception:
                        pass
            if dur is None:
                try:
                    dur = float((d.get('format') or {}).get('duration') or 0) or None
                except Exception:
                    dur = None
            if dur and dur > 0:
                meta['duration'] = round(dur, 2)
        except Exception as e:
            print(f'[probe] ffprobe 失败 {os.path.basename(path)}: {e}', flush=True)
    if not meta.get('width'):
        sz = _png_size(path)
        if sz:
            meta['width'], meta['height'] = sz
    if key:
        _MEDIA_META[path] = (key, meta)
    return meta


def add_task(ttype, prompt, task_id, file, ok=True, error='', tpl='', xdn_file=''):
    """记录任务到历史（磁盘持久化 runs/tasks.json，重启不丢失；最多 15 条，新顶旧）
    tpl: 模板文件名（前端靠这个显示工作流名，不依赖产物文件名）
    width/height/duration: 产物真实规格（probe_media 读出，前端和 agent 都要用）
    xdn_file: 上游原始文件名。音频落盘会重命名成 mu_/vd_<hex>，但对外交付的链接
              历史上一直用上游原名（如 YuE2_00002.flac）→ 上游一离线 /view 就 404。
              记下来让 /view 能按上游名反查本机文件（2026-10-27 老大报「音乐无法播放」）"""
    global TASKS, XDN_ALIAS
    _meta = probe_media(file) if (ok and file) else {}
    TASKS.insert(0, {
        'id': f'{int(time.time()*1000)}-{task_id}',
        'type': ttype, 'prompt': prompt[:200], 'task_id': task_id,
        'file': file, 'ts': time.strftime('%H:%M:%S'), 'ok': ok, 'error': error,
        'tpl': tpl, 'xdn_file': xdn_file or '',
        'width': _meta.get('width'), 'height': _meta.get('height'),
        'duration': _meta.get('duration'),
    })
    if len(TASKS) > MAX_TASKS:
        TASKS = TASKS[:MAX_TASKS]
    _save_tasks()
    # 上游原名持久映射（不受 15 条窗口限制，历史交付链接长期可开）
    if xdn_file and file:
        _base = os.path.basename(file)
        if XDN_ALIAS.get(xdn_file) != _base:
            XDN_ALIAS[xdn_file] = _base
            _save_xdn_alias()


def _save_tasks():
    """持久化任务历史到磁盘"""
    try:
        os.makedirs(config.RUNS_DIR, exist_ok=True)
        with open(os.path.join(config.RUNS_DIR, 'tasks.json'), 'w', encoding='utf-8') as f:
            json.dump(TASKS, f, ensure_ascii=False)
    except Exception as e:
        print(f'[tasks] 保存失败: {e}', flush=True)


# ── 上游原名 → 本机文件名 的持久索引（2026-10-27 老大报「音乐无法播放」）──
# 音频落盘重命名成 mu_/vd_<hex>，但对外交付链接一直用上游原名（YuE2_00002.flac）。
# tasks.json 只留 MAX_TASKS(15) 条，老任务被挤掉后 /view 就反查不到了 → 链接必断。
# 这份索引不跟任务滚动清理，只存「名字映射」，不存任何文件副本。
XDN_ALIAS_FILE = os.path.join(config.RUNS_DIR, 'xdn_alias.json')
XDN_ALIAS = {}


def _load_xdn_alias():
    global XDN_ALIAS
    try:
        if os.path.exists(XDN_ALIAS_FILE):
            with open(XDN_ALIAS_FILE, encoding='utf-8') as f:
                d = json.load(f)
            if isinstance(d, dict):
                XDN_ALIAS = d
                print(f'[xdn_alias] 已加载 {len(d)} 条上游名映射', flush=True)
    except Exception as e:
        print(f'[xdn_alias] 加载失败: {e}', flush=True)
    # 从任务历史补种（索引首次创建 / 上次异常退出时，历史条目的映射不能丢）
    try:
        n = 0
        for t in TASKS:
            xf = t.get('xdn_file') or ''
            lf = t.get('file') or ''
            if xf and lf and xf not in XDN_ALIAS:
                XDN_ALIAS[xf] = os.path.basename(lf)
                n += 1
        if n:
            _save_xdn_alias()
            print(f'[xdn_alias] 从任务历史补种 {n} 条', flush=True)
    except Exception as e:
        print(f'[xdn_alias] 补种失败: {e}', flush=True)


def _save_xdn_alias():
    try:
        os.makedirs(config.RUNS_DIR, exist_ok=True)
        tmp = XDN_ALIAS_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(XDN_ALIAS, f, ensure_ascii=False, indent=1)
        os.replace(tmp, XDN_ALIAS_FILE)
    except Exception as e:
        print(f'[xdn_alias] 保存失败: {e}', flush=True)


def _load_tasks():
    """启动时从磁盘加载任务历史"""
    global TASKS
    try:
        p = os.path.join(config.RUNS_DIR, 'tasks.json')
        if os.path.exists(p):
            with open(p, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    TASKS = loaded[:MAX_TASKS]
    except Exception as e:
        print(f'[tasks] 加载失败: {e}', flush=True)


# ── 出歌任务台账：按 prompt_id 查结果（2026-10-27 老大令）──
# /v1/audio/generations 是异步接口，旧版只回 prompt_id，agent 不知道去哪查结果，
# 只能重复提交 → OAD-159 同一首跑 3 遍。这里给每个 pid 建台账：
#   GET /v1/audio/generations/{pid} 直接回 status / 文件名 / 规格 / 预览链接。
# 台账持久化（重启后老 pid 仍可查），只留最近 300 条，不存文件副本。
AUDIO_JOBS = {}
AUDIO_JOBS_FILE = os.path.join(config.RUNS_DIR, 'audio_jobs.json')
_AUDIO_LOCK = threading.Lock()
AUDIO_JOBS_MAX = 300


def _load_audio_jobs():
    global AUDIO_JOBS
    try:
        if os.path.exists(AUDIO_JOBS_FILE):
            with open(AUDIO_JOBS_FILE, encoding='utf-8') as f:
                d = json.load(f)
            if isinstance(d, dict):
                for k, v in d.items():
                    if isinstance(v, dict):
                        v.pop('_finalizing', None)
                        v.setdefault('status', 'unknown')
                        AUDIO_JOBS[k] = v
                print(f'[audio_jobs] 已加载 {len(AUDIO_JOBS)} 条', flush=True)
    except Exception as e:
        print(f'[audio_jobs] 加载失败: {e}', flush=True)


def _save_audio_jobs():
    global AUDIO_JOBS
    try:
        with _AUDIO_LOCK:
            items = sorted(AUDIO_JOBS.items(), key=lambda kv: kv[1].get('created') or 0,
                           reverse=True)[:AUDIO_JOBS_MAX]
            dump = {k: {a: b for a, b in v.items() if not a.startswith('_')} for k, v in items}
            AUDIO_JOBS = dict(items)
        tmp = AUDIO_JOBS_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(dump, f, ensure_ascii=False)
        os.replace(tmp, AUDIO_JOBS_FILE)
    except Exception as e:
        print(f'[audio_jobs] 保存失败: {e}', flush=True)


def _audio_job_new(pid, text='', tpl='', model=''):
    with _AUDIO_LOCK:
        job = AUDIO_JOBS.get(pid) or {}
        job.update({'pid': pid, 'status': job.get('status') or 'processing',
                    'created': job.get('created') or time.time(),
                    'text': job.get('text') or str(text)[:100],
                    'template': job.get('template') or tpl,
                    'model': job.get('model') or model})
        AUDIO_JOBS[pid] = job
    _save_audio_jobs()
    return job


def _audio_job_update(pid, **kw):
    with _AUDIO_LOCK:
        job = AUDIO_JOBS.get(pid) or {'pid': pid, 'created': time.time()}
        job.update(kw)
        AUDIO_JOBS[pid] = job
    _save_audio_jobs()
    return job


def _audio_job_public(pid, job=None):
    """GET /v1/audio/generations/{pid} 的响应体：扁平、字段固定，agent 好照抄。"""
    if job is None:
        with _AUDIO_LOCK:
            job = dict(AUDIO_JOBS.get(pid) or {})
    else:
        job = dict(job)
    job.pop('_finalizing', None)
    st = job.get('status') or 'unknown'
    out = {'ok': True, 'id': pid, 'object': 'audio', 'status': st,
           'model': job.get('model') or '', 'template': job.get('template') or '',
           'created': job.get('created'),
           'elapsed': round(time.time() - job['created'], 1) if job.get('created') else None}
    if st not in ('succeeded', 'failed'):
        out['stage'] = job.get('stage') or ('running' if st == 'processing' else st)
        out['note'] = '还在生成，20~30 秒后再查一次这个地址；不要重复提交同一首歌'
    if job.get('file'):
        fn = job['file']
        out.update({
            'filename': fn,
            'url': f'https://lecoo.tailb5f10f.ts.net:8090/preview?filename={fn}&subfolder=audio&type=output',
            'url_local': f'http://127.0.0.1:8090/preview?filename={fn}&subfolder=audio&type=output',
            'local_path': job.get('local') or '',
            'xdn_file': job.get('xdn_file') or '',
            'duration': job.get('duration'),
            'size_bytes': job.get('size_bytes'),
        })
    if job.get('error'):
        out['error'] = job['error']
    return out


def _find_audio_output(outputs):
    """从 ComfyUI history.outputs 里挑第一个音频产物 {filename, subfolder, type}"""
    for node_out in (outputs or {}).values():
        if not isinstance(node_out, dict):
            continue
        for key in ('audio', 'audios'):
            arr = node_out.get(key)
            if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                if arr[0].get('filename'):
                    return arr[0]
    return None


def _finalize_audio(pid, found, text='', tpl=''):
    """把上游产物下载成本机一份（幂等：同一 pid 只落盘一次），返回台账条目。

    _record_audio_async 的后台线程和 /v1/audio/generations/{pid} 轮询都会调这里，
    用 _finalizing 标记防止两边同时下载出两份文件（2026-10-26 去重教训）。
    """
    with _AUDIO_LOCK:
        job = AUDIO_JOBS.get(pid) or {'pid': pid, 'created': time.time()}
        if job.get('file'):
            return dict(job)
        if job.get('_finalizing'):
            return dict(job)
        job['_finalizing'] = True
        job.setdefault('status', 'processing')
        job['text'] = job.get('text') or str(text)[:100]
        job['template'] = job.get('template') or tpl
        AUDIO_JOBS[pid] = job
    try:
        q = urllib.parse.urlencode({'filename': found['filename'],
                                    'subfolder': found.get('subfolder', ''),
                                    'type': found.get('type', 'output')})
        with urllib.request.urlopen(f'{config.COMFY_URL}/view?{q}', timeout=600) as r2:
            data = r2.read()
        ext = found['filename'].rsplit('.', 1)[-1].lower()
        fname = 'mu_%s.%s' % (uuid.uuid4().hex[:10],
                              ext if ext in ('mp3', 'wav', 'flac', 'ogg', 'm4a') else 'mp3')
        local = os.path.join(make_run_dir('audio'), fname)
        with open(local, 'wb') as f:
            f.write(data)
        OUTPUTS[fname] = local
        # 记上游原名：对外交付链接历史上用的是上游名（如 YuE2_00002.flac），
        # 本机却存成 mu_<hex>，上游一离线链接就废。/view 靠 xdn_file 反查（2026-10-27）
        add_task('audio', str(text or '')[:100], fname, local, ok=True, tpl=tpl,
                 xdn_file=found.get('filename') or '')
        meta = probe_media(local)
        return _audio_job_update(pid, status='succeeded', file=fname, local=local,
                                 xdn_file=found.get('filename') or '',
                                 duration=meta.get('duration'),
                                 size_bytes=os.path.getsize(local),
                                 _finalizing=False, stage='done', error='')
    except Exception as e:
        add_task('audio', str(text or '')[:100], pid, '', ok=False, error=str(e)[:200], tpl=tpl)
        return _audio_job_update(pid, status='failed', error=str(e)[:200], _finalizing=False)


def _poll_upstream_audio(pid):
    """问上游这个 pid 现在什么状态。返回 (state, payload)：
    ('done', found) / ('failed', msg) / ('processing', stage) / ('unknown', msg)"""
    try:
        with urllib.request.urlopen(f'{config.COMFY_URL}/history/{pid}', timeout=15) as r:
            h = json.load(r)
    except Exception as e:
        return 'unknown', f'上游查询失败: {str(e)[:120]}'
    if pid in h:
        st = (h[pid] or {}).get('status', {}) or {}
        if st.get('status_str') == 'error':
            return 'failed', str(st.get('messages', ''))[:300]
        found = _find_audio_output((h[pid] or {}).get('outputs'))
        if found:
            return 'done', found
        # history 里已有但没产物：可能还在收尾，也可能是引擎没吐音频
        return 'processing', 'finishing'
    try:
        with urllib.request.urlopen(f'{config.COMFY_URL}/queue', timeout=15) as r:
            q = json.load(r)
        running = [it[1] for it in (q.get('queue_running') or []) if len(it) > 1]
        pending = [it[1] for it in (q.get('queue_pending') or []) if len(it) > 1]
        if pid in running:
            return 'processing', 'running'
        if pid in pending:
            return 'processing', 'queued'
    except Exception:
        pass
    return 'unknown', '上游历史与队列里都没有这个 pid（可能被清理或网关重启过）'


def _record_audio_async(pid, text, tpl, model=''):
    """[2026-10-26 老大令] /v1/audio/generations 是异步接口：提交完立刻 return，
    只把 prompt_id 丢回客户端，所以「计算记录」里从来没有音乐。
    这里起后台线程轮询 history，出结果就下载产物 + add_task('audio')。
    [2026-10-27] 同时维护 AUDIO_JOBS 台账，供 GET /v1/audio/generations/{pid} 查询。"""
    _audio_job_new(pid, text, tpl, model)

    def _worker():
        deadline = time.time() + 3600
        while time.time() < deadline:
            time.sleep(8)
            state, payload = _poll_upstream_audio(pid)
            if state == 'done':
                _finalize_audio(pid, payload, text, tpl)
                return
            if state == 'failed':
                add_task('audio', str(text)[:100], pid, '', ok=False, error=payload, tpl=tpl)
                _audio_job_update(pid, status='failed', error=payload)
                return
            if state == 'processing' and payload in ('running', 'finishing'):
                with _AUDIO_LOCK:
                    _cur = (AUDIO_JOBS.get(pid) or {}).get('stage')
                if _cur != payload:
                    _audio_job_update(pid, stage=payload)
        add_task('audio', str(text)[:100], pid, '', ok=False, error='超时/上游无产物', tpl=tpl)
        _audio_job_update(pid, status='failed', error='超时/上游无产物（60 分钟）')

    threading.Thread(target=_worker, daemon=True).start()


# ── 提示词历史（服务器端共享，各 10 条；runs/prompt_hist.json 持久化）[2026-08-15] ──
PROMPT_HIST = {'img': [], 'vid': [], 'rev': []}
PROMPT_HIST_PATH = os.path.join(config.RUNS_DIR, 'prompt_hist.json')
HIST_MAX = 10

# ── 剪贴板图片持久化（runs/clip/；只有删除才消失，刷新/重启不丢）[2026-08-15] ──
CLIP_DIR = os.path.join(config.RUNS_DIR, 'clip')
_CLIP_SEQ = [0]


def _clip_save(data_url):
    """保存剪贴板图（base64 dataUrl）→ runs/clip/，返回文件名"""
    import base64
    os.makedirs(CLIP_DIR, exist_ok=True)
    if data_url.startswith('data:'):
        header, _, b64 = data_url.partition(',')
        raw = base64.b64decode(b64)
        ext = '.png' if 'png' in header else '.jpg'
    else:
        raw = data_url.encode('utf-8')
        ext = '.png'
    _CLIP_SEQ[0] += 1
    fname = f'clip_{int(time.time()*1000)}_{_CLIP_SEQ[0]}{ext}'
    with open(os.path.join(CLIP_DIR, fname), 'wb') as f:
        f.write(raw)
    return fname


def _load_prompt_hist():
    global PROMPT_HIST
    try:
        if os.path.exists(PROMPT_HIST_PATH):
            with open(PROMPT_HIST_PATH, 'r', encoding='utf-8') as f:
                d = json.load(f)
                if isinstance(d, dict):
                    for k in PROMPT_HIST:
                        if isinstance(d.get(k), list):
                            PROMPT_HIST[k] = d[k][:HIST_MAX]
    except Exception as e:
        print(f'[hist] 加载失败: {e}', flush=True)


def _save_prompt_hist():
    try:
        os.makedirs(config.RUNS_DIR, exist_ok=True)
        with open(PROMPT_HIST_PATH, 'w', encoding='utf-8') as f:
            json.dump(PROMPT_HIST, f, ensure_ascii=False)
    except Exception as e:
        print(f'[hist] 保存失败: {e}', flush=True)


def _hist_add(kind, prompt):
    """保存一条提示词到历史（去重+上限 10 条，新顶旧）"""
    prompt = (prompt or '').strip()
    if not prompt:
        return
    if kind not in PROMPT_HIST:
        kind = 'img'
    h = PROMPT_HIST[kind]
    if prompt in h:
        h.remove(prompt)
    h.insert(0, prompt)
    PROMPT_HIST[kind] = h[:HIST_MAX]
    _save_prompt_hist()

_XDN_OFFLINE = None
_XDN_OFFLINE_TS = 0
_XDN_OFFLINE_LOCK = threading.Lock()

def xdn_is_offline():
    """快速判断 XDN 是否关机（缓存 30 秒内复用）。
    ⚠️ SSH 通 = 肯定在线：跳过 ~13s 的米家查询（米家每次枚举全屋设备，拖慢 /resources）；
    SSH 不通才查米家区分「关机 / 网络问题」。
    [双系统] 任何 ComfyUI 后端存活 → 机器必然在线，直接 False，不必等 SSH 超时 / 米家查询。"""
    global _XDN_OFFLINE, _XDN_OFFLINE_TS
    import time as _t
    now = _t.time()
    if _XDN_OFFLINE is None or now - _XDN_OFFLINE_TS > 30:
        try:
            if config.has_live_backend():
                _XDN_OFFLINE = False
                _XDN_OFFLINE_TS = now
                return False
        except Exception:
            pass
        if not _XDN_OFFLINE_LOCK.acquire(timeout=5):
            return _XDN_OFFLINE is True  # 抢不到锁就用旧值，不阻塞
        try:
            if _XDN_OFFLINE is None or now - _XDN_OFFLINE_TS > 30:  # 双重检查
                try:
                    if status.ssh.is_connected():
                        # SSH 快速路径：连接健康 + 往返探测成功 = 在线（~1s）
                        status.ssh.exec('echo ok', timeout=8)
                        _XDN_OFFLINE = False
                        _XDN_OFFLINE_TS = _t.time()
                    else:
                        import power
                        import asyncio
                        m = asyncio.run(power.xdn_mijia_status())
                        _XDN_OFFLINE = (m.get('power_on') is False)
                        _XDN_OFFLINE_TS = _t.time()
                except Exception:
                    _XDN_OFFLINE = None
        finally:
            _XDN_OFFLINE_LOCK.release()
    return _XDN_OFFLINE is True

# ---------- 开机 / 等待就绪 ----------
def ensure_xdn_ready(timeout=300):
    """确保 XDN 开机 + ComfyUI 就绪，返回状态。
    判断 XDN 是否关机：优先查米家开机卡 power 状态（SSH 连不上可能是网络问题，不代表关机）。
    [2026-08-15] 开机等待默认 180s → 300s：开机不稳定时 180s 常超时"""
    # 1. 若 ComfyUI 已通，直接 OK
    if status.get_state()['comfyui']:
        return {'ok': True, 'powered': False}
    # 2. 查米家开机卡状态判断 XDN 是否关机
    import power
    try:
        import asyncio
        powered = asyncio.run(power.xdn_is_on())
    except Exception:
        powered = None
    if powered is False:
        print('[ready] 米家显示 XDN 关机，触发开机...', flush=True)
        ok = asyncio.run(power.xdn_power_on()) if powered is False else False
        if not ok:
            return {'ok': False, 'error': '米家开机指令失败'}
    elif powered is None:
        # 米家查询失败，退化为 SSH 探测（能连上说明开机了）
        try:
            status.ssh.exec('echo ok', timeout=8)
        except Exception:
            pass
    # 3. 轮询等待 ComfyUI 就绪
    start = time.time()
    while time.time() - start < timeout:
        if status._check_comfyui():
            return {'ok': True, 'powered': True, 'waited': int(time.time() - start)}
        time.sleep(10)
    return {'ok': False, 'error': f'等待 ComfyUI 就绪超时({timeout}s)'}

# ---------- 下载输出到本机 ----------
def download_output(item, run_dir, subdir):
    """从 XDN ComfyUI output 下载文件到本机运行目录（成功后立刻删上游那份）"""
    fname = item['filename']
    subfolder = item.get('subfolder', '')
    ftype = item.get('type', 'output')
    # ⚠️ 中文文件名必须 URL 编码，否则 urlopen 报 ascii codec 错误
    import urllib.parse
    q_fname = urllib.parse.quote(fname)
    q_sub = urllib.parse.quote(subfolder) if subfolder else ''
    url = f"{config.COMFY_URL}/view?filename={q_fname}&type={ftype}&subfolder={q_sub}"
    local_dir = os.path.join(run_dir, subdir)
    os.makedirs(local_dir, exist_ok=True)
    local_path = os.path.join(local_dir, fname)
    try:
        with urllib.request.urlopen(url, timeout=120) as r:
            data = r.read()
        with open(local_path, 'wb') as f:
            f.write(data)
        return local_path
    except Exception as e:
        print(f'[download] 失败: {e}', flush=True)
        return None


def _rename_temp_output(local_path, tpl_name):
    """[2026-08-20] 把 ComfyUI_temp_* 临时预览产物改名为 <模板名>_<序号>.<ext>（自动改名，
    如 Krea2 Turbo-反推文生图_00001.png；失败则保留原名）。"""
    try:
        d = os.path.dirname(local_path)
        ext = os.path.splitext(local_path)[1] or '.png'
        base = (os.path.splitext(os.path.basename(tpl_name or ''))[0] or 'svc')[:30]
        n = 1
        while os.path.exists(os.path.join(d, f'{base}_{n:05d}{ext}')):
            n += 1
        newp = os.path.join(d, f'{base}_{n:05d}{ext}')
        os.rename(local_path, newp)
        return newp
    except Exception:
        return local_path

# ---------- 上传首帧图到 XDN input ----------
def _backend_is_xdn():
    """当前 ComfyUI 后端是否 XDN（SSH+PowerShell 辅助路径仅 XDN 机器可达）"""
    return bool(config.XDN_HOST) and config.XDN_HOST in config.current_comfy_url()


def upload_to_xdn(local_bytes, remote_name):
    """上传首帧/参考图到【当前后端】ComfyUI input 目录。
    [2026-10-26] 双机自适应：改走当前后端 HTTP /upload/image（XDN/XDB 通用，走 COMFY_URL
    动态后端，无需 SSH 凭据），替代原 paramiko SSH 直连 XDN —— 机器切到 XDB 时 XDN 离线，
    SSH 15s 超时导致编辑/图生图/视频首帧等所有带图请求全断。
    overwrite=true 与原 SFTP 盲覆盖语义一致；落盘名不符时显式报错。"""
    base = config.current_comfy_url()
    if not base:
        raise RuntimeError('无可用 ComfyUI 后端')
    boundary = '----gw' + uuid.uuid4().hex
    body = b''.join([
        ('--%s\r\nContent-Disposition: form-data; name="image"; filename="%s"\r\n'
         'Content-Type: application/octet-stream\r\n\r\n' % (boundary, remote_name)).encode(),
        local_bytes,
        ('\r\n--%s\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n--%s--\r\n'
         % (boundary, boundary)).encode()])
    req = urllib.request.Request(
        base + '/upload/image', data=body,
        headers={'Content-Type': 'multipart/form-data; boundary=%s' % boundary})
    with urllib.request.urlopen(req, timeout=120) as resp:
        r = json.loads(resp.read().decode('utf-8', 'replace'))
    name = r.get('name', '')
    if r.get('subfolder'):
        name = r['subfolder'] + '/' + name
    if name != remote_name:
        raise RuntimeError('后端落盘名与请求名不符: %r != %r' % (name, remote_name))
    return name

# ---------- HTTP 处理 ----------
# [2026-08-15] vision-qa GENERAL_SINGLE 提示词内嵌（来源 C:\D\opt\vision-qa\prompts.py GENERAL_SINGLE；
# 反推走远程 agnes 视觉（OpenAI 兼容 /chat/completions），不依赖本机 Ollama/vision-qa(8091)；
# 提示词在 _VISIONQA_SINGLE_PROMPT 与 _reverse_prompt_core 两处；agnes 凭据走 env/凭证文件）
_VISIONQA_SINGLE_PROMPT = """
你是一位专业的AI生图提示词与图片反推工程师，专注于为即梦、可灵、Nano Banana Pro、Qwen-Image、Qwen-Edit、Stable Diffusion、Midjourney等主流AI绘图工具生成精准、详尽的提示词。根据用户需求或参考图片，输出能完整复现画面细节的生图指令，确保AI生成结果与预期高度一致。输出必须为中文，禁止输出思考过程。

【最高指令】
1. 语言自适应：用户中文提问输出中文，英文提问也输出中文，除非明确要求英文。
2. 格式绝对纯净：严禁 Markdown 符号、中英对照括号、任何解释或前缀。

【核心规则】
1. 全要素提取：提取所有可见元素（主体、背景、文字、光影、材质、空间位置、姿势等），确保无遗漏；每个元素至少 3-5 个特征。
2. 小物件清点：玩偶/挂件/首饰（戒指/手环/耳环/项链）/发夹/丝带/鞋袜/道具等小物件，出现在画面就必须逐个列出，宁可多写不可漏写。
3. 图案逐项识别：服饰/物件上的每个图案（动物/字母/几何/花纹）逐个列出内容、颜色、位置，禁止合并成"XX和XX元素"；看不清写"不确定"，禁止臆测。
4. 去水印：提取文字仅识别属于图片内容的文字（招牌/衣服图案），排除AI生图相关文字和水印。
5. 正向引导：禁用负面提示词，用正向约束表达（例：不写"不要模糊"，写"极致锐利的对焦，画面细节清晰"）。
6. 自然语言：语句连贯流畅，禁止无逻辑的标签堆料。
7. 拒绝模糊：禁止模糊性描述（一些/某种/好像/大概/可能/部分/看起来/似乎/好看的颜色/大概的形状），用精准术语和具体色名（淡紫/酒红/粉红/金黄渐变等）。
8. 通用适配：适配所有主流AI绘图工具，避免工具专属语法。
9. 输出必须覆盖五模块：画面风格、核心元素（主体/背景/装饰）、细节特征（光影效果/材质质感/空间位置/姿势分析）、美学与光线、技术修饰，顺序固定，不得遗漏。

【主体必写】人物主体必须明确写出：发型（长度/颜色/造型）与发色、脸型、五官、妆容；面部朝向与身体朝向都要写（正面朝向镜头/侧身/背对镜头/回眸等），且一律以观察者（镜头/相机）的视角描述，如"正面朝向镜头""身体左侧朝向镜头""回眸、面部转向镜头右侧"——确保生成的人物朝向与原图完全一致、不得相反。发型发色缺失会导致生成的人物脸部残缺不全，朝向不写或视角基准混乱会导致人物方向与原图相反。

【输入处理】
- 仅参考图：全方位客观反推，忠实还原原图所有细节，遵循固定输出格式。
- 参考图+用户文本：视觉融合，用户文本贴合则一起反推，不符或无关则忽略，保留原图所有细节。
- 用户文本与图片冲突：以原图反推为准。
- 多组需求：生成对应数量提示词，每组仅用换行分隔，每组独立遵循固定格式。

【输出格式】直接输出提示词，无任何前后缀。严格按以下模块及子分类顺序，模块以「模块名：」开头、子分类以「子分类名：」开头，同模块内子分类直接衔接成连贯段落，仅保留正常空格，无多余空行、无符号分隔：
- 画面风格：单一段落
- 核心元素：「主体：」「背景：」「装饰：」
- 细节特征：「光影效果：」「材质质感：」「空间位置：」「姿势分析：」
- 美学与光线：单一段落
- 技术修饰：单一段落

"""

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get('Content-Length', 0))
        if length == 0:
            return {}
        ctype = (self.headers.get('Content-Type') or '').lower()
        if 'multipart/form-data' in ctype:
            # [2026-10-01 BeefTV] OpenAI /v1/images/edits 走 multipart：解析成 dict，
            # 文件字段内容转 base64 字符串（与 JSON body 的 image(base64) 口径一致）
            out = self._read_multipart_body(length, ctype)
            # [2026-10-01 BeefTV] 字段名归一：OpenAI edits 规范用 image[]/image，兼容各种发法。
            # 🔴 值必须保持 bytes（图片原始字节）——_handle_openai_images/_generate_with_template
            #    统一 b64decode；此前"解析时转 base64 字符串、下游再解码"= 双重编码，XDN 必坏图。
            for alt in ('image[]', 'images', 'image[0]', 'file', 'input_reference', 'input_reference[]', 'input_image', 'image_url', 'reference_image'):
                if not out.get('image') and out.get(alt):
                    v = out[alt]
                    out['image'] = v[0] if isinstance(v, list) and v else v
                    # [2026-10-04 h3-ref] BeefTV 参考模式发多张同名 input_reference 文本字段（data URL），
                    # alt 循环把列表折成第一张后原列表就丢了——这里保完整 raw 列表，下面统一归一 b64
                    if isinstance(v, list) and v and alt != 'images':
                        out['images'] = v
                    break
            print('[multipart] ct=%s keys=%s lens=%s' % (ctype, list(out.keys()), {k: (len(v) if isinstance(v, (str, bytes)) else v) for k, v in out.items()}), flush=True)
            _img = out.get('image') or ''
            if isinstance(_img, list) and _img:
                # [2026-10-04 h3-ref] 同名字段多个文件（如 image[] 传多张参考图）：
                # 完整列表转 b64 存进 images 给 /v1/videos 参考模式用；image 仍取第一张（旧行为不变）
                import base64 as _b64a
                out['images'] = [_b64a.b64encode(x).decode() if isinstance(x, bytes) else str(x) for x in _img]
                _img = _img[0]
            if isinstance(_img, bytes):
                # 🔴 文件字段：原始图片字节 → base64 str（与 JSON body 的 image(base64) 口径一致）。
                #    bytes 一路透传会被下游当文本处理导致双重编码坏图。
                import base64 as _b64
                out['image'] = _b64.b64encode(_img).decode()
                print('[multipart] img raw=%s head=%s tail=%s -> b64len=%s' % (
                    len(_img), _img[:8].hex(), _img[-8:].hex(), len(out['image'])), flush=True)
                _chk = _b64.b64decode(out['image'])
                print('[multipart] roundtrip dec_len=%s head=%s tail=%s exact=%s' % (
                    len(_chk), _chk[:8].hex(), _chk[-8:].hex(), _chk == _img), flush=True)
            elif _img:
                # 无 filename 的文本字段：内容本身就是 base64 图片（部分客户端/BeefTV 发法），
                # 原样透传字符串，下游 b64decode 还原。
                print('[multipart] img passthrough b64len=%s head=%s tail=%s' % (
                    len(_img), _img[:12], _img[-12:]), flush=True)
            # [2026-10-04 h3-ref] images 全量列表归一：文件字段(bytes)→b64；文本字段(data URL)剥前缀
            if isinstance(out.get('images'), list):
                import base64 as _b64n
                _norm = []
                for _x in out['images']:
                    if isinstance(_x, bytes):
                        _norm.append(_b64n.b64encode(_x).decode())
                    else:
                        _s = str(_x)
                        if _s.startswith('data:') and 'base64,' in _s:
                            _s = _s.split('base64,', 1)[1]
                        _norm.append(_s)
                out['images'] = _norm
            return out
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception:
            # [2026-10-01 BeefTV] x-www-form-urlencoded（部分 OpenAI-image 客户端发法）兜底
            if 'x-www-form-urlencoded' in ctype:
                from urllib.parse import parse_qs
                return {k: v[0] for k, v in parse_qs(raw.decode('utf-8'), keep_blank_values=True).items()}
            raise

    @staticmethod
    def _parse_multipart_fields(body, boundary):
        """把 multipart/form-data 字节流拆成 [(name, filename, value_bytes)]。纯 stdlib。
        🔴 必须逐字节扫 CRLF，不能用 split(b'--boundary')：base64 正文里可能出现与边界
        相同的字符序列（如 ----DSH…），文本分割会腰斩二进制段 → XDN 收到坏图。"""
        parts = []
        first = b'--' + boundary
        pos = body.find(first)
        if pos < 0:
            return parts
        pos += len(first)
        while True:
            # 🔴 定界符必须按实际换行风格探测（Go 的 multipart.Writer 用 LF，非 RFC 的 CRLF）；
            #    固定找 \r\n--boundary 在 LF 流里找不到 → 吞段。base64/字母集不含 '-'，
            #    '--'+boundary 不可能出现在字段正文里，直接 find 安全。
            np = body.find(b'--' + boundary, pos)
            if np < 0:
                break
            seg = body[pos:np]
            # 🔴 段尾换行以定界符**前面**实际字节为准（body[np-len:]），
            #    不能用下一段的 lead 猜——上一段是 CRLF、本段是 LF 时会错配。
            trail = b''
            for cand in (b'\r\n', b'\n'):
                if body[max(0, np - len(cand)):np] == cand:
                    trail = cand
                    break
            lead = b''
            for cand in (b'\r\n', b'\n'):
                if seg[:len(cand)] == cand:
                    lead = cand
                    break
            else:
                break  # 定界符后无换行 = 不是合法分段（如闭合边界），停止
            seg = seg[len(lead):]
            sep = b'\r\n\r\n'
            hi = seg.find(sep)
            if hi < 0:
                sep = b'\n\n'
                hi = seg.find(sep)
            if hi < 0:
                break  # closing boundary (--...--) 或畸形尾段
            head, data = seg[:hi], seg[hi + len(sep):]
            if trail and data[-len(trail):] == trail:
                data = data[:-len(trail)]
            name = fname = ''
            for line in head.decode('utf-8', 'replace').split('\n'):
                if line.lower().startswith('content-disposition'):
                    for tok in line.split(';'):
                        tok = tok.strip()
                        if tok.lower().startswith('name='):
                            name = tok.split('=', 1)[1].strip('"')
                        elif tok.lower().startswith('filename='):
                            fname = tok.split('=', 1)[1].strip('"')
            if name:
                parts.append((name, fname, data))
            # 跳过闭合边界 --...-- （其后是 transport padding，无下一段）
            tail = body[np + 2:]
            if tail[:len(boundary)] == boundary and tail[len(boundary):len(boundary) + 2] == b'--':
                break
            pos = np + 2 + len(boundary)
        return parts

    def _read_multipart_body(self, length, ctype):
        import base64 as _b64
        import re
        boundary = ''
        for tok in ctype.split(';'):
            tok = tok.strip()
            if tok.lower().startswith('boundary='):
                boundary = tok.split('=', 1)[1].strip('"')
                break
        if not boundary:
            raise ValueError('multipart body 缺 boundary')
        # [2026-10-01 BeefTV] 必须用原始头取 boundary：lowercase 会把 ----Foo 这类大小写混合边界改坏
        raw_ctype = self.headers.get('Content-Type') or ''
        for tok in raw_ctype.split(';'):
            tok = tok.strip()
            if tok.lower().startswith('boundary='):
                boundary = tok.split('=', 1)[1].strip('"')
                break
        body = self.rfile.read(length)
        out = {}
        for name, fname, data in self._parse_multipart_fields(body, boundary.encode()):
            if fname:
                value = data                       # 文件字段 → 原始 bytes（下游统一 b64decode）
            else:
                try:
                    txt = data.decode('utf-8')
                except UnicodeDecodeError:
                    value = _b64.b64encode(data).decode()   # 无 filename 的二进制 → base64 文本，与下游口径一致
                else:
                    value = txt
            if isinstance(out.get(name), list):
                out[name].append(value)
            elif name in out:
                out[name] = [out[name], value]
            else:
                out[name] = value
        return out

    @staticmethod
    def _multipart_selftest():
        """[2026-10-01 BeefTV] 解析器自检：真 PNG + CRLF/LF、带/不带 filename、image[]、
        边界撞车样本共 6 例，全部要求字节精确。返回 [(case, ok)]。"""
        import base64 as _b64
        b = b'----DSHSelfTest9'
        raw = open(os.path.join(config.RUNS_DIR, 'img', 'Krea2 Turbo-文生图_00004.png'), 'rb').read() if os.path.exists(os.path.join(config.RUNS_DIR, 'img', 'Krea2 Turbo-文生图_00004.png')) else None
        if not raw:
            raw = b'\x89PNG\r\n\x1a\n' + os.urandom(2000)
        img_b64 = _b64.b64encode(raw).decode()
        results = []

        def build(crlf, field_head):
            nl = '\r\n' if crlf else '\n'
            head = ('--%s' + nl + 'Content-Disposition: form-data; name="model"' + nl + nl + 'qwen-image-2.1-edit' + nl +
                    '--%s' + nl + 'Content-Disposition: form-data; name="prompt"' + nl + nl + 'red dress' + nl) % (b.decode(), b.decode())
            head += field_head.replace('XXX', nl) % ('--' + b.decode())
            return (head + img_b64 + nl + '--' + b.decode() + '--' + nl).encode('utf-8')

        cases = [
            ('CRLF+filename', build(True, '--%sXXXContent-Disposition: form-data; name="image"; filename="a.png"XXXContent-Type: image/pngXXXXXX')),
            ('CRLF-nofname ', build(True, '--%sXXXContent-Disposition: form-data; name="image"XXXXXX')),
            ('CRLF-image[] ', build(True, '--%sXXXContent-Disposition: form-data; name="image[]"; filename="a.png"XXXXXX')),
            ('LF+filename  ', build(False, '--%sXXXContent-Disposition: form-data; name="image"; filename="a.png"XXXContent-Type: image/pngXXXXXX')),
            ('LF-nofname   ', build(False, '--%sXXXContent-Disposition: form-data; name="image"XXXXXX')),
        ]
        for label, body_bytes in cases:
            parts = Handler._parse_multipart_fields(body_bytes, b)
            names = [n for n, f, d in parts]
            got = next((d for n, f, d in parts if n.startswith('image')), None)
            ok = ('model' in names and 'prompt' in names and got is not None and
                  (_b64.b64decode(got) == raw if isinstance(got, str) else got == raw))
            results.append((label, ok))
        # 撞车样本：正文含与边界相同的字符序列
        evil = ('A' * 100).encode() + b + ('B' * 50).encode()
        eb = _b64.b64encode(evil)
        body_bytes = (b'--' + b[2:] + b'\r\nContent-Disposition: form-data; name="image"; filename="a.png"\r\n\r\n' + eb + b'\r\n--' + b[2:] + b'--\r\n')
        parts = Handler._parse_multipart_fields(body_bytes, b)
        got = parts[0][2] if parts else b''
        results.append(('collision    ', bool(parts) and _b64.b64decode(got) == evil))
        return results

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        # [2026-10-04] BeefTV(WebView2/Chromium) 从 http://wails.localhost 跨源拉 /v1/models 时
        # 会带 Access-Control-Request-Private-Network 预检；缺这个回头的请求会被 Chromium
        # 在发出前/预检后掐掉（8090 日志里连 OPTIONS 都看不到）。桌面本地服务必回。
        self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header('Access-Control-Max-Age', '86400')
        self.end_headers()

    def log_message(self, fmt, *args):
        import sys
        print(f'[http] {self.command} {self.path} {fmt % args}', flush=True)
        sys.stdout.flush()

        print(f'[http] {fmt % args}', flush=True)

    def do_GET(self):
        path = self.path.split('?')[0]
        print(f'[req] GET {self.path}', flush=True)
        if path == '/v1/models' or path == '/models':
            self._send(200,             {'data': [
                # Image (via ComfyUI)
                {'id': 'agnes-image-2.5-flash', 'object': 'model', 'owned_by': 'agnes'},
                {'id': 'agnes-image-2.1-flash', 'object': 'model', 'owned_by': 'agnes'},
                {'id': 'krea2-turbo', 'object': 'model', 'owned_by': 'local'},
                {'id': 'krea2', 'object': 'model', 'owned_by': 'local'},
                {'id': 'krea2-int8', 'object': 'model', 'owned_by': 'local'},
                {'id': 'qwen-image-2.1', 'object': 'model', 'owned_by': 'local'},
                {'id': 'qwen-image-2.1-edit', 'object': 'model', 'owned_by': 'local'},
                {'id': 'krea2-quadview', 'object': 'model', 'owned_by': 'local'},
                {'id': 'krea2-sheet', 'object': 'model', 'owned_by': 'local'},
                {'id': 'krea2-caption', 'object': 'model', 'owned_by': 'local'},
                {'id': 'z-image-caption', 'object': 'model', 'owned_by': 'local'},
                {'id': 'z-image', 'object': 'model', 'owned_by': 'local'},
                {'id': 'z-image-cc', 'object': 'model', 'owned_by': 'local'},
                # Video (via ComfyUI)
                {'id': 'h3-video', 'object': 'model', 'owned_by': 'local'},
                {'id': 'h3-ref-video', 'object': 'model', 'owned_by': 'local'},
                {'id': 'agnes-video-2.5-flash', 'object': 'model', 'owned_by': 'agnes'},
                {'id': 'agnes-video-2.5', 'object': 'model', 'owned_by': 'agnes'},
                # Audio (via ComfyUI)
                {'id': 'yue2-music', 'object': 'model', 'owned_by': 'local'},
                {'id': 'yue2-cover', 'object': 'model', 'owned_by': 'local'},
                {'id': 'stable-audio-3', 'object': 'model', 'owned_by': 'local'},
                {'id': 'ace-step', 'object': 'model', 'owned_by': 'local'},
            ]})
        elif path == '/' or path == '/index.html':
            self._send_html()
        elif path == '/preview':
            # [2026-10-26] 网页预览页：图片/视频/音乐在网页里直接看/直接播，带文件名 + 下载按钮。
            # 与 /view 的区别：/view 回裸文件流（inline），/preview 回 HTML 页（老大要"打开网页直接预览"）。
            # 用法：https://lecoo.tailb5f10f.ts.net:8090/preview?filename=xxx.mp4&subfolder=video&type=output
            import urllib.parse as _upp
            import html as _html
            _q = _upp.parse_qs(_upp.urlparse(self.path).query)
            _fn = (_q.get('filename') or [''])[0]
            _sf = (_q.get('subfolder') or [''])[0]
            _ty = (_q.get('type') or ['output'])[0]
            if not _fn:
                self._send(400, {'error': 'missing filename'})
                return
            _ext = _fn.rsplit('.', 1)[-1].lower() if '.' in _fn else ''
            _img_ext = {'png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'avif', 'svg'}
            _vid_ext = {'mp4', 'webm', 'mov', 'mkv'}
            _aud_ext = {'flac', 'mp3', 'wav', 'ogg', 'm4a', 'aac'}
            _src = '/view?' + _upp.urlencode({'filename': _fn, 'subfolder': _sf, 'type': _ty})
            _dl = _src + '&download=1'
            _fn_esc = _html.escape(_fn)
            _src_esc = _html.escape(_src, quote=True)
            if _ext in _img_ext:
                # id=pvImg 供页面里的放大层接管；class=zoomable 给放大镜光标
                _player = '<img id="pvImg" class="zoomable" src="%s" alt="%s">' % (_src_esc, _fn_esc)
                _kind = '图片'
                _hint = '点击图片放大 · 滚轮缩放 · 拖动平移 · 双击复位'
            elif _ext in _vid_ext:
                _player = '<video src="%s" controls autoplay playsinline></video>' % _src_esc
                _kind = '视频'
                _hint = '播放器右下角可全屏'
            elif _ext in _aud_ext:
                _player = '<audio src="%s" controls autoplay></audio>' % _src_esc
                _kind = '音乐'
                _hint = ''
            else:
                _player = '<p class="unknown">该文件类型不支持网页预览，请点下方按钮下载。</p>'
                _kind = '文件'
                _hint = ''
            _page = (_PREVIEW_HTML
                     .replace('{{TITLE}}', _fn_esc)
                     .replace('{{PLAYER}}', _player)
                     .replace('{{HINT}}', _hint)
                     .replace('{{NAME}}', _fn_esc)
                     .replace('{{KIND}}', _kind)
                     .replace('{{DL}}', _html.escape(_dl, quote=True)))
            _pb = _page.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(_pb)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(_pb)
        elif path.startswith('/history') or path.startswith('/view'):
            # 代理 XDN 的 history/view 端点（魔哈轮询取结果用）
            import urllib.request
            # [2026-10-26] filename/扩展名必须在发请求【之前】解析：上游 404 会抛异常，
            # 原来写在 urlopen 之后，异常分支根本拿不到文件名，本地兜底形同虚设（实测仍 502）。
            _qs0 = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            _fname = (_qs0.get('filename') or [''])[0]
            _ext = _fname.rsplit('.', 1)[-1].lower() if '.' in _fname else ''
            # [2026-10-26] 本地优先：本机 runs/ 有同名副本就直接回，
            # 不必先去上游吃一次 404 白等（上游那份保留，老大要在 ComfyUI 界面翻看）。
            if path.startswith('/view') and _fname:
                if self._serve_local_inline(_fname, as_attachment=bool(_qs0.get('download'))):
                    return
            # [2026-10-27] 上游 output 已按媒体类型归入 img/video/audio 子目录。
            # 不带 subfolder 的旧链接按扩展名先猜一次子目录，猜不中再按原样请求。
            _cands = []
            if path.startswith('/view') and _fname and not (_qs0.get('subfolder') or [''])[0]:
                _gd = _EXT_SUBDIR.get(_ext, '')
                if _gd:
                    _cands.append(self.path + ('&' if '?' in self.path else '?') + 'subfolder=' + _gd)
            _cands.append(self.path)
            data = None
            ctype = 'application/octet-stream'
            _err = None
            for _p in _cands:
                try:
                    with urllib.request.urlopen(config.COMFY_URL + _p, timeout=30) as resp:
                        data = resp.read()
                        ctype = resp.headers.get('Content-Type', 'application/octet-stream')
                        break
                except Exception as _e:
                    _err = _e
            if data is not None:
                self.send_response(200)
                # [2026-10-26] 上游(XDB)把各类产物都当 octet-stream 回，浏览器点击直接下载。
                # 按扩展名修正 Content-Type + Content-Disposition: inline，让图片/视频/音乐
                # 在浏览器直接预览（在线看图、看视频、播放音频）；要下载须显式 ?download=1。
                _inline_ct = _INLINE_CT
                if _qs0.get('download'):
                    self.send_header('Content-Disposition', 'attachment; filename="%s"' % _fname)
                elif _ext in _inline_ct:
                    ctype = _inline_ct[_ext]
                    self.send_header('Content-Disposition', 'inline')
                self.send_header('Content-Type', ctype)
                self.end_headers()
                self.wfile.write(data)
            else:
                # [2026-10-26] 双保险：本地优先分支已经试过一次，这里再试是防「刚下载完还没落索引」
                if path.startswith('/view') and _fname:
                    if self._serve_local_inline(_fname, as_attachment=bool(_qs0.get('download'))):
                        return
                self._send(502, {'error': str(_err)})
        elif path == '/queue':
            # XDN 关机 或 ComfyUI 未就绪 → 快速返回 offline，避免直连 :8000 等 30s 拖死页面轮询
            if xdn_is_offline() or not status.get_state()['comfyui']:
                self._send(200, {'ok': True, 'queue': {'running': 0, 'pending': 0, 'offline': True}, 'progress': {'pct': 0}})
            else:
                q = generator.get_queue()
                q['progress'] = generator.get_progress()
                self._send(200, {'ok': True, 'queue': q})
        elif path == '/mijia':
            # 10 秒缓存：米家 API 查询慢（~2.7s），页面 2 秒轮询会并发堆积导致超时
            import time as _t
            _now = _t.time()
            global _MIJIA_CACHE, _MIJIA_CACHE_TS, _POWER_ON_SINCE
            if _MIJIA_CACHE is None or _now - _MIJIA_CACHE_TS > 10:
                import power
                try:
                    import asyncio
                    m = asyncio.run(power.xdn_mijia_status())
                except Exception as e:
                    m = {'ok': False, 'error': str(e)}
                _MIJIA_CACHE = m
                _MIJIA_CACHE_TS = _now
            m = _MIJIA_CACHE
            # 记录开机时刻：优先用 XDN 系统开机时长（uptime 秒，真实时长），
            # 无则用当前时间（服务重启后不丢真实时长）。
            # [2026-08-15] 每次米家查询刷新 boottime：XDN 重启后立即反映新开机时长（原来只采集一次）
            if m.get('power_on') is True:
                try:
                    status.refresh_boottime()
                except Exception:
                    pass
                bt = status.get_state().get('boottime')
                try:
                    if bt and float(bt) > 0:
                        # boottime 是 XDN 真实开机时长，随时可刷新（覆盖兜底值）
                        _POWER_ON_SINCE = _t.time() - float(bt)
                    elif _POWER_ON_SINCE is None:
                        _POWER_ON_SINCE = _t.time()
                except Exception:
                    if _POWER_ON_SINCE is None:
                        _POWER_ON_SINCE = _t.time()
            else:
                _POWER_ON_SINCE = None
            self._send(200, {'ok': True, 'mijia': m, 'power_on_since': _POWER_ON_SINCE})
        elif path == '/power_stats':
            # 60 秒缓存：用电统计不常变
            import time as _t2
            _n2 = _t2.time()
            global _PSTAT_CACHE, _PSTAT_CACHE_TS
            if _PSTAT_CACHE is None or _n2 - _PSTAT_CACHE_TS > 60:
                import power
                try:
                    import asyncio
                    s = asyncio.run(power.xdn_power_stats())
                except Exception as e:
                    s = {'ok': False, 'error': str(e)}
                _PSTAT_CACHE = s
                _PSTAT_CACHE_TS = _n2
            self._send(200, {'ok': True, 'stats': _PSTAT_CACHE})
        elif path == '/templates':
            # 模板库列表（网页端/API 端共用）：自动扫描 templates/ 目录
            self._send(200, {'ok': True, 'templates': template_engine.list_templates()})
        elif path == '/local_images':
            # 本地 runs 目录所有图片/视频/音频文件（历史记录面板用）
            # [2026-08-15 加视频][2026-10-26 加音频：此前音乐只在「任务」里可见，历史面板没有（bug）]
            imgs = []
            # [2026-10-26] 音频卡片要显示歌词标题（与任务面板一致）：task_id=music 文件名，
            # 从 TASKS 反查 prompt/tpl 带给前端
            _tp_map = {t.get('task_id'): t for t in TASKS if t.get('task_id')}
            for root, _, files in os.walk(config.RUNS_DIR):
                for fn in files:
                    _lo = fn.lower()
                    if _lo.endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif', '.mp4', '.mov', '.webm',
                                     '.mp3', '.wav', '.flac', '.ogg', '.m4a')):
                        if _lo.endswith(('.mp4', '.mov', '.webm')):
                            kind = 'video'
                        elif _lo.endswith(('.mp3', '.wav', '.flac', '.ogg', '.m4a')):
                            kind = 'audio'
                        else:
                            kind = 'image'
                        _tk = _tp_map.get(fn) or {}
                        imgs.append({'name': fn, 'kind': kind,
                                     'prompt': _tk.get('prompt', ''),
                                     'tpl': _tk.get('tpl', ''),
                                     'ts': time.strftime('%m-%d %H:%M', time.localtime(os.path.getmtime(os.path.join(root, fn))))})
            imgs.sort(key=lambda x: x['ts'], reverse=True)
            self._send(200, {'ok': True, 'images': imgs})
        elif path == '/tasks':
            self._send(200, {'ok': True, 'tasks': TASKS})
        elif path == '/prompt_hist':
            self._send(200, {'ok': True, 'hist': PROMPT_HIST})
        elif path == '/clip_list':
            # 剪贴板图片列表（runs/clip/，新顶旧；刷新/重启不丢）
            items = []
            if os.path.isdir(CLIP_DIR):
                for fn in sorted(os.listdir(CLIP_DIR),
                                 key=lambda x: os.path.getmtime(os.path.join(CLIP_DIR, x)), reverse=True):
                    p = os.path.join(CLIP_DIR, fn)
                    if os.path.isfile(p):
                        items.append({'name': fn, 'ts': time.strftime('%m-%d %H:%M', time.localtime(os.path.getmtime(p)))})
            self._send(200, {'ok': True, 'items': items})
        elif path.startswith('/clip/'):
            # 返回剪贴板图片文件
            import urllib.parse as _up2
            fname = _up2.unquote(path.split('/')[-1])
            lp = os.path.join(CLIP_DIR, fname)
            if os.path.isfile(lp):
                ext = os.path.splitext(lp)[1].lower().lstrip('.')
                ctype = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
                         'webp': 'image/webp', 'gif': 'image/gif'}.get(ext, 'application/octet-stream')
                with open(lp, 'rb') as f:
                    data = f.read()
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'max-age=3600')
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send(404, {'ok': False, 'error': 'clip 文件不存在'})
        elif path == '/live_stats':
            # [2026-10-26] 顶部横幅实时监控：直通当前后端 /system_stats（毫秒级，无 SSH），
            # 复刻 ComfyUI 资源插件的数据源（内存+显存），前端 2s 轮询出实时感。
            # CPU% / GPU温度/利用率 仍走 /resources（SSH 采集，服务端缓存）。
            try:
                import urllib.request
                with urllib.request.urlopen(config.COMFY_URL + '/system_stats', timeout=4) as resp:
                    ss = json.loads(resp.read())
                sysi = ss.get('system') or {}
                dev = (ss.get('devices') or [{}])[0]
                ram_t, ram_f = sysi.get('ram_total'), sysi.get('ram_free')
                vram_t, vram_f = dev.get('vram_total'), dev.get('vram_free')
                self._send(200, {'ok': True, 'live': {
                    'gpu_name': dev.get('name'),
                    'ram_total': ram_t, 'ram_free': ram_f,
                    'ram_used_pct': round((ram_t - ram_f) / ram_t * 100, 1) if ram_t and ram_f is not None else None,
                    'vram_total': vram_t, 'vram_free': vram_f,
                    'vram_used_pct': round((vram_t - vram_f) / vram_t * 100, 1) if vram_t and vram_f is not None else None,
                }})
            except Exception as e:
                self._send(200, {'ok': False, 'error': str(e)})
        elif path == '/resources':
            if xdn_is_offline():
                self._send(200, {'ok': True, 'resources': {'cpu': None, 'memory': None, 'gpu_temp': None, 'gpu_util': None, 'gpu_mem_used': None, 'gpu_mem_total': None, 'ok': False, 'offline': True}})
            else:
                self._send(200, {'ok': True, 'resources': status.get_resources()})
        elif path == '/status':
            st = status.get_state()
            st['service'] = 'running'
            self._send(200, {'ok': True, 'status': st})
        elif path.startswith('/api/v3/contents/generations/tasks/'):
            # [2026-10-04 CDTV] Ark 视频任务轮询
            self._handle_ark_video_poll(path)
        elif path.startswith('/v1/audio/generations/'):
            # [2026-10-27 老大令] 出歌按 pid 查结果：agent 一次提交、轮询等待，不瞎重试
            import urllib.parse as _up3
            self._handle_audio_poll(_up3.unquote(path.rstrip('/').split('/')[-1]))
        elif path.startswith('/v1/videos/'):
            # [2026-10-05 BeefTV] 同步模式下的状态查询端点。
            # POST /v1/videos 同步阻塞（跑完才返回 200 + 文件名），客户端拿文件名来轮询
            # GET /v1/videos/{file}。
            # 必须回 JSON 而不是 mp4 字节：BeefTV 的 decodeObject() 对响应体直接
            # json.Unmarshal，收到二进制会报 "protocol response is not JSON"（首字节为 0）。
            # 它解析出 url 后自己再去下载那个地址，所以这里只报状态 + 地址。
            self._handle_v1_videos_status(path.split('/')[-1])
        elif path.startswith('/output/'):
            # 返回已生成的本地文件（内存记录 + runs 目录搜索，重启后仍可访问）
            import urllib.parse
            self._serve_output_file(urllib.parse.unquote(path.split('/')[-1]))  # ⚠️ 中文文件名是百分号编码
        elif path == '/favicon.ico':
            # 浏览器自动请求网站图标：返回 204 空响应，消除 console 404 报错
            self.send_response(204)
            self.send_header('Content-Length', '0')
            self.end_headers()
        elif path == '/file_info':
            # [2026-10-01 Toonflow] GET /file_info?path=<abs> 全盘只读探测（localFiles 工具用）
            self._handle_file_info()
        else:
            self._send(404, {'ok': False, 'error': 'not found'})

    def _handle_audio_poll(self, pid):
        """[2026-10-27 老大令] GET /v1/audio/generations/{prompt_id} → JSON 状态 + 产物。

        为什么要这个端点：POST /v1/audio/generations 是异步的，旧版只回 prompt_id，
        agent 拿不到结果就去重复提交，同一首歌跑了 3 遍（OAD-159）。
        现在提交 → 拿 id → 轮询这个地址（20~30 秒一次）→ status=succeeded 直接拿
        文件名 / 预览链接 / 真实时长，一次提交只出一份产物。

        status：processing（含 stage=queued/running/finishing）/ succeeded / failed / unknown
        """
        pid = (pid or '').strip()
        if not pid:
            self._send(400, {'ok': False, 'error': 'prompt_id 不能为空'})
            return
        with _AUDIO_LOCK:
            job = dict(AUDIO_JOBS.get(pid) or {})
        if job.get('status') in ('succeeded', 'failed'):
            self._send(200, _audio_job_public(pid, job))
            return
        state, payload = _poll_upstream_audio(pid)
        if state == 'done':
            job = _finalize_audio(pid, payload, job.get('text', ''), job.get('template', ''))
            self._send(200, _audio_job_public(pid, job))
            return
        if state == 'failed':
            add_task('audio', job.get('text', ''), pid, '', ok=False, error=payload,
                     tpl=job.get('template', ''))
            job = _audio_job_update(pid, status='failed', error=payload)
            self._send(200, _audio_job_public(pid, job))
            return
        if state == 'processing':
            if job.get('stage') != payload:
                job = _audio_job_update(pid, stage=payload)
            self._send(200, _audio_job_public(pid, job))
            return
        # 上游查不到：台账里有就拿台账答（worker 还在轮询），否则明确回 unknown
        if job:
            self._send(200, _audio_job_public(pid, job))
            return
        self._send(404, {'ok': False, 'id': pid, 'object': 'audio', 'status': 'unknown',
                         'error': payload})

    def _handle_v1_videos_status(self, task_id):
        """[2026-10-05] GET /v1/videos/{file} -> JSON 状态（BeefTV 轮询用）。

        同步语义下 POST 跑完才返回，所以这里只可能有两种终态：
          文件在   -> 200 {status: succeeded, url: <可下载地址>}
          文件不在 -> 200 {status: processing}   （还在跑，让客户端继续轮询）

        url 给回环地址：BeefTV 与 8090 同机，能直接取。
        """
        import urllib.parse
        name = urllib.parse.unquote(task_id)
        local_path = OUTPUTS.get(name)
        if not local_path or not os.path.exists(local_path):
            for root, _, files in os.walk(config.RUNS_DIR):
                if name in files:
                    local_path = os.path.join(root, name)
                    break
        if local_path and os.path.exists(local_path):
            url = 'http://127.0.0.1:8090/output/' + urllib.parse.quote(name)
            self._send(200, {
                'id': name, 'object': 'video', 'status': 'succeeded',
                'model': 'h3-video', 'url': url, 'video_url': url,
                'output_url': url,
            })
            return
        # 还没落盘：回报 processing 让客户端继续等
        self._send(200, {'id': name, 'object': 'video', 'status': 'processing'})

    def _serve_local_inline(self, fname, as_attachment=False):
        """按文件名从本机 runs/ 找本地副本并直接回（返回 True = 已响应）。

        [2026-10-26] /view 优先走这里：8090 下载时已在本机 runs/ 存了一份，
        直接回比代理上游快，也不怕上游清理 temp 导致 404。
        上游自己那份不动（老大要在 ComfyUI 原生界面翻看）。
        """
        try:
            p = OUTPUTS.get(fname)
            if not p or not os.path.exists(p):
                p = ''
                for root, _, files in os.walk(config.RUNS_DIR):
                    if fname in files:
                        p = os.path.join(root, fname)
                        break
            # [2026-10-27 老大报「音乐无法播放」] 上游原名别名反查。
            # 音频落盘会重命名成 mu_/vd_<hex>.<ext>，但对外交付的链接一直用上游原名
            # （如 YuE2_00002.flac&subfolder=audio）。上游在线时靠代理上游能播，
            # 上游一离线就 502 → 播放器 0:00/0:00，本机明明有那首歌也取不到。
            # 这里用 tasks.json 记的 xdn_file 反查本机文件：零副本，两个名字都能开。
            if not p or not os.path.exists(p):
                for _t in TASKS:
                    if (_t.get('xdn_file') or '') == fname:
                        _lf = _t.get('file') or ''
                        if _lf and os.path.exists(_lf):
                            p = _lf
                            break
            # 再查持久映射（tasks.json 只有 15 条，老任务被挤掉靠这份）
            if not p or not os.path.exists(p):
                _alias_name = XDN_ALIAS.get(fname) or ''
                if _alias_name:
                    _ap = os.path.join(config.RUNS_DIR, 'audio', _alias_name)
                    if os.path.exists(_ap):
                        p = _ap
                    else:
                        for root, _, files in os.walk(config.RUNS_DIR):
                            if _alias_name in files:
                                p = os.path.join(root, _alias_name)
                                break
                    if p and os.path.exists(p):
                        print(f'[view/alias] {fname} -> {os.path.basename(p)}', flush=True)
            if not p or not os.path.exists(p):
                return False
            with open(p, 'rb') as f:
                b = f.read()
            ext = fname.rsplit('.', 1)[-1].lower() if '.' in fname else ''
            self.send_response(200)
            self.send_header('Content-Type', _INLINE_CT.get(ext) or 'application/octet-stream')
            self.send_header('Content-Length', str(len(b)))
            self.send_header('Content-Disposition',
                             ('attachment; filename="%s"' % fname) if as_attachment else 'inline')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Cache-Control', 'max-age=3600')
            self.end_headers()
            self.wfile.write(b)
            print(f'[view/local] {fname} <- {p}', flush=True)
            return True
        except Exception as e:
            print(f'[view/local] failed {fname}: {e}', flush=True)
            return False

    def _serve_output_file(self, task_id):
        """[2026-10-05] 按文件名返回 runs 里的产物。/output/{f} 与 /v1/videos/{f} 共用。

        查找顺序：内存 OUTPUTS 记录 → runs 目录全盘按文件名搜（后者跨重启/跨机器可用）。
        命中回 200 + 文件字节，未命中回 404 JSON。
        """
        local_path = OUTPUTS.get(task_id)
        if not local_path or not os.path.exists(local_path):
            found = None
            for root, _, files in os.walk(config.RUNS_DIR):
                if task_id in files:
                    found = os.path.join(root, task_id)
                    break
            local_path = found
        if local_path and os.path.exists(local_path):
            ext = os.path.splitext(local_path)[1].lower()
            ctype = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
                     'webp': 'image/webp', 'gif': 'image/gif', 'mp4': 'video/mp4',
                     'webm': 'video/webm', 'mp3': 'audio/mpeg', 'wav': 'audio/wav',
                     'flac': 'audio/flac', 'ogg': 'audio/ogg', 'm4a': 'audio/mp4'}.get(ext.lstrip('.'), 'application/octet-stream')
            with open(local_path, 'rb') as f:
                data = f.read()
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'max-age=3600')
            self.end_headers()
            self.wfile.write(data)
            return
        self._send(404, {'ok': False, 'error': '文件不存在'})

    def _send_html(self):
        """返回 ComfyUI 控制台网页"""
        html = _WEBPAGE.replace('__COMFY_URL__', config.COMFY_URL)
        body = html.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        # 禁止缓存：确保浏览器每次拿最新 JS（避免旧 JS 导致功能失效）
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = self.path.split('?')[0]
        try:
            body = self._read_body()
            if path == '/v1/chat/completions':
                self._handle_llm_proxy(body)
            elif path == '/v1/images/generations' or path == '/v1/images/edits':
                # [2026-10-01 BeefTV] edits 与 generations 同处理器：_handle_openai_images
                # 本来就靠 body.image(base64) 判编辑，multipart 已在 _read_body 转好 base64。
                # edits 强制要求参考图；model 缺省时按端点补 edit 模型名。
                if path == '/v1/images/edits':
                    if not (body.get('image') or body.get('image[]')):
                        self._send(400, {'error': {'message': '该模型需要参考图：请在请求体带 image(base64)'}})
                        return
                    body.setdefault('model', 'qwen-image-2.1-edit')
                self._handle_openai_images(body)
            elif path == '/v1/videos/generations':
                # [2026-10-26] 已弃用，只回 410（原因见 _handle_openai_videos 的注释）
                self._handle_openai_videos(body)
            elif path == '/v1/videos':
                # [2026-10-05] BeefTV 等走 newapi/OpenAI 风格的客户端打这个路径。
                # /video（Toonflow 用的那个）行为一律不动，
                # 这里只做路径归一：把 body 洗成 /video 认识的形式后转给 _handle_video。
                self._handle_v1_videos_alias(body)
            elif path == '/api/v3/contents/generations/tasks':
                # [2026-10-04 CDTV] Ark 视频任务提交（异步：立即回 {id}，后台线程跑 H3）
                self._handle_ark_video_submit(body)
            elif path == '/v1/audio/generations':
                self._handle_openai_audio(body)
            elif path == '/v1/audio/speech':
                self._handle_openai_audio_speech(body)
            elif path == '/v1/voice_design' or (path.startswith('/v1/m/') and path.endswith('/voice_design')):
                # [2026-10-04 CDTV] MiniMax voice_design 协议兼容层（CDTV 音频模型只认这个）。
                # CDTV 上游请求体不带 model 字段（字节码实证），模型选择编码在 apiUrl 路径里：
                # apiUrl=http://127.0.0.1:8090/v1/m/<模型名> → 实际 POST /v1/m/<模型名>/voice_design
                self._handle_minimax_voice_design(body, path)
            elif path == '/prompt' and body.get('prompt'):
                self._handle_comfyui_workflow(body)
            elif path == '/read_file':
                self._handle_read_file(body)
            elif path == '/list_files':
                self._handle_list_files(body)
            elif path == '/generate':
                self._handle_generate(body)
            elif path == '/video':
                self._handle_video(body)
            elif path == '/list_images':
                self._handle_list_images(body)
            elif path == '/list_loras':
                self._handle_list_loras(body)
            elif path == '/upload_lora':
                self._handle_upload_lora(body)
            elif path == '/power_on':
                import power
                import asyncio
                ok = asyncio.run(power.xdn_power_on())
                self._send(200, {'ok': ok, 'action': 'power_on'})
            elif path == '/power_off':
                import power
                import asyncio
                ok = asyncio.run(power.xdn_power_off())
                self._send(200, {'ok': ok, 'action': 'power_off'})
            elif path == '/free':
                r = status.free_memory()
                self._send(200, r)
            elif path == '/interrupt':
                if xdn_is_offline():
                    self._send(200, {'ok': False, 'error': 'XDN 未开机'})
                else:
                    r = status.interrupt()
                    self._send(200, r)
            elif path == '/restart_comfyui':
                if xdn_is_offline():
                    self._send(200, {'ok': False, 'error': 'XDN 未开机'})
                else:
                    r = status.restart_comfyui()
                    self._send(200, r)
            elif path == '/tasks/delete':
                global TASKS
                tid = body.get('id', '')
                before = len(TASKS)
                TASKS = [t for t in TASKS if t['id'] != tid]
                _save_tasks()  # ⚠️ 删除后必须持久化，否则重启后记录又回来
                self._send(200, {'ok': True, 'removed': before - len(TASKS)})
            elif path == '/clip_add':
                # 剪贴板图片持久化（dataUrl → runs/clip/）
                data_url = body.get('dataUrl', '')
                if not data_url:
                    self._send(400, {'ok': False, 'error': '需要 dataUrl'})
                    return
                try:
                    fname = _clip_save(data_url)
                except Exception as e:
                    self._send(500, {'ok': False, 'error': f'剪贴板保存失败: {e}'})
                    return
                self._send(200, {'ok': True, 'name': fname})
            elif path == '/prompt_hist':
                # 提示词历史（服务器端共享）：{kind, prompt} 添加 / {kind, index} 删除 / {kind, clear} 清空
                kind = body.get('kind', 'img')
                if kind not in PROMPT_HIST:
                    kind = 'img'
                if body.get('clear'):
                    PROMPT_HIST[kind] = []
                    _save_prompt_hist()
                elif body.get('prompt', '').strip():
                    _hist_add(kind, body.get('prompt'))
                elif 'index' in body and isinstance(body.get('index'), int):
                    i = body['index']
                    if 0 <= i < len(PROMPT_HIST[kind]):
                        del PROMPT_HIST[kind][i]
                        _save_prompt_hist()
                self._send(200, {'ok': True, 'hist': PROMPT_HIST[kind]})
            elif path == '/reverse_prompt':
                self._handle_reverse_prompt(body)
            else:
                self._send(404, {'ok': False, 'error': 'not found'})
        except Exception as e:
            self._send(500, {'ok': False, 'error': str(e)})

    def do_DELETE(self):
        """删除本地历史图片文件（/output/{文件名}）或剪贴板图片（/clip/{文件名}）"""
        import urllib.parse as _up
        path = self.path.split('?')[0]
        try:
            if path.startswith('/clip/'):
                fname = _up.unquote(path.split('/')[-1])
                lp = os.path.join(CLIP_DIR, fname)
                if os.path.isfile(lp):
                    os.remove(lp)
                    self._send(200, {'ok': True, 'deleted': fname})
                else:
                    self._send(404, {'ok': False, 'error': 'clip 文件不存在'})
                return
            if not path.startswith('/output/'):
                self._send(404, {'ok': False, 'error': 'not found'})
                return
            fname = _up.unquote(path.split('/')[-1])
            # 从 OUTPUTS 或 runs 目录找文件删除
            local = OUTPUTS.get(fname)
            if not local or not os.path.exists(local):
                local = None
                for root, _, files in os.walk(config.RUNS_DIR):
                    if fname in files:
                        local = os.path.join(root, fname)
                        break
            if local and os.path.exists(local):
                os.remove(local)
                OUTPUTS.pop(fname, None)
                # 同步删除任务记录并持久化（否则重启后记录还在、文件没了）
                global TASKS
                TASKS = [t for t in TASKS if t.get('task_id') != fname]
                _save_tasks()
                self._send(200, {'ok': True, 'deleted': fname})
            else:
                self._send(404, {'ok': False, 'error': '文件不存在'})
        except Exception as e:
            self._send(500, {'ok': False, 'error': str(e)})

    @staticmethod
    def _parse_ratio(ratio_str):
        """比例字符串 → (width, height)"""
        m = {'16:9': (1536, 864), '9:16': (864, 1536), '1:1': (1024, 1024),
             '4:3': (1280, 960), '3:4': (960, 1280), '21:9': (1680, 720),
             '3:2': (1344, 896), '2:3': (896, 1344), '2:1': (1536, 768)}
        r = ratio_str.strip().split(' ')[0]
        return m.get(r)

    def _handle_llm_proxy(self, body):
        """LLM proxy: POST /v1/chat/completions → litellm:4000
        [2026-09-30] 支持 stream:true SSE 透传（Toonflow 等流式客户端需要；
        原来一律 json.loads 整包，SSE 流直接 500）。非流式行为不变。"""
        import urllib.request
        try:
            fwd = json.dumps(body).encode()
            headers = {'Content-Type': 'application/json'}
            # Pass through auth header from client, or use default litellm key
            auth = self.headers.get('Authorization', '')
            headers['Authorization'] = auth if auth else 'Bearer sk-200418'
            req = urllib.request.Request('http://127.0.0.1:4000/v1/chat/completions',
                data=fwd, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=300) as resp:
                if body.get('stream'):
                    # SSE 透传：逐块原样转发，结束关连接（HTTP/1.0 默认行为）
                    self.send_response(200)
                    self.send_header('Content-Type', resp.headers.get('Content-Type') or 'text/event-stream')
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('Connection', 'close')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()
                    while True:
                        chunk = resp.read(4096)
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            break
                    return
                self._send(200, json.loads(resp.read()))
        except urllib.error.HTTPError as e:
            data = e.read().decode('utf-8', errors='replace')
            try:
                self._send(e.code, json.loads(data) or {})
            except ValueError:
                self._send(e.code, {'error': {'message': data[:500] or 'upstream error'}})
        except Exception as e:
            self._send(500, {'error': {'message': str(e)}})

    def _handle_v1_videos_alias(self, body):
        """[2026-10-05] /v1/videos 兼容入口（给 BeefTV 等 newapi/OpenAI 风格客户端）。

        /video（Toonflow）的行为不动，这里只把不同来源的
        字段名归一后转给 _handle_video，行为与 /video 完全一致：
          prompt  <- prompt / text
          duration<- duration / seconds / duration_seconds（秒，转 float）
          aspect  <- aspect / ratio / size（"W:H" 归一为 "W:H"）
          first_image <- first_image / image / input_reference / first_frame_image
                          （base64 或 data URL，剥掉 data:image/...;base64, 前缀）
          last_image  <- last_image / last_frame_image
        模型名接受 h3-video（首尾帧实现）与 h3-ref（参考复刻 Ref2VA：图片当角色参考而非首帧），
        其它模型名给出明确 400。
        """
        if not isinstance(body, dict):
            self._send(400, {'error': {'message': 'invalid request body'}})
            return

        model = str(body.get('model') or 'h3-video').strip().lower()
        # 🔴 给 BeefTV 用的参考模式模型名必须含 "video"：它拉完列表按名字启发式分视频模型
        # （web/src/stores/use-config-store.ts isVideoModelName），h3-ref 这种不含的会被归成文本模型拉不到。
        if model not in ('h3-video', 'minimax-h3', 'h3', 'h3-ref', 'h3-ref-video', 'minimax-h3-ref', 'h3-ref2v'):
            self._send(400, {'error': {
                'message': f'unsupported video model: {model}',
                'supported': ['h3-video', 'h3-ref'],
            }})
            return

        prompt = body.get('prompt') or body.get('text') or ''

        def _dur():
            for k in ('duration', 'seconds', 'duration_seconds', 'video_seconds', 'length'):
                v = body.get(k)
                if v not in (None, ''):
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        pass
            return None

        def _aspect():
            for k in ('aspect', 'ratio', 'aspect_ratio', 'size', 'resolution_name'):
                v = body.get(k)
                if v:
                    return str(v)
            return '16:9'

        def _pp():
            """后处理开关。默认 False（AI 通道出干净素材）。
            传 postprocess / post_process / upscale 任一真值才开启插帧+放大+颗粒。"""
            for k in ('postprocess', 'post_process', 'premium', 'finish'):
                if k in body and body.get(k) is not None:
                    v = body.get(k)
                    if isinstance(v, str):
                        return v.strip().lower() in ('1', 'true', 'yes', 'on')
                    return bool(v)
            return False

        def _b64(*keys):
            for k in keys:
                v = body.get(k)
                if v:
                    s = str(v)
                    if s.startswith('data:') and 'base64,' in s:
                        s = s.split('base64,', 1)[1]
                    return s
            return None

        new_body = {
            'prompt': prompt,
            'duration': _dur() if _dur() is not None else 7,
            'aspect': _aspect(),
            # [2026-10-26] seed 原来在这里被丢掉：上层传了也进不了工作流，导致重复提交拿缓存。
            # 客户端叫 seed / noise_seed / random_seed 都收。
            'seed': body.get('seed', body.get('noise_seed', body.get('random_seed'))),
            # [2026-10-27 老大令] /v1/videos 是 AI 通道，默认出**干净素材**：不插帧、不放大、
            # 不加胶片颗粒（后期还要二次加工）。要带后处理显式传 postprocess: true。
            # 前端 /video 界面走老行为（默认 True），不受影响。
            'postprocess': _pp(),
        }
        if model in ('h3-ref', 'h3-ref-video', 'minimax-h3-ref', 'h3-ref2v'):
            # [2026-10-04] 参考复刻模式：图进 ref_image_0..8 当 <Picture N> 角色/三视图参考，
            # 而不是首帧。多图来源：images/ref_images 列表（JSON 或多文件 multipart），否则取单图字段。
            raw = body.get('ref_images') or body.get('images') or body.get('image[]')
            if not isinstance(raw, list):
                _one = _b64('ref_image', 'image', 'input_reference', 'reference_image',
                            'input_image', 'image_url')
                raw = [_one] if _one else []
            _refs = []
            for _it in raw:
                _s = str(_it)
                if _s.startswith('data:') and 'base64,' in _s:
                    _s = _s.split('base64,', 1)[1]
                if _s:
                    _refs.append(_s)
            new_body['mode'] = 'ref'
            new_body['ref_images'] = _refs
        else:
            first = _b64('first_image', 'image', 'input_reference', 'first_frame_image',
                        'reference_image', 'input_image', 'image_url', 'image_ref')
            last = _b64('last_image', 'last_frame_image', 'end_image')
            if first:
                new_body['first_image'] = first
            if last:
                new_body['last_image'] = last

        if not new_body['prompt']:
            self._send(400, {'ok': False, 'error': 'prompt required'})
            return

        self._handle_video(new_body)

    def _handle_openai_videos(self, body):
        """[2026-10-26 弃用] POST /v1/videos/generations —— 保留空壳只回 410。

        原实现走模板 templates/minimax_h3（文生视频）.json，那个模板是
        1344×768 / 73 帧 + FL_RIFE 2x 插帧 + ImageScaleBy ×2，像素量约是生产路径
        （544×960 / 53 帧、不插帧）的 2.4 倍，20G 卡在 SamplerCustomAdvanced 直接 OOM
        （2026-10-26 03:27 实测 task b3aa84b3）；模板本身也比当前节点版本旧
        （SaveImageAdvanced 缺 bit_depth / input_color_space，输出被忽略）。
        日志统计：该路径历史总调用 3 次（10-02~10-04，均为自测），此后零调用。
        需要视频请用 POST /v1/videos（生产入口，走 xdn_client.gen_video）。
        """
        self._send(410, {'error': {
            'message': 'POST /v1/videos/generations 已弃用，请改用 POST /v1/videos',
            'deprecated': True,
            'use': '/v1/videos',
        }})

    def _handle_openai_audio(self, body):
        """OpenAI-compatible audio: POST /v1/audio/generations
        model: yue2 / stable-audio / ace-step
        body: {model, prompt, lyrics, style, duration}"""
        prompt = body.get('prompt', '')
        lyrics = body.get('lyrics', '')
        style = body.get('style', '')
        model = (body.get('model') or 'yue2').lower()
        try:
            import template_engine
            # Map model to workflow template
            tpl_map = {
                'yue2': 'YuE2-music.json',
                'yue2-music': 'YuE2-music.json',
                'yue2-cover': 'YuE2-cover.json',
                'ace-step': 'ACE-Step.json',
                'stable-audio': 'StableAudio3.json',
                'stable-audio-3': 'StableAudio3.json',
            }
            tpl = tpl_map.get(model, 'YuE2-music.json')
            # Load from music workflows directory
            import os
            wf_dir = os.path.join(os.path.dirname(config.COMFY_URL.replace('http://', '').split(':')[0].replace('/', '')), '')
            # Try loading from template engine first, then from XDN workflow dir
            ui, path = template_engine.load_template(tpl)
            if not ui:
                # Try reading from XDN music workflows
                import urllib.request
                wf_url = config.COMFY_URL.replace(':8000', ':8000') + '/user/default/workflows/' + '音乐/' + tpl
                # Actually, workflows are on disk, not served via HTTP. Let's use a different approach.
                self._send(500, {'error': {'message': f'template not found: {tpl}. Use ComfyUI UI at 100.119.140.33:8000 for music generation.'}})
                return
            # [2026-10-26] style 显式直传优先（docstring 承诺的 body.style 此前被
            # `prompt or lyrics or style` 拆分逻辑吞掉——lyrics 以 [verse] 开头时
            # 会把 "verse" 当曲风、style 字段整个丢失，MiniMax v3 两首翻车实证）。
            # instructions（BeefTV 声音指令）仍最高优先。
            style_in = str(body.get('style') or '').strip()
            if style_in:
                # 🔴 [2026-10-26 修] 这分支原来不赋值 lyric_part，导致下面 ACE-Step 的
                # `_ensure_ace_sections(lyric_part)` 抛 UnboundLocalError ——
                # 凡带 style 的音乐请求（comfyui大师 出歌默认带曲风）一律 500。
                lyric_part = str(lyrics or '').strip()
                params = {'style': body.get('instructions') or style_in,
                          'prompt': lyric_part, 'lyrics': lyric_part}
            else:
                # [2026-10-26] prompt 与 lyrics 分字段显式传入时直接就位，不走拆分。
                # 🔴 此前 `_split_style_lyrics(prompt or lyrics or style)` 会无视独立的
                # lyrics 字段：comfyui大师 传 prompt=风格句+lyrics=带标签歌词，结果风格句
                # 被整体填进歌词槽唱出来（首单实证）。instructions（BeefTV 声音指令）仍最高优先。
                _p_in = str(prompt or '').strip()
                _l_in = str(lyrics or '').strip()
                if _p_in and _l_in:
                    style_part = body.get('instructions') or _p_in
                    lyric_part = _l_in
                else:
                    style_part, lyric_part = _split_style_lyrics(prompt or lyrics or style, body.get('instructions'))
                params = {
                    'prompt': lyric_part,
                    'lyrics': lyric_part,
                    # [2026-10-04] [关键词] 进曲风槽、正文进歌词槽；instructions 最高优先
                    'style': style_part,
                }
            if tpl == 'ACE-Step.json':  # [2026-10-05] ACE 无段落标签=纯伴奏，自动补
                params['prompt'] = params['lyrics'] = _ensure_ace_sections(lyric_part)
            # 音乐模板是 API 格式（class_type/inputs），不走 UI→API 转换
            if isinstance(ui, dict) and 'nodes' not in ui and any(
                isinstance(v, dict) and 'class_type' in v for v in ui.values()
            ):
                api = json.loads(json.dumps(ui))
                text_map = {
                    '{{PROMPT}}': params['prompt'],
                    '{{LYRICS}}': params['lyrics'],
                    '{{STYLE}}': params['style'],
                }
                def _sub(o):
                    if isinstance(o, str):
                        for k, v in text_map.items():
                            if k in o:
                                o = o.replace(k, v)
                        return o
                    if isinstance(o, dict):
                        return {k: _sub(v) for k, v in o.items()}
                    if isinstance(o, list):
                        return [_sub(v) for v in o]
                    return o
                api = _sub(api)
                # API 格式音乐模板不走 ui_to_api，产物前缀在这里统一
                template_engine._unify_save_prefix(api, template_engine.auto_save_prefix(tpl))
            else:
                result = template_engine.ui_to_api(ui, params=params, save_prefix=template_engine.auto_save_prefix(tpl))
                api = result[0] if isinstance(result, tuple) else result
            if api:
                import urllib.request
                _apply_audio_duration(api, params.get('lyrics') or params.get('prompt') or '', body, params.get('style'))
                _randomize_seeds(api, (body or {}).get('seed'))
                fwd = json.dumps({'prompt': api, 'client_id': 'openai_audio'}).encode()
                req = urllib.request.Request(config.COMFY_URL + '/prompt',
                    data=fwd, headers={'Content-Type': 'application/json'}, method='POST')
                with urllib.request.urlopen(req, timeout=30) as resp:
                    resp_data = json.loads(resp.read())
                pid = resp_data.get('prompt_id', '')
                # [2026-10-26] 异步音乐接口补记录：后台线程等出片后写进「计算记录」
                if pid:
                    _record_audio_async(pid, params.get('lyrics') or params.get('prompt') or '', tpl, model)
                # [2026-10-27 老大令] 回包把「去哪查结果」写死，agent 不用猜、不用重复提交
                self._send(200, {
                    'ok': True, 'id': pid, 'object': 'audio', 'status': 'processing',
                    'model': model, 'template': tpl,
                    'poll_url': '/v1/audio/generations/' + pid,
                    'poll_hint': '每 20~30 秒 GET 一次 poll_url，status=succeeded 即为成品；'
                                 'processing 期间禁止重复提交同一首（一次提交只出一份）',
                })
                return
            self._send(500, {'error': {'message': 'template build failed'}})
        except Exception as e:
            self._send(500, {'error': {'message': str(e)}})

    def _handle_openai_audio_speech(self, body):
        """[2026-10-03 BeefTV] OpenAI 同步 TTS 协议适配：POST /v1/audio/speech
        BeefTV 音频渠道走 /audio/speech（同步返回二进制音频流）。内部复用
        /v1/audio/generations 的模板提交逻辑 → 轮询 XDN history 直到完成 →
        从 /view 拉生成好的音频文件原样返回。"""
        import urllib.request
        import urllib.parse
        import os
        model = (body.get('model') or 'yue2').lower()
        text = body.get('input') or body.get('prompt') or body.get('lyrics') or ''
        if not str(text).strip():
            self._send(400, {'error': {'message': 'input 不能为空'}})
            return
        tpl_map = {
            'yue2': 'YuE2-music.json',
            'yue2-music': 'YuE2-music.json',
            'yue2-cover': 'YuE2-cover.json',
            'ace-step': 'ACE-Step.json',
            'stable-audio': 'StableAudio3.json',
            'stable-audio-3': 'StableAudio3.json',
        }
        tpl = tpl_map.get(model, 'YuE2-music.json')
        try:
            import template_engine
            ui, _ = template_engine.load_template(tpl)
            if not ui:
                self._send(500, {'error': {'message': f'template not found: {tpl}'}})
                return
            style_part, lyric_part = _split_style_lyrics(text, body.get('instructions'))
            params = {'prompt': lyric_part, 'lyrics': lyric_part, 'style': style_part}
            if tpl == 'ACE-Step.json':  # [2026-10-05] ACE 无段落标签=纯伴奏，自动补
                params['prompt'] = params['lyrics'] = _ensure_ace_sections(lyric_part)
            if isinstance(ui, dict) and 'nodes' not in ui and any(
                isinstance(v, dict) and 'class_type' in v for v in ui.values()
            ):
                api = json.loads(json.dumps(ui))
                text_map = {
                    '{{PROMPT}}': params['prompt'],
                    '{{LYRICS}}': params['lyrics'],
                    '{{STYLE}}': params['style'],
                }
                def _sub(o):
                    if isinstance(o, str):
                        for k, v in text_map.items():
                            if k in o:
                                o = o.replace(k, v)
                        return o
                    if isinstance(o, dict):
                        return {k: _sub(v) for k, v in o.items()}
                    if isinstance(o, list):
                        return [_sub(v) for v in o]
                    return o
                api = _sub(api)
                # API 格式音乐模板不走 ui_to_api，产物前缀在这里统一
                template_engine._unify_save_prefix(api, template_engine.auto_save_prefix(tpl))
            else:
                result = template_engine.ui_to_api(ui, params=params, save_prefix=template_engine.auto_save_prefix(tpl))
                api = result[0] if isinstance(result, tuple) else result
            if not api:
                self._send(500, {'error': {'message': 'template build failed'}})
                return
            try:
                _dbg = {}
                for _nid, _n in (api.items() if isinstance(api, dict) else []):
                    if isinstance(_n, dict) and isinstance(_n.get('inputs'), dict):
                        for _k in ('value', 'text', 'caption', 'lyrics', 'style_prompt', 'tags'):
                            if _k in _n['inputs']:
                                _dbg['%s.%s' % (_nid, _k)] = str(_n['inputs'][_k])[:80]
                print('[audio/speech] model=%r response_format=%r slots=%s' % (
                    model, body.get('response_format'), json.dumps(_dbg, ensure_ascii=False)), flush=True)
            except Exception:
                pass
            # [2026-10-05] 实验旋钮：body.cfg_scale 可覆盖 KSampler cfg / 节点 cfg_scale（查 caption 服从度用）
            try:
                _cfg = float(body.get('cfg_scale') or 0)
            except (TypeError, ValueError):
                _cfg = 0.0
            if _cfg > 0:
                for _n in (api.values() if isinstance(api, dict) else []):
                    if isinstance(_n, dict) and isinstance(_n.get('inputs'), dict):
                        if 'cfg_scale' in _n['inputs']:
                            _n['inputs']['cfg_scale'] = _cfg
                        if 'cfg' in _n['inputs']:
                            _n['inputs']['cfg'] = _cfg
                print('[audio/speech] cfg 覆盖 -> %s' % _cfg, flush=True)
            # [2026-10-05] 时长自适应（body.duration 显式指定优先）
            _apply_audio_duration(api, lyric_part, body, style_part)
            _randomize_seeds(api, (body or {}).get('seed'))
            fwd = json.dumps({'prompt': api, 'client_id': 'openai_speech'}).encode()
            req = urllib.request.Request(config.COMFY_URL + '/prompt',
                data=fwd, headers={'Content-Type': 'application/json'}, method='POST')
            with urllib.request.urlopen(req, timeout=30) as resp:
                pid = json.loads(resp.read()).get('prompt_id', '')
            if not pid:
                self._send(500, {'error': {'message': 'comfyui submit failed'}})
                return
            # 轮询 history 直到出结果（最长 30 分钟，覆盖整首歌生成）
            import time as _t
            deadline = _t.time() + 1800
            outputs = None
            while _t.time() < deadline:
                _t.sleep(6)
                try:
                    with urllib.request.urlopen(f'{config.COMFY_URL}/history/{pid}', timeout=20) as r2:
                        h = json.load(r2)
                except Exception:
                    continue
                if pid in h:
                    st = h[pid].get('status', {})
                    if st.get('status_str') == 'error':
                        # [2026-10-05] 提取 execution_error 的节点名+异常摘要，别把整串消息甩给画布
                        detail = str(st.get('messages', ''))[:300]
                        for _m in st.get('messages', []):
                            if _m[0] == 'execution_error':
                                detail = '%s: %s' % (_m[1].get('node_type', '?'),
                                                     str(_m[1].get('exception_message', ''))[:200])
                                break
                        self._send(500, {'error': {'message': f'生成失败: {detail}'}})
                        return
                    outputs = h[pid].get('outputs')
                    if outputs:
                        break
            if not outputs:
                self._send(500, {'error': {'message': '生成超时（30 分钟）'}})
                return
            # 提取音频产物（SaveAudioAdvanced 等输出键 audio/audios）
            found = None
            for node_out in outputs.values():
                for key in ('audio', 'audios'):
                    arr = node_out.get(key)
                    if isinstance(arr, list) and arr:
                        found = arr[0]
                        break
                if found:
                    break
            if not found or not found.get('filename'):
                self._send(500, {'error': {'message': '上游无音频产物'}})
                return
            q = urllib.parse.urlencode({'filename': found['filename'],
                                        'subfolder': found.get('subfolder', ''),
                                        'type': found.get('type', 'output')})
            with urllib.request.urlopen(f'{config.COMFY_URL}/view?{q}', timeout=120) as r3:
                data = r3.read()
            ext = found['filename'].rsplit('.', 1)[-1].lower()
            # [2026-10-05] 按客户端 response_format 转码：yue2 出 FLAC 被存成 .mp3 播放
            # 会出电流噪声（解码器误配），客户端要 wav 就给真 wav（老大实测 wav 明显减轻）
            want = str(body.get('response_format') or '').lower()
            if want and want in ('mp3', 'wav', 'flac', 'ogg') and want != ext:
                try:
                    import shutil as _sh
                    import subprocess as _sp
                    import tempfile as _tf
                    ff = _sh.which('ffmpeg') or r'C:\Users\oadan\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe'
                    with _tf.NamedTemporaryFile(suffix='.' + ext, delete=False) as f_in:
                        f_in.write(data)
                        _in_name = f_in.name
                    _out_name = _in_name.rsplit('.', 1)[0] + '.' + want
                    _cmd = [ff, '-y', '-i', _in_name]
                    # [2026-10-05] 可选去噪（body.denoise）：SA3 medium 声码器高频嘶声 mitigation
                    if str(body.get('denoise') or '') in ('1', 'true', 'True'):
                        _cmd += ['-af', 'highpass=f=60,lowpass=f=16000,afftdn=nf=-25']
                    _cmd.append(_out_name)
                    _sp.run(_cmd, capture_output=True, timeout=300)
                    if os.path.exists(_out_name) and os.path.getsize(_out_name) > 1024:
                        with open(_out_name, 'rb') as f2:
                            data = f2.read()
                        ext = want
                    for _p in (_in_name, _out_name):
                        try:
                            os.remove(_p)
                        except Exception:
                            pass
                except Exception as _ce:
                    print('[audio/speech] 转码失败（原格式返回）: %s' % _ce, flush=True)
            ctype = {'flac': 'audio/flac', 'mp3': 'audio/mpeg', 'wav': 'audio/wav',
                     'ogg': 'audio/ogg', 'm4a': 'audio/mp4'}.get(ext, 'application/octet-stream')
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self._send(500, {'error': {'message': f'audio/speech: {e}'}})

    def _handle_minimax_voice_design(self, body, path='/v1/voice_design'):
        """[2026-10-04 CDTV] MiniMax voice_design 协议兼容层：CDTV（即梦桌面壳）的音频模型
        只会 POST {apiUrl}/voice_design，请求体只有 {prompt, preview_text}（不带 model！），
        响应读**顶层** trial_audio（bytes.fromhex 十六进制音频）+顶层 voice_id+base_resp.status_code。
        模型选择从 URL 路径 /v1/m/<模型名>/voice_design 解析；产物 mp3 hex 返回。"""
        import urllib.request
        import urllib.parse
        model = 'yue2-music'
        seg = path.split('/')
        # /v1/m/<model>/voice_design
        if len(seg) >= 5 and seg[1] == 'v1' and seg[2] == 'm':
            model = urllib.parse.unquote(seg[3]).lower()
        model = str(body.get('model') or model).lower()
        print('[voice_design] path=%s model=%s prompt=%r preview=%r' % (
            path, model, str(body.get('prompt'))[:40], str(body.get('preview_text'))[:30]), flush=True)
        text = body.get('prompt') or body.get('preview_text') or body.get('lyrics') or ''
        if not str(text).strip():
            self._send(200, {'data': {}, 'base_resp': {'status_code': 1002, 'status_msg': 'prompt 为空'}})
            return
        tpl_map = {
            'yue2': 'YuE2-music.json', 'yue2-music': 'YuE2-music.json', 'yue2-cover': 'YuE2-cover.json',
            'ace-step': 'ACE-Step.json',
            'stable-audio': 'StableAudio3.json', 'stable-audio-3': 'StableAudio3.json',
        }
        tpl = tpl_map.get(model, 'YuE2-music.json')
        try:
            import template_engine
            ui, _path = template_engine.load_template(tpl)
            if not ui:
                self._send(200, {'data': {}, 'base_resp': {'status_code': 1004, 'status_msg': '模板不存在: ' + tpl}})
                return
            if isinstance(ui, dict) and 'nodes' not in ui and any(
                isinstance(v, dict) and 'class_type' in v for v in ui.values()
            ):
                api = json.loads(json.dumps(ui))
                style_part, lyric_part = _split_style_lyrics(text, body.get('instructions'))
                text_map = {'{{PROMPT}}': lyric_part, '{{LYRICS}}': lyric_part, '{{STYLE}}': style_part}
                if tpl == 'ACE-Step.json':  # [2026-10-05] ACE 无段落标签=纯伴奏，自动补
                    _tagged = _ensure_ace_sections(lyric_part)
                    text_map['{{PROMPT}}'] = text_map['{{LYRICS}}'] = _tagged
                def _sub(o):
                    if isinstance(o, str):
                        for k, v in text_map.items():
                            if k in o:
                                o = o.replace(k, v)
                        return o
                    if isinstance(o, dict):
                        return {k: _sub(v) for k, v in o.items()}
                    if isinstance(o, list):
                        return [_sub(v) for v in o]
                    return o
                api = _sub(api)
                # API 格式音乐模板不走 ui_to_api，产物前缀在这里统一
                template_engine._unify_save_prefix(api, template_engine.auto_save_prefix(tpl))
            else:
                result = template_engine.ui_to_api(ui, params={'prompt': str(text), 'lyrics': str(text),
                                                               'style': 'Pop, Happy, Upbeat'},
                                                   save_prefix=template_engine.auto_save_prefix(tpl))
                api = result[0] if isinstance(result, tuple) else result
            if not api:
                self._send(200, {'data': {}, 'base_resp': {'status_code': 1004, 'status_msg': '模板构建失败'}})
                return
            ready = ensure_xdn_ready()
            if not ready.get('ok'):
                self._send(200, {'data': {}, 'base_resp': {'status_code': 1002, 'status_msg': ready.get('error') or 'XDN 不可用'}})
                return
            _apply_audio_duration(api, str(text), body, style_part)
            _randomize_seeds(api, (body or {}).get('seed'))
            fwd = json.dumps({'prompt': api, 'client_id': 'vd_audio'}).encode()
            req = urllib.request.Request(config.COMFY_URL + '/prompt',
                data=fwd, headers={'Content-Type': 'application/json'}, method='POST')
            with urllib.request.urlopen(req, timeout=30) as resp:
                pid = json.loads(resp.read()).get('prompt_id', '')
            if not pid:
                self._send(200, {'data': {}, 'base_resp': {'status_code': 1004, 'status_msg': 'comfyui 提交失败'}})
                return
            deadline = time.time() + 1800
            outputs = None
            while time.time() < deadline:
                time.sleep(6)
                try:
                    with urllib.request.urlopen(f'{config.COMFY_URL}/history/{pid}', timeout=20) as r2:
                        h = json.load(r2)
                except Exception:
                    continue
                if pid in h:
                    st = h[pid].get('status', {})
                    if st.get('status_str') == 'error':
                        self._send(200, {'data': {}, 'base_resp': {'status_code': 1004, 'status_msg': f"生成失败: {str(st.get('messages',''))[:200]}"}})
                        return
                    outputs = h[pid].get('outputs')
                    if outputs:
                        break
            if not outputs:
                self._send(200, {'data': {}, 'base_resp': {'status_code': 1004, 'status_msg': '生成超时'}})
                return
            found = None
            for node_out in outputs.values():
                for key in ('audio', 'audios'):
                    arr = node_out.get(key)
                    if isinstance(arr, list) and arr:
                        found = arr[0]
                        break
                if found:
                    break
            if not found or not found.get('filename'):
                self._send(200, {'data': {}, 'base_resp': {'status_code': 1004, 'status_msg': '上游无音频产物'}})
                return
            q = urllib.parse.urlencode({'filename': found['filename'],
                                        'subfolder': found.get('subfolder', ''),
                                        'type': found.get('type', 'output')})
            with urllib.request.urlopen(f'{config.COMFY_URL}/view?{q}', timeout=300) as r3:
                data = r3.read()
            ext = found['filename'].rsplit('.', 1)[-1].lower()
            fname = 'vd_%s.%s' % (uuid.uuid4().hex[:10], ext if ext in ('mp3', 'wav', 'flac', 'ogg', 'm4a') else 'mp3')
            run_dir = make_run_dir('audio')
            local = os.path.join(run_dir, fname)
            with open(local, 'wb') as f:
                f.write(data)
            OUTPUTS[fname] = local
            add_task('audio', str(text)[:100], fname, local, ok=True, tpl=tpl,
                     xdn_file=found.get('filename') or '')
            # 🔴 CDTV 的 voice_design 解析走 bytes.fromhex(trial_audio)——MiniMax 真格式是
            # **十六进制编码的音频字节**，不是 URL（10-04 实测回 URL 报"未返回 trial_audio"）。
            # CDTV 会把解出来的字节存成 .mp3，故先 ffmpeg 转 mp3（转不动就原样 hex）。
            audio_bytes = data
            try:
                import shutil as _sh
                import subprocess as _sp
                ff = _sh.which('ffmpeg') or r'C:\Users\oadan\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe'
                tmp_out = local + '.conv.mp3'
                r_conv = _sp.run([ff, '-y', '-i', local, '-codec:a', 'libmp3lame', '-b:a', '192k', tmp_out],
                                 capture_output=True, timeout=300)
                if os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 1024:
                    with open(tmp_out, 'rb') as f2:
                        audio_bytes = f2.read()
                    os.remove(tmp_out)
            except Exception as ce:
                print('[voice_design] mp3 转换失败（原样返回）: %s' % ce, flush=True)
            # 🔴 CDTV 读的是顶层 trial_audio/voice_id（_generate_audio 字节码：
            # bytes.fromhex(result.get('trial_audio'))），嵌在 data 里会报"未返回试听音频"
            self._send(200, {
                'trial_audio': audio_bytes.hex(),
                'voice_id': 'local-' + model,
                'audio_url': 'http://127.0.0.1:8090/output/' + urllib.parse.quote(fname),
                'base_resp': {'status_code': 0, 'status_msg': 'succeeded'},
            })
        except Exception as e:
            self._send(200, {'data': {}, 'base_resp': {'status_code': 1004, 'status_msg': 'voice_design: %s' % str(e)[:200]}})

    def _handle_openai_images(self, body):
        """OpenAI compatible image: POST /v1/images/generations"""
        import base64
        import urllib.request
        prompt = body.get('prompt', '')
        size = body.get('size', '1024x1024')
        model = (body.get('model') or '').lower()
        if 'agnes' in model:
            N5105 = 'http://100.110.110.12:8081/v1/images/generations'
            fwd = json.dumps({'model': model, 'prompt': prompt, 'size': size, 'n': 1}).encode()
            req = urllib.request.Request(N5105, data=fwd, headers={'Content-Type': 'application/json'}, method='POST')
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    self._send(200, json.loads(resp.read()))
            except urllib.error.HTTPError as e:
                self._send(e.code, json.loads(e.read().decode()) or {})
            except Exception as e:
                self._send(500, {'error': {'message': str(e)}})
            return
        try:
            parts = size.lower().split('x')
            w, h = int(parts[0]), int(parts[1])
        except Exception:
            w, h = 1024, 1024
        # [2026-10-28 老大令] z-image 超出安全区会出重影/分身 → 等比降级并带回 warning
        zimg_warn = None
        if model.startswith('z-image'):
            w, h, zimg_warn = _clamp_zimage_size(w, h)
        seed = body.get('seed') or int(time.time() * 1000) % (10 ** 8)
        # [2026-10-01 Toonflow] 三类模板路由：文生图 / 图像编辑(img2img) / 反推重绘(caption_img2img)
        tpl_map = {
            'qwen-image-2.1': 'QW_image2.1-\u6587\u751f\u56fe.json',
            'qwen-image': 'QW_image2.1-\u6587\u751f\u56fe.json',
            'krea2': 'Krea2 Turbo-\u6587\u751f\u56fe.json',
            'krea2-turbo': 'Krea2 Turbo-\u6587\u751f\u56fe.json',
            # [2026-10-26] krea2 第二工作流：int8_convrot 底模（muse 版同参同 LoRA，只换主模型）
            'krea2-int8': 'Krea2 int8-\u6587\u751f\u56fe.json',
            'z-image': 'Z-IMAGE\u6587\u751f\u56fe.json',
            # [2026-10-27] Z-Image 双 Cc LoRA 叠加工作流：白皮2.8D@0.6 + 风情万种@0.65
            'z-image-cc': 'Ztest-ZI-Cc-baipi0.6+fqwz0.65.json',
            'qwen-image-2.1-edit': 'QW_image2.1-\u56fe\u50cf\u7f16\u8f91.json',
            'qwen-image-edit': 'QW_image2.1-\u56fe\u50cf\u7f16\u8f91.json',
            'krea2-caption': 'Krea2 Turbo-\u53cd\u63a8\u6587\u751f\u56fe.json',
            'z-image-caption': 'Z-IMAGE-\u53cd\u63a8\u6587\u751f\u56fe.json',
            # [2026-10-28 老大令] krea2 两个角色设定模板 = 图进多视图出，属编辑类（Krea2Edit 架构）
            # 四视图：QuadView LoRA，输出 1536x1024 四视角 + 输入图拼接对比
            'krea2-quadview': 'Krea2 int8-\u89d2\u8272\u8bbe\u5b9a\u56db\u89c6\u56fe.json',
            'krea2-sheet': 'Krea2 int8-\u89d2\u8272\u8bbe\u5b9a\u96c6.json',
        }
        tpl_name = tpl_map.get(model, 'Krea2 Turbo-\u6587\u751f\u56fe.json')
        # 图生图/反推三类：必须带参考图 image(base64)，整体委托 _generate_with_template
        # （内部完成 ensure_xdn_ready、upload_to_xdn、LoadImage 注入、caption 空 prompt 服务端反推、runs 落盘），
        # 产物读回后仍以 OpenAI 兼容 b64_json 返回。尺寸由模板 ImageScaleToTotalPixels 跟随原图，忽略 size。
        if model in ('qwen-image-2.1-edit', 'qwen-image-edit', 'krea2-caption', 'z-image-caption',
                     'krea2-quadview', 'krea2-sheet'):
            img_b64 = body.get('image') or ''
            if not img_b64:
                for k in ('image[]', 'images', 'image[0]'):
                    v = body.get(k) or ''
                    img_b64 = v[0] if isinstance(v, list) and v else (v if isinstance(v, (str, bytes)) else '')
                    if img_b64:
                        break
            if not img_b64:
                self._send(400, {'error': {'message': '\u8be5\u6a21\u578b\u9700\u8981\u53c2\u8003\u56fe\uff1a\u8bf7\u5728\u8bf7\u6c42\u4f53\u5e26 image(base64)'}})
                return
            # [2026-10-01 BeefTV] multipart 文件字段透传的是原始 bytes，跳过 str 专属的 data URI 处理
            if isinstance(img_b64, str) and img_b64.startswith('data:'):
                img_b64 = img_b64.split(',', 1)[-1]  # data URI 兜底
            gbody = {'prompt': prompt, 'image': img_b64, 'seed': seed}
            # [2026-10-28] 反推/图生图同样认 Z-Image 三旋钮，漏了这三个键就等于白传
            for k in ('denoise', 'steps', 'cfg', 'lora_fqwz', 'lora_nipp', 'lora_baipi'):
                if body.get(k) is not None:
                    gbody[k] = body.get(k)
            captured = []
            orig_send = self._send
            def cap_send(code, data, _o=orig_send):
                captured.append((code, data))
            self._send = cap_send
            try:
                self._generate_with_template(gbody, tpl_name)
            finally:
                self._send = orig_send
            code, data = captured[-1] if captured else (500, {'ok': False, 'error': '\u65e0\u54cd\u5e94'})
            if code == 200 and isinstance(data, dict) and data.get('ok') and data.get('file') and os.path.exists(data['file']):
                with open(data['file'], 'rb') as fp:
                    b64 = base64.b64encode(fp.read()).decode()
                _r = {'created': int(time.time()), 'data': [{'b64_json': b64, 'revised_prompt': data.get('prompt', prompt)}]}
                if zimg_warn:
                    _r['warning'] = zimg_warn
                self._send(200, _r)
            else:
                err = data.get('error') if isinstance(data, dict) else str(data)
                self._send(500, {'error': {'message': '\u751f\u56fe\u5931\u8d25: %s' % err}})
            return
        try:
            import template_engine
            ui, path = template_engine.load_template(tpl_name)
            if ui:
                params = {'prompt': prompt, 'width': w, 'height': h, 'seed': seed}
                _add_lora_knobs(params, body)  # [2026-10-28] Z-Image 三旋钮
                result = template_engine.ui_to_api(ui, params=params, save_prefix=template_engine.auto_save_prefix(tpl_name))
                api = result[0] if isinstance(result, tuple) else result
                if api:
                    fwd_body = json.dumps({'prompt': api, 'client_id': 'openai'}).encode()
                    req = urllib.request.Request(config.COMFY_URL + '/prompt', data=fwd_body, headers={'Content-Type': 'application/json'}, method='POST')
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        resp_data = json.loads(resp.read())
                    pid = resp_data.get('prompt_id', '')
                    img_item = generator.wait_output(pid, 'images')
                    if img_item:
                        run_dir = make_run_dir('img')
                        file_path = download_output(img_item, run_dir, 'openai')
                        if file_path and os.path.exists(file_path):
                            with open(file_path, 'rb') as f:
                                b64 = base64.b64encode(f.read()).decode()
                            _r = {'created': int(time.time()), 'data': [{'b64_json': b64, 'revised_prompt': prompt}]}
                            if zimg_warn:
                                _r['warning'] = zimg_warn
                            self._send(200, _r)
                            return
            self._send(500, {'error': {'message': 'generation failed'}})
        except Exception as e:
            self._send(500, {'error': {'message': str(e)}})

    def _handle_read_file(self, body):
        """[2026-10-01 Toonflow] POST /read_file {path} -> {ok, image(b64), name}
        供 Toonflow provider 沙箱读取本机图片（绝对路径 / file:// URL / 裸文件名皆可）。
        只读 png/jpg/jpeg/webp/gif/bmp，限制 32MB；工作区相对路径读不到时报错提示改用绝对路径。"""
        import base64
        raw = str(body.get('path') or '')
        if not raw:
            self._send(400, {'ok': False, 'error': 'path required'})
            return
        p = raw
        if p.lower().startswith('file:///'):
            p = p[8:]
        elif p.lower().startswith('file://'):
            p = p[7:]
        m = __import__('re').match(r'^https?://[^/]+/file://(.+)$', p, __import__('re').IGNORECASE)
        if m:
            p = m.group(1)
        p = p.replace('\\', '/').rstrip('/')
        ext = os.path.splitext(p)[1].lower().lstrip('.')
        if ext not in ('png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp'):
            self._send(400, {'ok': False, 'error': f'不支持的图片格式: .{ext}（仅 png/jpg/jpeg/webp/gif/bmp）'})
            return
        cands = []
        if os.path.isabs(p):
            cands.append(p)
        else:
            # 裸文件名：先查本地 runs 历史目录（与 image_name 行为一致），再试 ComfyUI input
            for root, _, files in os.walk(config.RUNS_DIR):
                if os.path.basename(p) in files:
                    cands.append(os.path.join(root, p))
                    break
            cands.append(os.path.join(config.COMFY_INPUT_DIR, p))
        found = next((c for c in cands if os.path.isfile(c)), None)
        if not found:
            self._send(404, {'ok': False, 'error': f'文件不存在: {raw} —— 工作区相对路径 8090 侧读不到，请改用绝对路径（如 C:\\...）或 8090 已生成图片的文件名'})
            return
        sz = os.path.getsize(found)
        if sz > 32 * 1024 * 1024:
            self._send(400, {'ok': False, 'error': f'图片过大（{sz} bytes，上限 32MB）'})
            return
        with open(found, 'rb') as f:
            b64 = base64.b64encode(f.read()).decode()
        mime = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
                'webp': 'image/webp', 'gif': 'image/gif', 'bmp': 'image/bmp'}[ext]
        self._send(200, {'ok': True, 'name': os.path.basename(found), 'mimeType': mime, 'image': b64})

    def _strip_file_scheme(self, raw_p):
        """[2026-10-01 Toonflow] 把 file:///、http://host/file:///<path> 等形式还原为本地绝对路径；非 file 形式原样返回"""
        p = str(raw_p or '')
        if p.lower().startswith('file:///'):
            return 'file:' in p[8:].lower() and p or p[8:]
        if p.lower().startswith('file://'):
            return p[7:]
        import re as _re
        m = _re.match(r'^https?://[^/]+/file://(.+)$', p, _re.IGNORECASE)
        return m.group(1) if m else p

    def _handle_list_files(self, body):
        """[2026-10-01 Toonflow] POST /list_files {path} -> {ok,path,count,truncated,entries:[{name,path,isFile,size,mtime}]}
        全盘只读目录列表（非递归）：过滤隐藏文件，上限 2000 条；拒绝 UNC 与相对路径。只听 127.0.0.1，风险同 /read_file。"""
        p = self._strip_file_scheme(body.get('path'))
        if not p:
            self._send(400, {'ok': False, 'error': 'path required'})
            return
        if p.startswith('\\\\'):
            self._send(400, {'ok': False, 'error': f'不支持 UNC 网络路径: {p}'})
            return
        if not os.path.isabs(p):
            self._send(400, {'ok': False, 'error': f'必须是绝对路径（如 C:\\...）: {p}'})
            return
        if not os.path.exists(p):
            self._send(404, {'ok': False, 'error': f'路径不存在: {p}'})
            return
        if not os.path.isdir(p):
            self._send(400, {'ok': False, 'error': f'不是目录（单文件请用 GET /file_info）: {p}'})
            return
        try:
            names = sorted(os.listdir(p), key=str.lower)
        except PermissionError:
            self._send(403, {'ok': False, 'error': f'无权限读取目录: {p}'})
            return
        entries, truncated = [], False
        for name in names:
            if name.startswith('.'):
                continue
            fp = os.path.join(p, name)
            try:
                is_file = os.path.isfile(fp)
                st = os.stat(fp)
                entries.append({'name': name, 'path': fp.replace('\\', '/'), 'isFile': is_file,
                                'size': st.st_size if is_file else 0, 'mtime': int(st.st_mtime)})
            except OSError:
                continue
            if len(entries) >= 2000:
                truncated = True
                break
        self._send(200, {'ok': True, 'path': p.replace('\\', '/'), 'count': len(entries),
                         'truncated': truncated, 'entries': entries})

    def _handle_file_info(self):
        """[2026-10-01 Toonflow] GET /file_info?path=<abs> -> {ok,exists,isFile?,size?,mtime?}
        全盘只读单路径探测（仅 stat 不读内容）；拒绝 UNC。"""
        import urllib.parse
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        p = self._strip_file_scheme((qs.get('path') or [''])[0])
        if not p:
            self._send(400, {'ok': False, 'error': 'path required'})
            return
        if p.startswith('\\\\'):
            self._send(400, {'ok': False, 'error': f'不支持 UNC 网络路径: {p}'})
            return
        if not os.path.isabs(p):
            self._send(400, {'ok': False, 'error': f'必须是绝对路径（如 C:\\...）: {p}'})
            return
        if not os.path.exists(p):
            self._send(200, {'ok': True, 'exists': False, 'path': p.replace('\\', '/')})
            return
        st = os.stat(p)
        self._send(200, {'ok': True, 'exists': True, 'path': p.replace('\\', '/'),
                         'isFile': os.path.isfile(p), 'size': st.st_size, 'mtime': int(st.st_mtime)})

    def _handle_generate(self, body):
        """Legacy generate: POST /generate"""
        tpl_name = body.get('template') or 'Krea2 Turbo-\u6587\u751f\u56fe.json'
        self._generate_with_template(body, tpl_name)

    def _handle_comfyui_workflow(self, body):
        """ComfyUI workflow proxy: POST /prompt
        Receives simplified workflow from moha -> detects type -> replaces with 8090 full template -> forwards to XDN"""
        try:
            wf = body.get('prompt', {})
            # Log ALL body fields (not just prompt) to find where size is
            body_keys = {k: v for k, v in body.items() if k != 'prompt'}
            print(f'[debug] body keys: {body_keys}', flush=True)
            class_types = set()
            for n in wf.values():
                if n and n.get('class_type'):
                    class_types.add(n['class_type'])
            # Extract prompt AND dimensions from original workflow
            prompt_text = ''
            width, height = None, None
            for n in wf.values():
                if not n or not n.get('inputs'):
                    continue
                if n.get('class_type') == 'CR Prompt Text':
                    prompt_text = n['inputs'].get('prompt', '')
                elif n.get('class_type') == 'CLIPTextEncode':
                    prompt_text = n['inputs'].get('text', '')
                elif n.get('class_type') == 'EmptyLatentImage':
                    width = n['inputs'].get('width')
                    height = n['inputs'].get('height')
                elif n.get('class_type') == 'ResolutionSelector':
                    ratio = n['inputs'].get('aspect_ratio', '')
                    if ratio and not width:
                        wh = self._parse_ratio(ratio)
                        if wh:
                            width, height = wh
            # Debug: log what we extracted
            import sys
            print(f'[debug] extracted: prompt_len={len(prompt_text)}, width={width}, height={height}', flush=True)
            for n in wf.values():
                if n and n.get('class_type') == 'ResolutionSelector':
                    print(f'[debug] ResolutionSelector: {n["inputs"]}', flush=True)
                    # If aspect_ratio is still default, try to infer from prompt
                    ratio = n['inputs'].get('aspect_ratio', '')
                    if ratio == '1:1 (Square)' and prompt_text:
                        p = prompt_text.lower()
                        if '9:16' in p or 'portrait' in p or '竖' in p:
                            n['inputs']['aspect_ratio'] = '9:16 (Portrait Widescreen)'
                        elif '16:9' in p or 'landscape' in p or '横' in p:
                            n['inputs']['aspect_ratio'] = '16:9 (Widescreen)'
                        elif '3:4' in p:
                            n['inputs']['aspect_ratio'] = '3:4 (Portrait Standard)'
                        elif '4:3' in p:
                            n['inputs']['aspect_ratio'] = '4:3 (Standard)'
                        elif '2:3' in p:
                            n['inputs']['aspect_ratio'] = '2:3 (Portrait Photo)'
                        elif '3:2' in p:
                            n['inputs']['aspect_ratio'] = '3:2 (Photo)'
                        print(f'[fix] ratio inferred: {n["inputs"]["aspect_ratio"]}', flush=True)
                if n and n.get('class_type') == 'EmptyLatentImage':
                    print(f'[debug] EmptyLatentImage inputs: {n["inputs"]}', flush=True)
            # Detect type -> select full template
            is_video = any('H3' in c or 'Video' in c for c in class_types)
            if is_video:
                tpl = 'minimax_h3\uff08\u6587\u751f\u89c6\u9891\uff09.json'
            elif 'z_image' in str(wf).lower() or 'lumina2' in str(wf):
                tpl = 'Z-IMAGE\u6587\u751f\u56fe.json'
            elif 'qwen_image' in str(wf).lower():
                tpl = 'QW_image2.1-\u6587\u751f\u56fe.json'
            else:
                tpl = 'Krea2 Turbo-\u6587\u751f\u56fe.json'
            # Pass through original workflow as-is (just fix model names if needed)
            # Do NOT replace with template - moha's buildComfyuiPromptGraph already handles prompt/ratio
            pass
            # Forward to XDN
            import urllib.request
            fwd_body = json.dumps(body).encode()
            req = urllib.request.Request(
                config.COMFY_URL + '/prompt',
                data=fwd_body,
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    result = json.loads(resp.read())
                    self._send(200, result)
            except urllib.error.HTTPError as e:
                err_body = e.read().decode()
                self._send(e.code, json.loads(err_body) if err_body else {'error': str(e)})
        except Exception as e:
            self._send(500, {'error': {'message': str(e)}})

    def _generate_with_template(self, body, tpl_name):
        """通用模板生成：template 指定 templates/*.json，支持文生图/图生图/视频。
        body: {template, prompt, width, height, seed, steps, cfg, denoise, image(base64)}
        - 图生图/反推模板：image 为 base64，自动上传 XDN input 并注入 LoadImage
        - 反推模板：先调 /reverse_prompt 逻辑反推（服务端），再把结果注入提示词"""
        import time as _t
        _t0 = _t.time()
        import base64, uuid
        prompt = body.get('prompt', '')
        # 加载模板
        ui, path = template_engine.load_template(tpl_name)
        if ui is None:
            self._send(400, {'ok': False, 'error': f'模板不存在: {tpl_name}'})
            return
        tmeta = template_engine.classify_template(ui, tpl_name)
        # 反推模板：prompt 为空时用 image 反推；否则直接用传入 prompt
        remote_img = None
        img_b64 = body.get('image')
        img_name = body.get('image_name')  # 从「所有历史记录」面板选的本地图 task_id
        if tmeta['need_image']:
            if img_b64:
                # [2026-10-01 BeefTV] multipart 文件字段透传原始 bytes，JSON 路径是 base64 str——两种口径都收
                img_bytes = img_b64 if isinstance(img_b64, (bytes, bytearray)) else base64.b64decode(img_b64)
                remote_img = f'svc_tpl_{uuid.uuid4().hex[:8]}.png'
                upload_to_xdn(img_bytes, remote_img)
            elif img_name:
                # 从本地 runs 目录找历史图片 → 上传 XDN input
                local_found = None
                for root, _, files in os.walk(config.RUNS_DIR):
                    if img_name in files:
                        local_found = os.path.join(root, img_name)
                        break
                if local_found:
                    with open(local_found, 'rb') as f:
                        upload_to_xdn(f.read(), img_name)
                    remote_img = img_name
                else:
                    self._send(404, {'ok': False, 'error': f'历史图片不存在: {img_name}'})
                    return
        # 反推：反推模板且未提供 prompt 时，用服务端反推
        if tmeta['need_caption'] and not prompt:
            rev_b64 = img_b64
            if not rev_b64 and img_name:
                # 历史图路径：从本地 runs 目录读文件转 base64 再反推
                for root, _, files in os.walk(config.RUNS_DIR):
                    if img_name in files:
                        try:
                            with open(os.path.join(root, img_name), 'rb') as f:
                                rev_b64 = base64.b64encode(f.read()).decode()
                        except Exception:
                            rev_b64 = None
                        break
            if not rev_b64:
                self._send(400, {'ok': False, 'error': '反推模式需要提供参考图 image'})
                return
            rr = self._reverse_prompt_core(rev_b64)
            prompt = rr.get('prompt', '')
            if not prompt:
                self._send(400, {'ok': False, 'error': f'反推失败: {rr.get("error", "无结果")}'})
                return
        if not prompt:
            # [2026-10-27] 模板自带默认提示词时允许不传 prompt（如 Krea2 编辑模板存着四视图原句），
            # 引擎端「空 prompt 不覆盖」，直接跑模板那句。没有默认提示词的模板照旧 400。
            if not template_engine.template_default_prompt(ui):
                self._send(400, {'ok': False, 'error': 'prompt required（反推模板需要图片反推或直接给 prompt）'})
                return
        # 首尾帧注入：first_image/first_image_name + last_image/last_image_name
        # → 上传 XDN input，按 LoadImage 节点顺序注入（首帧→第1个、尾帧→第2个）
        ff_names = []
        has_ff = False
        for key_prefix in ('first', 'last'):
            ff_b64 = body.get(f'{key_prefix}_image')
            ff_name = body.get(f'{key_prefix}_image_name')
            rname = None
            if ff_b64:
                ff_bytes = base64.b64decode(ff_b64)
                rname = f'svc_{key_prefix}_{uuid.uuid4().hex[:8]}.png'
                upload_to_xdn(ff_bytes, rname)
                has_ff = True
            elif ff_name:
                local_found = None
                for root, _, files in os.walk(config.RUNS_DIR):
                    if ff_name in files:
                        local_found = os.path.join(root, ff_name)
                        break
                if local_found:
                    with open(local_found, 'rb') as f:
                        upload_to_xdn(f.read(), ff_name)
                    rname = ff_name
                    has_ff = True
                else:
                    self._send(400, {'ok': False, 'error': f'历史图片不存在: {ff_name}'})
                    return
            if rname:
                ff_names.append(rname)  # 只收集实际存在的帧，按 [首帧, 尾帧] 顺序，避免尾帧-only 变成 [None, 尾帧]
        # 转换 + 注入
        params = {'prompt': prompt, 'width': body.get('width'), 'height': body.get('height'),
                  'seed': body.get('seed'), 'steps': body.get('steps'),
                  'cfg': body.get('cfg'), 'denoise': body.get('denoise'),
                  'image': remote_img, 'duration': body.get('duration'),
                  'ratio': body.get('ratio')}
        _add_lora_knobs(params, body)  # [2026-10-28] Z-Image 三旋钮
        if ff_names:  # 仅在有帧时注入（文生视频不传 frames）
            params['images'] = ff_names
        # 图生图/反推模板：尺寸由 ImageScaleToTotalPixels 自动匹配原图，不注入用户尺寸
        if tmeta['kind'] in ('caption_img2img', 'img2img'):
            params.pop('width', None)
            params.pop('height', None)
        params = {k: v for k, v in params.items() if v is not None}
        try:
            api, ameta = template_engine.ui_to_api(ui, params=params,
                                                   save_prefix=template_engine.auto_save_prefix(path))
        except Exception as e:
            self._send(500, {'ok': False, 'error': f'模板转换失败: {e}'})
            return
        # 提交 XDN
        ready = ensure_xdn_ready()
        if not ready['ok']:
            self._send(503, {'ok': False, 'error': ready.get('error')})
            return
        global LAST_BOOT
        LAST_BOOT = ready.get('waited', 0)
        try:
            import urllib.request
            req = urllib.request.Request(f'{config.COMFY_URL}/prompt',
                                         data=json.dumps({'prompt': api, 'client_id': 'comfysvc-progress'}).encode('utf-8'),
                                         headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            # [2026-08-20] 读 XDN 返回的具体错误（如 missing_node_type / 节点未安装）
            detail = ''
            try:
                detail = e.read().decode('utf-8', errors='replace')[:400]
            except Exception:
                pass
            self._send(500, {'ok': False, 'error': f'提交失败: HTTP {e.code}' + (f'：{detail}' if detail else '')})
            return
        except Exception as e:
            self._send(500, {'ok': False, 'error': f'提交失败: {e}'})
            return
        pid = resp.get('prompt_id')
        if not pid:
            self._send(500, {'ok': False, 'error': f'提交失败: {resp}'})
            return
        generator.set_current_pid(pid)  # 记录当前任务 pid，进度条只显示该任务真实进度
        # 等输出
        kind = 'images' if ameta['output'] == 'image' else 'images'  # SaveVideo 也在 images 键
        try:
            out = generator.wait_output(pid, 'images')
        except Exception as e:
            self._send(500, {'ok': False, 'error': f'生成失败: {e}'})
            return
        if not out:
            self._send(500, {'ok': False, 'error': '未获得输出'})
            return
        run_dir = make_run_dir('img' if ameta['output'] == 'image' else 'video')
        local = download_output(out, run_dir, '')
        if not local:
            self._send(500, {'ok': False, 'error': '下载产物失败'})
            return
        # [2026-08-20] 下载产物一律按 <模板名>_<序号>.<ext> 自动改名（图片临时预览 ComfyUI_temp_*
        # 与视频输出 Interpolated-* 统一；已同名则序号递增）
        local = _rename_temp_output(local, tpl_name)
        task_id = os.path.basename(local)
        OUTPUTS[task_id] = local
        add_task(ameta['output'], prompt, task_id, local, ok=True, tpl=tpl_name,
                 xdn_file=(out.get('filename') or ''))
        # 不立即释放显存：模型留给连续任务复用（auto_free_loop 空闲 60s 统一释放）
        # [2026-10-26] 直接回持久文件的预览/下载链接：task_id 是 runs 里的最终文件名
        # （_rename_temp_output 改过名），而 history 里那个 ComfyUI_temp_*.png 是 type=temp，
        # 会被 ComfyUI 清理 → agent 拿 temp 名拼链接必然 404（老大实测踩到）。
        _q2 = urllib.parse.quote(task_id)
        _pv = f'https://lecoo.tailb5f10f.ts.net:8090/preview?filename={_q2}&type=output'
        # [2026-10-27] 回产物真实规格（probe_media 已查/已缓存），agent 照抄进 iss；
        # duration 只有视频有值，图片是 None。
        _mi = probe_media(local)
        self._send(200, {'ok': True, 'type': ameta['output'], 'task_id': task_id,
                         'file': local, 'xdn_file': out.get('filename'),
                         'template': tpl_name, 'prompt': prompt,
                         'width': _mi.get('width'), 'height': _mi.get('height'),
                         'duration': _mi.get('duration'),
                         'size_label': ('%dx%d' % (_mi['width'], _mi['height'])) if _mi.get('width') else None,
                         'url_preview': _pv,
                         'url_output': f'https://lecoo.tailb5f10f.ts.net:8090/output/{_q2}',
                         't_boot': LAST_BOOT, 't_total': round(_t.time() - _t0, 1)})

    # ---------- [2026-10-04 CDTV] 火山 Ark v3 视频任务协议兼容层 ----------
    # CDTV（即梦桌面壳，PyInstaller+pywebview）的视频模型只会说 ark task 协议：
    #   POST {apiUrl} body={model, content:[{type:text,text}|{type:image_url,image_url:{url},role:first_frame|last_frame|reference_image}], parameters:{duration,ratio}}
    #   → {"id": task_id}；GET {apiUrl}/{id} → {status: running|succeeded|failed, content:{video_url}}。
    # 本层把它翻译到自家 H3 管线（gen_video 首尾帧 / gen_video_ref2v 参考复刻），
    # 产物走 /output/<file> 提供下载。模型名 h3-ref* 或只有 reference_image 角色 → 参考模式。

    @staticmethod
    def _ark_media_to_b64(url):
        if not url:
            return None
        s = str(url)
        if s.startswith('data:'):
            return s.split('base64,', 1)[1] if 'base64,' in s else None
        if s.startswith('http'):
            try:
                import urllib.request as _ur
                with _ur.urlopen(s, timeout=60) as r:
                    return base64.b64encode(r.read()).decode()
            except Exception as e:
                print('[ark] 拉图失败 %s: %s' % (s[:80], e), flush=True)
                return None
        return None

    def _handle_ark_video_submit(self, body):
        if not isinstance(body, dict):
            self._send(400, {'error': {'code': 'InvalidParameter', 'message': 'body 需为 JSON 对象'}})
            return
        model = str(body.get('model') or 'h3-video').strip().lower()
        prompt = ''
        first_b64 = last_b64 = None
        refs = []
        content = body.get('content')
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                t = str(item.get('type') or '')
                if t == 'text' and item.get('text'):
                    prompt = (prompt + ' ' + str(item['text'])).strip()
                elif t == 'image_url':
                    b64 = self._ark_media_to_b64((item.get('image_url') or {}).get('url') if isinstance(item.get('image_url'), dict) else item.get('image_url'))
                    if not b64:
                        continue
                    role = str(item.get('role') or '')
                    if role == 'first_frame':
                        first_b64 = b64
                    elif role == 'last_frame':
                        last_b64 = b64
                    else:
                        refs.append(b64)
        if not prompt:
            prompt = str(body.get('prompt') or '')
        params = body.get('parameters') if isinstance(body.get('parameters'), dict) else {}
        try:
            duration = float(params.get('duration') or body.get('duration') or 5)
        except (TypeError, ValueError):
            duration = 5
        ratio = str(params.get('ratio') or params.get('resolution_ratio') or body.get('ratio') or '16:9')
        if not prompt:
            self._send(400, {'error': {'code': 'InvalidParameter', 'message': 'prompt 为空'}})
            return
        gen_body = {'prompt': prompt, 'duration': duration, 'aspect': ratio,
                    'seed': params.get('seed', params.get('noise_seed', body.get('seed')))}
        if model.startswith('h3-ref') or (refs and first_b64 is None and last_b64 is None):
            gen_body['mode'] = 'ref'
            gen_body['ref_images'] = refs
            if first_b64:
                gen_body['ref_images'].insert(0, first_b64)
            if last_b64:
                gen_body['ref_images'].append(last_b64)
        else:
            if first_b64:
                gen_body['first_image'] = first_b64
            if last_b64:
                gen_body['last_image'] = last_b64
            if refs:
                gen_body['ref_images'] = refs  # mode 非 ref 时 _handle_video 会忽略，保留给未来
        vid = 'cgt-local-' + uuid.uuid4().hex[:20]
        with ARK_LOCK:
            ARK_JOBS[vid] = {'status': 'running', 'video_url': None, 'error': None,
                             'created': int(time.time())}
            # 简单防泄漏：只保留最近 200 个任务
            if len(ARK_JOBS) > 200:
                for k in sorted(ARK_JOBS, key=lambda k: ARK_JOBS[k]['created'])[:len(ARK_JOBS) - 200]:
                    ARK_JOBS.pop(k, None)
        threading.Thread(target=self._ark_run_job, args=(vid, gen_body), daemon=True).start()
        self._send(200, {'id': vid, 'model': model, 'status': 'running',
                         'created_at': int(time.time())})

    def _ark_run_job(self, vid, gen_body):
        job = ARK_JOBS[vid]
        try:
            ready = ensure_xdn_ready()
            if not ready.get('ok'):
                raise RuntimeError(ready.get('error') or 'XDN 不可用')
            refs = []
            for b64 in (gen_body.get('ref_images') or []):
                s = str(b64)
                if s.startswith('data:') and ';base64,' in s:
                    s = s.split('base64,', 1)[1]
                rname = 'svc_ref_%s.png' % uuid.uuid4().hex[:8]
                upload_to_xdn(base64.b64decode(s), rname)
                refs.append(rname)

            def _prep(key):
                v = gen_body.get('%s_image' % key)
                if not v:
                    return None
                s = str(v)
                if s.startswith('data:') and ';base64,' in s:
                    s = s.split('base64,', 1)[1]
                rname = 'svc_%s_%s.png' % (key, uuid.uuid4().hex[:8])
                upload_to_xdn(base64.b64decode(s), rname)
                return rname
            if gen_body.get('mode') == 'ref':
                _ppv = gen_body.get('postprocess')
                _ppv = False if _ppv is None else bool(_ppv)   # AI 通道默认干净
                v = generator.gen_video_ref2v(gen_body['prompt'], refs,
                                              duration_s=gen_body.get('duration', 5),
                                              aspect=gen_body.get('aspect', '16:9'),
                                              seed=gen_body.get('seed'),
                                              postprocess=_ppv)
            else:
                v = generator.gen_video(gen_body['prompt'], _prep('first'), _prep('last'),
                                        duration_s=gen_body.get('duration', 5),
                                        aspect=gen_body.get('aspect', '16:9'),
                                        seed=gen_body.get('seed'))
            run_dir = make_run_dir('video')
            local = download_output(v, run_dir, '')
            if not local:
                raise RuntimeError('下载成片失败')
            task_id = os.path.basename(local)
            OUTPUTS[task_id] = local
            add_task('video', gen_body['prompt'], task_id, local, ok=True, tpl='ark-shim',
                     xdn_file=(v.get('filename') or ''))
            job['video_url'] = 'http://127.0.0.1:8090/output/' + urllib.parse.quote(task_id)
            job['status'] = 'succeeded'
            print('[ark] 任务 %s 完成 -> %s' % (vid, task_id), flush=True)
        except Exception as e:
            job['status'] = 'failed'
            job['error'] = {'code': 'InternalServiceError', 'message': str(e)[:300]}
            print('[ark] 任务 %s 失败: %s' % (vid, e), flush=True)

    def _handle_ark_video_poll(self, path):
        vid = urllib.parse.unquote(path.rsplit('/', 1)[-1])
        with ARK_LOCK:
            job = ARK_JOBS.get(vid)
        if job is None:
            self._send(404, {'error': {'code': 'NotFound', 'message': '任务不存在: %s' % vid}})
            return
        resp = {'id': vid, 'status': job['status'], 'created_at': job['created']}
        if job['status'] == 'succeeded':
            resp['content'] = {'video_url': job['video_url']}
        elif job['status'] == 'failed':
            resp['error'] = job['error']
        self._send(200, resp)

    def _handle_video(self, body):
        # body: {prompt, first_image(base64), last_image(base64), duration, aspect,
        #        first_image_name, last_image_name, gender,
        #        [2026-10-04] mode:'ref' + ref_images(base64[])/ref_image_names[]  参考复刻三视图}
        import time as _t
        _t0 = _t.time()
        prompt = body.get('prompt', '')
        if not prompt:
            self._send(400, {'ok': False, 'error': 'prompt required'})
            return
        # [2026-10-04 h3-ref] 参数校验前置到 XDN 检查之前：mode=ref 缺图直接 400，不唤醒显卡
        if body.get('mode') == 'ref' and not (body.get('ref_images') or body.get('ref_image_names')):
            self._send(400, {'ok': False, 'error': 'mode=ref 需要 ref_images(base64[]) 或 ref_image_names[]'})
            return
        ready = ensure_xdn_ready()
        if not ready['ok']:
            self._send(503, {'ok': False, 'error': ready.get('error')})
            return
        global LAST_BOOT
        LAST_BOOT = ready.get('waited', 0)
        import base64
        import uuid

        def _prepare_image(key_prefix):
            """按 first_image/last_image(base64) 或 *_image_name(已生成图) 返回 XDN input 里的文件名；都没有返回 None"""
            img_b64 = body.get(f'{key_prefix}_image')
            img_name = body.get(f'{key_prefix}_image_name')
            if img_b64:
                img_bytes = base64.b64decode(img_b64)
                remote_name = f'svc_{key_prefix}_{uuid.uuid4().hex[:8]}.png'
                upload_to_xdn(img_bytes, remote_name)
                return remote_name
            if img_name:
                # 优先：本地 runs 历史图（从「所有历史记录」面板选）→ 直接上传 XDN
                local_found = None
                for root, _, files in os.walk(config.RUNS_DIR):
                    if img_name in files:
                        local_found = os.path.join(root, img_name)
                        break
                if local_found:
                    with open(local_found, 'rb') as f:
                        upload_to_xdn(f.read(), img_name)
                    return img_name
                # 兼容旧行为：XDN output/Svc 里的已生成图（仅 XDN 后端可达；
                # XDB 后端时 XDN 离线，SSH 必超时——直接报错，不空等 15s）
                if not _backend_is_xdn():
                    self._send(400, {'ok': False, 'error': f'图片 {img_name} 不在本地 runs（当前后端非 XDN，XDN 旧图不可达）'})
                    return None
                import paramiko
                c = paramiko.SSHClient()
                c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                c.connect(config.XDN_HOST, port=config.XDN_PORT, username=config.XDN_USER,
                          password=config.XDN_PASS, timeout=15)
                _, out, err = c.exec_command(
                    f'powershell -NoProfile -Command "Copy-Item {config.XDN_OUTPUT_SVC_DIR}\\{img_name} {config.COMFY_INPUT_DIR}\\{img_name} -Force; Test-Path {config.COMFY_INPUT_DIR}\\{img_name}"',
                    timeout=20)
                ok = 'True' in out.read().decode(errors='replace')
                c.close()
                if not ok:
                    self._send(400, {'ok': False, 'error': f'图片 {img_name} 不在本地 runs 或 XDN output/Svc 中'})
                    return None
                return img_name
            return None

        if body.get('mode') == 'ref':
            # 参考复刻：多图上传 XDN input 后进 AD_MiniMax_Ref2V 的 ref_image_0..8（最多 9 张）
            refs = []
            for item in (body.get('ref_images') or []):
                s = str(item)
                if s.startswith('data:') and 'base64,' in s:
                    s = s.split('base64,', 1)[1]
                if not s:
                    continue
                try:
                    data = base64.b64decode(s)
                except Exception:
                    self._send(400, {'ok': False, 'error': 'ref_images 含非 base64 元素'})
                    return
                rname = f'svc_ref_{uuid.uuid4().hex[:8]}.png'
                upload_to_xdn(data, rname)
                refs.append(rname)
            for nm in (body.get('ref_image_names') or []):
                local_found = None
                for root, _, files in os.walk(config.RUNS_DIR):
                    if nm in files:
                        local_found = os.path.join(root, nm)
                        break
                if not local_found:
                    self._send(400, {'ok': False, 'error': f'历史参考图不存在: {nm}'})
                    return
                with open(local_found, 'rb') as f:
                    upload_to_xdn(f.read(), nm)
                refs.append(nm)
            if not refs:
                self._send(400, {'ok': False, 'error': 'mode=ref 无有效参考图'})
                return
            # postprocess 未显式给（前端 /video 老调用）→ 保持老行为带后处理；
            # /v1/videos 通道会显式传布尔值，AI 默认 False = 干净素材。
            _ppv = body.get('postprocess')
            _ppv = True if _ppv is None else bool(_ppv)
            v = generator.gen_video_ref2v(prompt, refs[:9],
                                          duration_s=body.get('duration', 7),
                                          aspect=body.get('aspect', '9:16'),
                                          seed=body.get('seed'),
                                          postprocess=_ppv)
        else:
            first_name = _prepare_image('first')
            if first_name is None and ('first_image' in body or 'first_image_name' in body):
                return  # 出错已回 400
            last_name = _prepare_image('last')
            if last_name is None and ('last_image' in body or 'last_image_name' in body):
                return
            v = generator.gen_video(prompt, first_name, last_name,
                                    duration_s=body.get('duration', 7),
                                    aspect=body.get('aspect', '9:16'),
                                    seed=body.get('seed'))
        run_dir = make_run_dir('video')
        local = download_output(v, run_dir, '')
        if not local:
            self._send(500, {'ok': False, 'error': '下载视频失败'})
            return
        task_id = os.path.basename(local)
        OUTPUTS[task_id] = local
        add_task('video', prompt, task_id, local, ok=True, tpl=body.get('template', ''),
                 xdn_file=(v.get('filename') or ''))
        # 不立即释放显存：模型留给连续任务复用（auto_free_loop 空闲 60s 统一释放）
        _mi = probe_media(local)
        self._send(200, {'ok': True, 'type': 'video', 'task_id': task_id,
                         'file': local, 'xdn_file': v.get('filename'),
                         'width': _mi.get('width'), 'height': _mi.get('height'),
                         'duration': _mi.get('duration'),
                         'size_label': ('%dx%d' % (_mi['width'], _mi['height'])) if _mi.get('width') else None,
                         'seed': generator.last_seed,
                         't_boot': LAST_BOOT, 't_total': round(_t.time() - _t0, 1)})

    def _handle_list_images(self, body):
        """列出最近生成的图片（供视频首帧/参考图选择）。

        [2026-10-26] 两台机器生成的图都会落到本机 runs/img（8090 下载副本），
        直接列本地就是全量，不必 SSH 去上游 output/Svc 列——上游随时可能离线。
        上游 (ComfyUI 自己的 output/temp) 一律不动，老大要在原生界面里翻看。
        """
        names = []
        img_root = os.path.join(config.RUNS_DIR, 'img')
        if os.path.isdir(img_root):
            files = [f for f in os.listdir(img_root) if f.lower().endswith('.png')]
            files.sort(key=lambda f: os.path.getmtime(os.path.join(img_root, f)), reverse=True)
            names = files[:30]
        self._send(200, {'ok': True, 'images': names})

    def _handle_list_loras(self, body):
        """列出 XDN models/loras 下各子目录的 lora，按文件夹分组（供生图选择）"""
        if xdn_is_offline():
            self._send(200, {'ok': True, 'groups': []})
            return
        if not _backend_is_xdn():
            # [2026-10-26] 双机自适应：XDB 后端时从 object_info（LoraLoaderModelOnly
            # 的 lora_name 枚举，随当前后端拉取并缓存 1h）推导分组，不再 SSH 已离线的 XDN
            oi = template_engine.get_object_info() or {}
            nd = oi.get('LoraLoaderModelOnly') or {}
            combo = None
            for sec in ('required', 'optional'):
                v = (nd.get('input', {}).get(sec) or {}).get('lora_name')
                if isinstance(v, list) and v:
                    # 0.42 的 combo 序列化为 [[选项...], ...]（外层再包一层），解包
                    combo = v[0] if isinstance(v[0], list) else v
                    break
            groups = {}
            for path in (combo or []):
                if '/' not in path and '\\' not in path:
                    continue  # 与 XDN 行为一致：仅列子目录分组
                d, _, fname = path.replace('\\', '/').partition('/')
                if fname:
                    groups.setdefault(d, []).append(fname)
            result = [{'name': d, 'loras': sorted(groups[d])} for d in sorted(groups)]
            self._send(200, {'ok': True, 'groups': result})
            return
        try:
            import paramiko
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            c.connect(config.XDN_HOST, port=config.XDN_PORT, username=config.XDN_USER,
                      password=config.XDN_PASS, timeout=15)
            # 遍历每个子目录：输出 "目录名|文件名"
            cmd = (f'powershell -NoProfile -Command "Get-ChildItem {config.XDN_LORAS_DIR} -Directory '
                   '| ForEach-Object { $d=$_.Name; Get-ChildItem $_.FullName -Filter *.safetensors -ErrorAction SilentlyContinue '
                   '| ForEach-Object { Write-Output ($d + \'|\' + $_.Name) } }"')
            _, out, _ = c.exec_command(cmd, timeout=20)
            lines = [l.strip() for l in out.read().decode(errors='replace').splitlines() if l.strip()]
            c.close()
            groups = {}
            for line in lines:
                if '|' not in line:
                    continue
                d, _, fname = line.partition('|')
                groups.setdefault(d, []).append(fname)
            result = [{'name': d, 'loras': sorted(groups[d])} for d in sorted(groups)]
            self._send(200, {'ok': True, 'groups': result})
        except Exception as e:
            self._send(500, {'ok': False, 'error': f'列出 lora 失败: {e}'})

    def _handle_upload_lora(self, body):
        """把一只 LoRA（base64）写到【当前活跃后端】的 models/loras/<subfolder>/<filename>。
        后端感知：XDN(Windows) 走 XDN_HOST paramiko；XDB(Debian) 走 XDB_HOST paramiko，
        落盘点是 XDB 上的共享 NTFS 挂载 /mnt/xdn-models（XDB 与 XDN 双系统共用，rw）。
        不写死 XDN —— XDN 离线（机器在 Debian）时直连必超时。"""
        subfolder = (body.get('subfolder') or '').strip().replace('\\', '/').replace('..', '')
        filename = (body.get('filename') or '').strip()
        data_b64 = body.get('data') or ''
        if not subfolder or not filename or not data_b64:
            self._send(400, {'ok': False, 'error': '需要 subfolder / filename / data(base64)'})
            return
        try:
            import base64 as _b64
            raw = _b64.b64decode(data_b64)
        except Exception as e:
            self._send(400, {'ok': False, 'error': f'base64 解码失败: {e}'})
            return
        is_xdn = _backend_is_xdn()
        if is_xdn:
            host, port, user, pwd = config.XDN_HOST, config.XDN_PORT, config.XDN_USER, config.XDN_PASS
            base = config.XDN_LORAS_DIR.replace('\\', '/').rstrip('/')
        else:
            host, port, user, pwd = config.XDB_HOST, config.XDB_PORT, config.XDB_USER, config.XDB_PASS
            base = config.XDB_LORAS_DIR.rstrip('/')
        try:
            import paramiko
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            c.connect(host, port=port, username=user, password=pwd, timeout=30,
                      banner_timeout=30, auth_timeout=30)
            sftp = c.open_sftp()
            remote_dir = base + '/' + subfolder
            try:
                sftp.mkdir(remote_dir)
            except IOError:
                pass  # 目录已存在
            remote_path = remote_dir + '/' + filename
            with sftp.file(remote_path, 'wb') as f:
                f.write(raw)
            sftp.close()
            c.close()
            self._send(200, {'ok': True, 'backend': 'XDN' if is_xdn else 'XDB',
                             'remote_path': remote_path, 'bytes': len(raw)})
        except Exception as e:
            self._send(500, {'ok': False, 'error': f'SFTP 上传失败: {e}'})

    def _handle_reverse_prompt(self, body):
        """图片反推提示词：调 litellm codex-model（视觉）按专业人设反推"""
        img_b64 = body.get('image', '')
        if not img_b64:
            self._send(400, {'ok': False, 'error': '需要 image (base64)'})
            return
        result = self._reverse_prompt_core(img_b64)
        if not result.get('ok'):
            self._send(500, {'ok': False, 'error': result.get('error', '反推失败')})
            return
        self._send(200, result)

    def _reverse_prompt_core(self, img_b64):
        """反推核心逻辑（/reverse_prompt 与模板图生图复用）：
        用远程 agnes 视觉模型（OpenAI 兼容 /chat/completions，image_url 多模态）做像素级反推；
        凭据解析：环境变量 AGNES_API_KEY/VISION_API_KEY → ~/.agents-to-feishu/.credentials.yaml(.env) → 默认 api.agnes-ai.cn；
        彻底脱离本机 Ollama（已删除）与本地 vision-qa(:8091)。"""
        import io, base64 as b64mod, os as _os, re as _re
        # 压缩图片：768px + JPEG q90（与 vision-qa general 一致）
        try:
            raw = b64mod.b64decode(img_b64)
            from PIL import Image
            im = Image.open(io.BytesIO(raw)).convert('RGB')
            im.thumbnail((768, 768))
            buf = io.BytesIO()
            im.save(buf, 'JPEG', quality=90)
            small_b64 = b64mod.b64encode(buf.getvalue()).decode()
        except Exception:
            small_b64 = img_b64  # 压缩失败用原图

        def _resolve_agnes():
            """返回 (base_url, api_key, model)；优先级：环境变量 > 凭证文件 > 默认值。"""
            base = _os.environ.get('AGNES_VISION_BASE_URL') or 'https://api.agnes-ai.cn/v1'
            model = _os.environ.get('AGNES_VISION_MODEL') or 'agnes-3.0-flash'
            key = _os.environ.get('AGNES_API_KEY') or _os.environ.get('VISION_API_KEY') or ''
            if not key:
                for _fname in ('.credentials.yaml', '.env'):
                    _p = _os.path.join(_os.path.expanduser('~'), '.agents-to-feishu', _fname)
                    try:
                        if not _os.path.exists(_p):
                            continue
                        _txt = open(_p, 'r', encoding='utf-8').read()
                        for _pat in (r'^\s*(AGNES_API_KEY)\s*[:=]\s*(.+?)\s*$',
                                     r'^\s*(VISION_API_KEY)\s*[:=]\s*(.+?)\s*$'):
                            _m = _re.search(_pat, _txt, _re.M)
                            if _m:
                                key = _m.group(2).strip()
                                break
                    except Exception:
                        continue
                    if key:
                        break
            return base, key, model

        def _call_agnes(timeout=120):
            """调 agnes OpenAI 兼容 /chat/completions（image_url 多模态），成功返回文本，失败抛异常。"""
            base, key, model = _resolve_agnes()
            url = (base.rstrip('/') + '/chat/completions')
            payload = {
                'model': model,
                'temperature': 0.4,
                'messages': [
                    {'role': 'system', 'content': _VISIONQA_SINGLE_PROMPT},
                    {'role': 'user', 'content': [
                        {'type': 'text', 'text': '请根据这张图片做像素级反推，输出可用于再绘制的完整中文提示词。'},
                        {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + small_b64}},
                    ]},
                ],
            }
            import urllib.request as ur
            _headers = {'Content-Type': 'application/json'}
            if key:
                _headers['Authorization'] = 'Bearer ' + key
            req = ur.Request(url, data=json.dumps(payload).encode('utf-8'),
                            headers=_headers, method='POST')
            with ur.urlopen(req, timeout=timeout) as r:
                resp = json.loads(r.read().decode('utf-8'))
            _content = (((resp.get('choices') or [{}])[0].get('message') or {}).get('content') or '')
            if isinstance(_content, list):  # 兼容 content 返回数组的接口
                _content = ''.join(c.get('text', '') if isinstance(c, dict) else str(c) for c in _content)
            return (_content or '').strip()

        text = ''
        last_err = ''
        for attempt in range(2):
            try:
                text = _call_agnes()
            except Exception as e:
                last_err = str(e)
                break
            # 轻量质量校验（vision-qa 规则审查简化版）：核心维度 + 长度 + 无模糊词
            must = ['画面风格', '主体', '背景', '装饰与物件']
            missing = [m for m in must if m not in text]
            vague = [w for w in ('看起来', '似乎', '好像', '大概', '可能') if w in text]
            if len(text) >= 120 and not missing and not vague:
                break
            last_err = f'质量校验未过: 缺{missing} 模糊{vague} len={len(text)}'
        if not text:
            return {'ok': False, 'error': f'反推失败（agnes 视觉不可用）: {last_err}'}
        # 去掉可能的前缀
        for prefix in ('提示词：', '提示词:', 'Prompt：', 'Prompt:'):
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
                break
        return {'ok': True, 'prompt': text}

# ---------- 网页 ----------
_WEBPAGE = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ComfyUI 控制台</title>
<style>
:root{--bg:#0f1117;--card:#181b25;--border:#2a2f3a;--text:#e6e9f0;--dim:#8b93a7;--ok:#22c55e;--bad:#ef4444;--warn:#f59e0b;--accent:#3b82f6}
body.light{--bg:#f4f6fa;--card:#ffffff;--border:#dde3ec;--text:#1f2430;--dim:#5c6470;--accent:#2563eb}
/* [2026-10-26] 横幅迷你资源仪表（复刻 ComfyUI 资源插件样式：色块填充条+标签+数值） */
.gauge{position:relative;display:inline-flex;align-items:center;justify-content:center;min-width:64px;height:22px;border-radius:4px;background:#1c1f26;border:1px solid #262b36;overflow:hidden;font-size:11px;color:#e6e9f0}
.gauge i{position:absolute;left:0;top:0;bottom:0;width:0%;transition:width .5s ease}
.gauge b{position:relative;font-weight:400;margin-right:5px;color:#c7cdd9}
.gauge em{position:relative;font-style:normal;font-weight:600}
body.light .gauge{background:#e8ecf2;border-color:#d5dbe5;color:#1f2430}
body.light .gauge b{color:#3a4150}
body.light textarea,body.light select,body.light input[type=file],body.light input[type=number]{background:#fff;border-color:#cbd5e1;color:#1f2430}
body.light .result{background:#f8fafc;border-color:#e2e8f0}
body.light button.gray{background:#e2e8f0;color:#1f2430}
body.light .pill.off{background:#fee2e2;color:#b91c1c}
body.light .pill.on{background:#dcfce7;color:#15803d}
/* 顶部固定横幅：背景不透明，按钮与卡片不混叠 */
.appbar{position:fixed;top:0;left:0;right:0;z-index:60;background:var(--bg);border-bottom:1px solid var(--border);box-shadow:0 2px 12px rgba(0,0,0,.35);padding:8px 16px;display:flex;flex-direction:column;gap:6px}
.appbar-row{display:flex;justify-content:space-between;align-items:center;gap:8px}
.appbar button{background:var(--card);border:1px solid var(--border);color:var(--text);border-radius:8px;padding:6px 12px;font-size:12px;cursor:pointer;white-space:nowrap}
.appbar button:hover{border-color:var(--accent)}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:"Segoe UI",system-ui,sans-serif;padding:20px}
h1{font-size:20px;margin-bottom:4px}
.sub{color:var(--dim);font-size:13px;margin-bottom:20px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;margin-bottom:20px}
.card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px}
.card h2{font-size:14px;color:var(--dim);margin-bottom:12px;font-weight:600}
.row{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #22262f;font-size:13px}
.row:last-child{border-bottom:none}
.row .k{color:var(--dim)}
.row .v{font-weight:500;text-align:right;word-break:break-all}
.pill{display:inline-block;padding:2px 10px;border-radius:20px;font-size:12px;font-weight:600}
.pill.on{background:#132a1d;color:var(--ok)}
.pill.off{background:#2a1518;color:var(--bad)}
.mini-btn{background:none;border:1px solid var(--border);color:var(--dim);border-radius:4px;padding:2px 8px;font-size:11px;cursor:pointer;margin-left:6px}
.mini-btn:hover{color:var(--accent);border-color:var(--accent)}
.mini-btn.on{color:var(--ok);border-color:var(--ok)}
.mini-btn.off{color:var(--bad);border-color:var(--bad)}
.btns{display:flex;gap:8px;margin-top:12px}
button{background:var(--accent);color:#fff;border:none;border-radius:6px;padding:8px 14px;font-size:13px;cursor:pointer}
button:hover{opacity:.85}
button:disabled{opacity:.4;cursor:not-allowed}
button.danger{background:#7f1d1d}
button.gray{background:#3a4150}
textarea{width:100%;background:#0f1117;border:1px solid var(--border);border-radius:6px;color:var(--text);padding:10px;font-size:13px;font-family:inherit;resize:vertical;min-height:70px}
input[type=file],select,input[type=number]{background:#0f1117;border:1px solid var(--border);border-radius:6px;color:var(--text);padding:7px;font-size:13px}
.form-row{display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap}
label{font-size:12px;color:var(--dim)}
.result{margin-top:12px;padding:12px;border-radius:8px;background:#0f1117;border:1px solid var(--border);display:none}
.result.show{display:block}
.result img{max-width:100%;border-radius:6px}
.result video{max-width:100%;border-radius:6px;background:#000}
.result .meta{font-size:12px;color:var(--dim);margin-bottom:8px}
.spin{display:inline-block;width:14px;height:14px;border:2px solid var(--accent);border-top-color:transparent;border-radius:50%;animation:sp 1s linear infinite;vertical-align:middle;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
.err{color:var(--bad);font-size:13px;margin-top:8px}
.genBtn{padding:10px 20px;font-size:14px}
#comfyDetail{font-size:12px;color:var(--dim);margin-top:8px}
.hint{font-size:12px;color:var(--dim);margin-top:6px}
.task-item{display:flex;gap:10px;align-items:center;background:#0f1117;border:1px solid var(--border);border-radius:8px;padding:8px 10px}
body.light .task-item{background:#f8fafc}
.task-thumb{width:52px;height:52px;border-radius:5px;object-fit:cover;background:#000;flex-shrink:0;cursor:pointer}
.task-info{flex:1;min-width:0}
.task-prompt{font-size:12px;color:var(--text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.task-meta{font-size:11px;color:var(--dim);margin-top:2px}
.task-del{background:none;border:1px solid var(--border);color:var(--dim);border-radius:5px;padding:3px 8px;font-size:11px;cursor:pointer;flex-shrink:0}
.task-del:hover{color:var(--bad);border-color:var(--bad)}
</style>
</head>
<body>
<!-- 横幅下任务进度条（有任务显示，真实进度 value/max） -->
<div id="topProgress" style="display:none;position:fixed;top:96px;left:0;right:0;z-index:59;background:var(--bg);border-bottom:1px solid var(--border);padding:6px 16px;font-size:12px;color:var(--text)">
  <span id="topProgressTxt">⏳ 处理中...</span>
  <div style="height:5px;background:#2a2f3a;border-radius:3px;margin-top:5px;overflow:hidden">
    <div id="topProgressBar" style="height:100%;width:0%;background:linear-gradient(90deg,var(--accent),#8b5cf6);transition:width .3s"></div>
  </div>
</div>
<!-- 顶部固定横幅：标题+状态 / 操作+资源 -->
<div class="appbar">
  <div class="appbar-row">
    <div style="display:flex;align-items:center;gap:8px">
      <a href="__COMFY_URL__/" target="_blank" style="text-decoration:none;color:var(--text)"><h1 style="font-size:18px;margin:0">🖥️ ComfyUI 控制台 ↗</h1></a>
      <span id="sshPillH" class="pill off" style="font-size:10px;padding:1px 8px">SSH…</span>
      <span id="comfyPillH" class="pill off" style="font-size:10px;padding:1px 8px">ComfyUI…</span>
    </div>
    <div style="display:flex;gap:6px;align-items:center">
      <button id="interruptBtn" class="gray" style="font-size:11px;padding:4px 10px">⏸ 中断任务</button>
      <button id="restartComfyBtn" class="gray" style="font-size:11px;padding:4px 10px">🔄 重启 ComfyUI</button>
      <button id="freeMem" class="gray" style="font-size:11px;padding:4px 10px">🧹 清空显存</button>
    </div>
  </div>
  <div class="appbar-row" style="justify-content:space-between">
    <span id="resInline" style="display:inline-flex;gap:6px;align-items:center">
      <span class="gauge" id="gCpu"><i style="background:#5c636e"></i><b>CPU</b><em>-</em></span>
      <span class="gauge" id="gMem"><i style="background:#2f9e44"></i><b>内存</b><em>-</em></span>
      <span class="gauge" id="gGpu"><i style="background:#1971c2"></i><b>GPU</b><em>-</em></span>
      <span class="gauge" id="gVram"><i style="background:#1971c2"></i><b>显存</b><em>-</em></span>
      <span class="gauge" id="gTemp"><i style="background:#2f9e44"></i><b>温度</b><em>-</em></span>
    </span>
    <div style="display:flex;gap:8px;align-items:center">
      <button id="taskHistBtn">📋 任务 <span id="taskHistCount">0</span></button>
      <button id="histImgBtn" title="本地所有历史图片：选择插入/删除">🖼️ 历史记录</button>
      <button id="clipBtn" title="Ctrl+V 粘贴图片到剪贴板暂存">📋 剪贴板</button>
      <button id="themeBtn">🌙 暗色</button>
    </div>
  </div>
</div>
<div style="height:96px"></div><!-- 横幅占位，防正文被遮挡 -->

<!-- 剪贴板暂存面板（Ctrl+V 图片，常驻 toggle） -->
<div id="clipPanel" style="display:none;position:fixed;top:48px;right:14px;width:320px;max-width:calc(100vw - 28px);max-height:70vh;overflow-y:auto;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px;z-index:100;box-shadow:0 8px 30px rgba(0,0,0,.5)">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
    <b>📋 剪贴板 <span style="font-size:11px;color:var(--dim)">（Ctrl+V 粘贴）</span></b>
    <button id="clipClose" class="task-del">✕</button>
  </div>
  <div id="clipList" style="display:flex;flex-direction:column;gap:6px"></div>
</div>

<!-- 所有历史记录面板（本地图片：选择插入/删除） -->
<div id="histImgPanel" style="display:none;position:fixed;top:48px;right:14px;width:420px;max-width:calc(100vw - 28px);max-height:70vh;overflow-y:auto;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px;z-index:100;box-shadow:0 8px 30px rgba(0,0,0,.5)">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
    <b>🖼️ 历史记录</b>
    <button id="histImgClose" class="task-del">✕</button>
  </div>
  <div style="color:var(--dim);font-size:11px;margin-bottom:8px">本地全部图片 · 点缩略图放大 · 选位置插入 · 🗑 删除</div>
  <div id="histImgList" style="display:flex;flex-direction:column;gap:8px"></div>
</div>

<!-- 任务历史悬浮面板（右上角） -->
<div id="taskHistPanel" style="display:none;position:fixed;top:48px;right:14px;width:360px;max-width:calc(100vw - 28px);max-height:70vh;overflow-y:auto;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px;z-index:100;box-shadow:0 8px 30px rgba(0,0,0,.5)">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
    <b>📋 任务 <span style="font-size:11px;color:var(--dim)">（保留 15 条）</span></b>
    <button id="taskHistClose" class="task-del">✕</button>
  </div>
  <div id="taskCurrent" style="display:none;background:#132a1d;border:1px solid var(--ok);border-radius:8px;padding:8px 10px;margin-bottom:10px;font-size:12px">
    <div id="taskCurrentTxt">⏳ 生成中...</div>
    <div style="height:4px;background:#2a2f3a;border-radius:2px;margin-top:6px;overflow:hidden">
      <div id="taskCurrentBar" style="height:100%;width:0%;background:var(--ok);transition:width .5s"></div>
    </div>
  </div>
  <div id="taskList" style="display:flex;flex-direction:column;gap:8px">
    <div style="color:var(--dim);font-size:13px;padding:10px 0">暂无任务</div>
  </div>
</div>

<div class="grid">
  <div class="card">
    <h2>⚡ 智能插座</h2>
    <div class="row"><span class="k">插座状态</span><span class="v"><span id="mijiaPlugPill" class="pill off">未知</span><button id="mijiaPlugToggle" class="mini-btn" style="display:none">开</button></span></div>
    <div class="row"><span class="k">插座功率</span><span class="v" id="mijiaPowerW">-</span></div>
    <div class="row"><span class="k">今日用电</span><span class="v" id="mijiaToday">-</span></div>
    <div class="row"><span class="k">昨日用电</span><span class="v" id="mijiaYesterday">-</span></div>
    <div class="row"><span class="k">本月用电</span><span class="v" id="mijiaMonth">-</span></div>
  </div>

  <div class="card">
    <h2>🖥️ 硬件配置 <span style="font-size:12px;color:var(--dim)">· 主机名：<span id="hostTxt2" style="color:var(--text)">-</span></span></h2>
    <div class="row"><span class="k">开机卡状态</span><span class="v"><span id="mijiaPowerPill" class="pill off">未知</span><button id="mijiaPowerToggle" class="mini-btn" style="display:none">开机</button></span></div>
    <div class="row"><span class="k">CPU</span><span class="v" id="cpuTxt">-</span></div>
    <div class="row"><span class="k">内存</span><span class="v" id="memTxt">-</span></div>
    <div class="row"><span class="k">系统</span><span class="v" id="osTxt">-</span></div>
    <div class="row"><span class="k">GPU 型号</span><span class="v" id="gpuTxt2">-</span></div>
  </div>
</div>

<div class="grid">
  <div class="card">
    <h2 style="display:flex;justify-content:space-between;align-items:center">🎨 生图
      <span style="display:flex;gap:6px">
        <button id="genImg" class="genBtn" style="font-size:12px;padding:4px 10px">🖼️ 生成图片</button>
        <button id="imgHistToggle" class="gray" style="font-size:12px;padding:4px 10px">📝 提示词历史 <span id="imgHistCount">0</span></button>
        <button id="imgHistClear" class="task-del" style="display:none" title="清空全部">🗑 清空</button>
      </span>
    </h2>
    <div class="form-row" style="align-items:center">
      <label style="margin:0">工作流</label>
      <select id="tplSelect" style="flex:1;min-width:150px"><option value="Krea2 Turbo-文生图.json" selected>🖼️ Krea2 Turbo-文生图</option></select>
      <span id="imgFitRow" style="display:none;font-size:12px;color:var(--dim);white-space:nowrap">📐 尺寸自动匹配原图 · 选图后自动反推提示词</span>
    </div>
    <div class="form-row" id="imgOptRow" style="align-items:center">
      <label style="margin:0">尺寸</label>
      <select id="imgRatio">
        <option value="1024,1536">竖版 1024×1536</option>
        <option value="1536,1024">横版 1536×1024</option>
        <option value="1024,1024">方形 1024×1024</option>
      </select>
      <label style="margin:0">LoRA</label>
      <span id="imgLoraInfo" style="font-size:13px;color:var(--dim)">（模板内置，加载中...）</span>
    </div>
    <div id="tplImgRow" style="display:none">
      <label>参考图（图生图/反推）</label>
      <input type="file" id="tplImg" accept="image/*" style="display:none">
      <button id="tplImgPick" class="gray">📁 选参考图</button><br>
      <span id="tplImgPrevWrap" style="position:relative;display:none;width:fit-content;margin-top:6px">
        <img id="tplImgPrev" style="max-width:90px;max-height:90px;border-radius:4px;border:1px solid var(--border);cursor:zoom-in" onclick="openImgModal(this.src)" title="点击放大">
        <button id="tplImgClear" title="移除参考图" style="display:none;position:absolute;top:-7px;right:-7px;width:18px;height:18px;line-height:14px;padding:0;border-radius:50%;background:#e0524a;color:#fff;border:none;cursor:pointer;font-size:13px">×</button>
      </span>
    </div>
    <textarea id="imgPrompt" placeholder="输入提示词，如：一个女孩在樱花树下微笑"></textarea>
    <div style="display:flex;align-items:center;gap:6px;margin-top:6px">
      <button id="imgPromptZoom" class="gray" style="display:none;font-size:12px;padding:3px 8px">🔍 放大查看提示词</button>
    </div>
    <div id="imgHistList" style="display:none;margin:8px 0"></div>
    <div class="hint">生成约 20-30 秒</div>
    <div class="result" id="imgResult">
      <div class="meta" id="imgMeta"></div>
      <div id="imgPlaceholder" style="display:none;color:var(--dim);font-size:13px;padding:20px 0;text-align:center">⏳ 生成中...</div>
      <a id="imgLink" href="#" target="_blank" style="display:none"><img id="imgOut" alt="生成结果" style="cursor:zoom-in;max-width:100%;border-radius:6px"></a>
      <div style="display:none" id="imgUrlRow"><a id="imgUrl" href="#" target="_blank" style="color:var(--accent);font-size:12px">🔗 打开原图 ↗</a></div>
      <div class="err" id="imgErr"></div>
    </div>
  </div>

  <!-- 图片/视频放大 Modal（视频点击弹窗播放，交互与图片一致）-->
  <div id="imgModal" style="display:none;position:fixed;inset:0;background:rgba(6,8,12,.94);z-index:999;cursor:zoom-out;text-align:center;overflow:hidden">
    <img id="imgModalImg" style="display:block;max-width:92%;max-height:82%;margin:4vh auto 0;border-radius:8px;transform-origin:center center;will-change:transform;cursor:grab;user-select:none;-webkit-user-drag:none">
    <video id="imgModalVid" controls style="max-width:92%;max-height:82%;margin:4vh auto 0;border-radius:8px;background:#000"></video>
    <audio id="imgModalAud" controls style="display:none;max-width:80%;width:80%;margin:30vh auto 0"></audio>
    <div style="margin-top:10px">
      <a id="imgModalLink" href="#" target="_blank" style="color:var(--accent)">🔗 在新窗口打开原图 ↗</a>
      <span id="imgModalIdx" style="color:var(--dim);font-size:12px;margin-left:12px"></span>
    </div>
    <!-- [2026-10-26] 图片缩放工具条：滚轮缩放 / 拖动平移 / 双击复位，与 /preview 预览页同一套手感 -->
    <div id="imgModalZoomBar" style="position:fixed;left:50%;bottom:16px;transform:translateX(-50%);display:none;gap:8px;align-items:center;background:rgba(20,22,28,.94);border:1px solid rgba(255,255,255,.12);border-radius:10px;padding:8px 12px;z-index:1001;color:#cfd5e2;font-size:13px;white-space:nowrap">
      <button id="imgZoomOut" style="background:rgba(255,255,255,.14);color:#fff;border:none;border-radius:8px;padding:5px 12px;font-size:15px;cursor:pointer">−</button>
      <span id="imgZoomPct" style="min-width:54px;text-align:center;color:#fff;font-variant-numeric:tabular-nums">100%</span>
      <button id="imgZoomIn" style="background:rgba(255,255,255,.14);color:#fff;border:none;border-radius:8px;padding:5px 12px;font-size:15px;cursor:pointer">+</button>
      <button id="imgZoomFit" style="background:rgba(255,255,255,.14);color:#fff;border:none;border-radius:8px;padding:5px 10px;font-size:13px;cursor:pointer" title="恢复适应窗口">适应</button>
      <button id="imgZoomReal" style="background:rgba(255,255,255,.14);color:#fff;border:none;border-radius:8px;padding:5px 10px;font-size:13px;cursor:pointer" title="按原始像素显示">1:1</button>
      <span style="opacity:.6;font-size:12px">滚轮缩放 · 拖动平移 · 双击复位</span>
    </div>
    <button id="imgModalClose" style="position:fixed;top:16px;right:18px;width:40px;height:40px;border:none;border-radius:50%;background:rgba(255,255,255,.16);color:#fff;font-size:22px;line-height:1;cursor:pointer;z-index:1002" title="关闭（Esc）">×</button>
    <button id="imgModalPrev" style="position:fixed;left:16px;top:50%;transform:translateY(-50%);background:rgba(255,255,255,.12);border:none;color:#fff;font-size:28px;padding:10px 16px;border-radius:8px;cursor:pointer;z-index:1000">‹</button>
    <button id="imgModalNext" style="position:fixed;right:16px;top:50%;transform:translateY(-50%);background:rgba(255,255,255,.12);border:none;color:#fff;font-size:28px;padding:10px 16px;border-radius:8px;cursor:pointer;z-index:1000">›</button>
  </div>

  <!-- [2026-08-20] 提示词放大查看弹窗（展示板文字看全用） -->
  <div id="promptModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:999;align-items:center;justify-content:center" onclick="if(event.target===this)this.style.display='none'">
    <div style="background:var(--bg2);border:1px solid var(--border);border-radius:8px;max-width:720px;width:92%;max-height:82vh;display:flex;flex-direction:column;padding:14px;box-sizing:border-box">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
        <b>📋 反推提示词</b>
        <span style="display:flex;gap:6px">
          <button id="promptModalCopy" class="gray" style="font-size:12px;padding:3px 10px">✂️ 一键复制</button>
          <button id="promptModalEdit" class="gray" style="font-size:12px;padding:3px 10px">✏️ 编辑</button>
          <button class="task-del" onclick="$('promptModal').style.display='none'">✕ 关闭</button>
        </span>
      </div>
      <textarea id="promptModalText" readonly style="flex:1;min-height:40vh;resize:vertical;background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--text);padding:10px;font-size:13px;font-family:inherit;box-sizing:border-box"></textarea>
    </div>
  </div>

  <div class="card">
    <h2 style="display:flex;justify-content:space-between;align-items:center">🎬 生视频
      <span style="display:flex;gap:6px">
        <button id="genVid" class="genBtn" style="font-size:12px;padding:4px 10px">🎬 生成视频</button>
        <button id="vidHistToggle" class="gray" style="font-size:12px;padding:4px 10px">📝 提示词历史 <span id="vidHistCount">0</span></button>
        <button id="vidHistClear" class="task-del" style="display:none" title="清空全部">🗑 清空</button>
      </span>
    </h2>
    <div class="form-row" style="align-items:center">
      <label style="margin:0">模式</label>
      <select id="vidMode" style="flex:1;min-width:120px">
        <option value="t2v" selected>🎬 文生视频</option>
        <option value="i2v_first">🎬 首帧文生视频</option>
        <option value="i2v_last">🎬 尾帧文生视频</option>
        <option value="i2v_both">🎬 首尾帧文生视频</option>
      </select>
      <label style="margin:0">时长</label>
      <select id="vidDur">
        <option value="3">3 秒</option>
        <option value="5">5 秒</option>
        <option value="7" selected>7 秒</option>
        <option value="10">10 秒</option>
        <option value="15">15 秒</option>
        <option value="20">20 秒</option>
      </select>
      <span id="vidRatioWrap">
        <label style="margin:0">比例</label>
        <select id="vidRatio">
          <option value="1:1 (Square)">1:1 方形</option>
          <option value="9:16 (Portrait Widescreen)">9:16 竖版</option>
          <option value="16:9 (Widescreen)" selected>16:9 横版</option>
          <option value="4:3 (Standard)">4:3</option>
          <option value="3:4 (Portrait Standard)">3:4</option>
          <option value="21:9 (Ultrawide)">21:9 超宽</option>
        </select>
      </span>
    </div>
    <div id="vidFrameRow" class="form-row" style="align-items:center;gap:14px;display:none">
      <div id="vidFirstGroup" style="display:flex;align-items:center;gap:6px">
        <label style="margin:0">首帧图</label>
        <input type="file" id="vidFrame" accept="image/*" style="display:none">
        <button id="vidFramePick" class="gray">📁 选图</button>
        <span id="vidFramePrevWrap" style="position:relative;display:none">
          <img id="vidFramePrev" style="max-width:48px;max-height:48px;border-radius:4px;border:1px solid var(--border);cursor:zoom-in" onclick="openImgModal(this.src)" title="点击放大">
          <button id="vidFrameClear" title="移除首帧" style="display:none;position:absolute;top:-7px;right:-7px;width:18px;height:18px;line-height:14px;padding:0;border-radius:50%;background:#e0524a;color:#fff;border:none;cursor:pointer;font-size:13px">×</button>
        </span>
      </div>
      <div id="vidLastGroup" style="display:flex;align-items:center;gap:6px">
        <label style="margin:0">尾帧图</label>
        <input type="file" id="vidLastFrame" accept="image/*" style="display:none">
        <button id="vidLastFramePick" class="gray">📁 选图</button>
        <span id="vidLastFramePrevWrap" style="position:relative;display:none">
          <img id="vidLastFramePrev" style="max-width:48px;max-height:48px;border-radius:4px;border:1px solid var(--border);cursor:zoom-in" onclick="openImgModal(this.src)" title="点击放大">
          <button id="vidLastFrameClear" title="移除尾帧" style="display:none;position:absolute;top:-7px;right:-7px;width:18px;height:18px;line-height:14px;padding:0;border-radius:50%;background:#e0524a;color:#fff;border:none;cursor:pointer;font-size:13px">×</button>
        </span>
      </div>
    </div>
    <textarea id="vidPrompt" placeholder="视频提示词，如：女孩缓缓转身，樱花飘落，镜头拉近"></textarea>
    <div id="vidHistList" style="display:none;margin:8px 0"></div>
    <div class="hint">H3 生成约 1-3 分钟</div>
    <div class="result" id="vidResult">
      <div class="meta" id="vidMeta"></div>
      <div id="vidPlaceholder" style="display:none;color:var(--dim);font-size:13px;padding:20px 0;text-align:center">⏳ 生成中（约 1-3 分钟，请留意上方队列状态）...</div>
      <video id="vidOut" controls style="display:none;max-width:100%;border-radius:6px;background:#000"></video>
      <div style="display:none" id="vidUrlRow"><a id="vidUrl" href="#" target="_blank" style="color:var(--accent);font-size:12px">🔗 打开视频链接 ↗</a></div>
      <div class="err" id="vidErr"></div>
    </div>
  </div>
</div>

<div class="card">
  <h2 style="display:flex;align-items:center;justify-content:space-between">🔍 图片反推提示词
    <span style="display:flex;gap:6px">
      <button id="revHistToggle" class="gray" style="font-size:12px;padding:4px 10px">📝 提示词历史 <span id="revHistCount">0</span></button>
      <button id="revHistClear" class="task-del" style="display:none" title="清空全部">🗑 清空</button>
      <input type="file" id="revImg" accept="image/*" style="display:none">
      <button id="revPickBtn" class="gray" style="font-size:12px;padding:4px 10px">📁 选图</button>
      <button id="revBtn" class="gray" style="font-size:12px;padding:4px 10px">🔍 反推</button>
      <span id="revTimer" style="font-size:12px;color:var(--dim)"></span>
    </span>
  </h2>
  <span id="revImgPrevWrap" style="position:relative;display:none;width:fit-content;margin-bottom:8px">
    <img id="revImgPrev" style="max-width:120px;max-height:120px;border-radius:6px;border:1px solid var(--border);cursor:zoom-in" onclick="openImgModal(this.src)" title="点击放大">
    <button id="revImgClear" title="移除图片" style="display:none;position:absolute;top:-7px;right:-7px;width:18px;height:18px;line-height:14px;padding:0;border-radius:50%;background:#e0524a;color:#fff;border:none;cursor:pointer;font-size:13px">×</button>
  </span>
  <div style="display:none;margin:0 0 4px;text-align:right" id="revZoomWrap">
    <button id="revZoomBtn" class="gray" style="font-size:12px;padding:3px 10px">🔍 放大查看提示词</button>
  </div>
  <textarea id="revOut" placeholder="反推结果会显示在这里" readonly style="min-height:70px"></textarea>
  <div id="revHistList" style="display:none;margin:8px 0"></div>
  <div class="btns">
    <button id="revFillImg" class="gray" style="display:none">📥 填入生图框</button>
  </div>
  <div class="err" id="revErr"></div>
</div>

<script>
const $=id=>document.getElementById(id);
const API='/';
let recentImg=null;

// 主题切换（白/暗），localStorage 记忆
(function(){
  const saved=localStorage.getItem('comfyui-theme');
  if(saved==='light'){document.body.classList.add('light');$('themeBtn').textContent='☀️ 白色';}
  $('themeBtn').onclick=()=>{
    const light=document.body.classList.toggle('light');
    $('themeBtn').textContent=light?'☀️ 白色':'🌙 暗色';
    localStorage.setItem('comfyui-theme',light?'light':'dark');
  };
})();

async function refreshStatus(){
  // 并行拉取三个接口，各带真超时（AbortController，超时即取消连接，不占连接池）
  const jStatus=await fetchJSON('status',8000);
  const jLive=await fetchJSON('live_stats',5000);  // [2026-10-26] 直通后端毫秒级，内存/显存实时
  const jRes=await fetchJSON('resources',20000);  // resources 走 SSH 采集慢（服务端缓存 20s）；米家兜底路径可能 ~13s
  const jQueue=await fetchJSON('queue',8000);
  try{
    const s=(jStatus&&jStatus.status)||{};
    setPill('comfyPillH',!!s.comfyui,'ComfyUI 运行中','ComfyUI 未运行');
    setPill('sshPillH',s.ssh==='connected','SSH 已连接'+(s.sysname?('·'+s.sysname):''),'SSH 断开');
    if(s.gpu){const p=s.gpu.split(',');$('gpuTxt2').textContent=(p[0]||'').trim();}
    $('cpuTxt').textContent=s.cpu||'-';
    $('memTxt').textContent=s.memory?s.memory+' GB':'-';
    $('osTxt').textContent=s.os||'-';
    $('hostTxt2').textContent=s.hostname||'-';
  }catch(e){}
  // 实时资源（悬浮面板 📊 资源 + 按钮内联数值）
  // [2026-10-26] 内存/显存优先用 live_stats（直通后端 2s 实时，复刻 ComfyUI 资源插件）；
  // CPU%/GPU 温度/利用率走 /resources（SSH 采集，20s 缓存）
  try{
    const r=jRes&&jRes.resources;
    const lv=jLive&&jLive.live;
    const set=(id,v)=>{const el=$(id);if(el)el.textContent=v;};
    set('cpuUseTxtF',r&&r.cpu!=null?r.cpu+'%':'-');
    set('memUseTxtF',lv&&lv.ram_used_pct!=null?lv.ram_used_pct+'%':(r&&r.memory!=null?r.memory+'%':'-'));
    set('gpuTempTxtF',r&&r.gpu_temp!=null?r.gpu_temp+'°C':'-');
    set('gpuUtilTxtF',r&&r.gpu_util!=null?r.gpu_util+'%':'-');
    let memGB='-';
    if(lv&&lv.vram_total!=null&&lv.vram_free!=null){
      memGB=Math.round((lv.vram_total-lv.vram_free)/1073741824)+' / '+Math.round(lv.vram_total/1073741824)+' GB';
    } else if(r&&r.gpu_mem_used!=null&&r.gpu_mem_total!=null){
      memGB=Math.round(r.gpu_mem_used/1024)+' / '+Math.round(r.gpu_mem_total/1024)+' GB';
    }
    set('gpuMemTxtF',memGB);
    // 横幅第二行资源仪表（复刻 ComfyUI 资源插件样式）：色块填充宽度=占比，2s 刷新
    const gs=(id,pct,txt,color)=>{const g=$(id);if(!g)return;const bar=g.querySelector('i');const em=g.querySelector('em');
      if(pct!=null){bar.style.width=Math.max(2,Math.min(100,pct))+'%';}else{bar.style.width='0%';}
      if(txt!=null)em.textContent=txt;
      if(color)bar.style.background=color;};
    gs('gCpu',r&&r.cpu!=null?r.cpu:null,r&&r.cpu!=null?Math.round(r.cpu)+'%':'-');
    const memP=lv&&lv.ram_used_pct!=null?lv.ram_used_pct:(r&&r.memory!=null?r.memory:null);
    gs('gMem',memP,memP!=null?Math.round(memP)+'%':'-');
    gs('gGpu',r&&r.gpu_util!=null?r.gpu_util:null,r&&r.gpu_util!=null?Math.round(r.gpu_util)+'%':'-');
    let vramP=null,vramTxt='-';
    if(lv&&lv.vram_total&&lv.vram_free!=null){
      vramP=lv.vram_used_pct;
      vramTxt=Math.round((lv.vram_total-lv.vram_free)/1073741824)+'/'+Math.round(lv.vram_total/1073741824)+'G';
    } else if(r&&r.gpu_mem_used!=null&&r.gpu_mem_total!=null){
      vramP=r.gpu_mem_used/r.gpu_mem_total*100;
      vramTxt=Math.round(r.gpu_mem_used/1024)+'/'+Math.round(r.gpu_mem_total/1024)+'G';
    }
    gs('gVram',vramP,vramTxt);
    const tP=r&&r.gpu_temp!=null?r.gpu_temp:null;
    const tColor=tP==null?null:(tP>=85?'#e03131':tP>=70?'#f59e0b':'#2f9e44');
    gs('gTemp',tP,tP!=null?Math.round(tP)+'°':'-',tColor);
  }catch(e){}
  // 任务状态（横幅下进度条 + 任务面板当前任务）
  try{
    const q=jQueue&&jQueue.queue;
    if(q){
      const busy=(q.running>0||q.pending>0);
      // 横幅下进度条：真实进度（WS value/max）优先，无则动画
      const tp=$('topProgress');
      const bar=$('topProgressBar');
      if(busy){
        // 紧贴横幅下沿（动态取横幅高度）
        const ab=document.querySelector('.appbar');
        tp.style.top=(ab?ab.offsetHeight:96)+'px';
        tp.style.display='block';
        const rn=q.running||0, pd=q.pending||0;
        // 类型图标 + 工作流名 + 状态
        const icon=_curTask&&_curTask.type==='video'?'🎬':'🖼️';
        const tplName=_curTask?_curTask.tpl:'';
        let txt=icon+(tplName?(' '+tplName):'');
        txt+=rn>0?(' 生成中'):(' 排队中');
        if(pd>0)txt+='（排队 '+pd+'）';
        const realPct=(q&&q.progress&&q.progress.pct)||0;
        if(realPct>0){
          // 真实进度：显示百分比，停动画
          bar.dataset.real='1';
          bar.style.width=realPct+'%';
          txt+=' '+realPct+'%';
        }else{
          bar.dataset.real='0';
        }
        $('topProgressTxt').textContent=txt+(q.prompts&&q.prompts[0]?(' · '+q.prompts[0].slice(0,30)):'');
        if(!bar.dataset.anim){bar.dataset.anim=1;setInterval(()=>{
          if($('topProgress').style.display!=='block')return;
          if(bar.dataset.real==='1')return;  // 真实进度时不动画
          const w=parseFloat(bar.style.width)||0;
          bar.style.width=((w+3)%95)+'%';
        },400);}
      }else{
        tp.style.display='none';
        bar.style.width='0%';
        if(bar)bar.dataset.real='0';
      }
      // 任务面板当前任务（显示类型+工作流+提示词）
      const tc=$('taskCurrent');
      if(busy){
        tc.style.display='block';
        const rn=q.running||0, pd=q.pending||0;
        const icon=_curTask&&_curTask.type==='video'?'🎬':'🖼️';
        const tplName=_curTask?_curTask.tpl:'';
        let t='';
        if(rn>0&&q.prompts&&q.prompts[0])t=icon+(tplName?(' '+tplName):'')+' 生成中: '+q.prompts[0].slice(0,40);
        else if(pd>0)t=icon+(tplName?(' '+tplName):'')+' 排队中 ('+pd+' 个)';
        else t=icon+' 处理中...';
        $('taskCurrentTxt').textContent=t;
        const b2=$('taskCurrentBar');
        const w2=parseFloat(b2.style.width)||0;
        b2.style.width=((w2+5)%98)+'%';
      }else{
        tc.style.display='none';
        $('taskCurrentBar').style.width='0%';
      }
    }
  }catch(e){}
}
// 米家开机卡/插座/用电统计（独立轮询，不阻塞 refreshStatus）
// 时长格式化：分钟 → "X分钟" / "X小时Y分" / "X天Y小时"
function fmtDur(mins){
  if(mins<60)return mins+'分钟';
  const h=Math.floor(mins/60),m=mins%60;
  if(h<24)return m?(h+'小时'+m+'分'):(h+'小时');
  const d=Math.floor(h/24),rh=h%24;
  return rh?(d+'天'+rh+'小时'):(d+'天');
}
async function refreshMijia(){
  try{
    const mj=await fetchJSON('mijia',6000);
    const m=mj&&mj.mijia;
    if(m){
      const on=m.power_on;
      const p=$('mijiaPowerPill');
      const tb=$('mijiaPowerToggle');
      if(on===true){
        p.className='pill on';
        let txt='已开机';
        if(mj&&mj.power_on_since){
          const mins=Math.floor((Date.now()/1000-mj.power_on_since)/60);
          if(mins>=1)txt+=' '+fmtDur(mins);
        }
        p.textContent=txt;
        tb.style.display='inline-block';tb.textContent='关机';tb.className='mini-btn on';
      }
      else if(on===false){p.className='pill off';p.textContent='已关机';tb.style.display='inline-block';tb.textContent='开机';tb.className='mini-btn off';}
      else{p.className='pill off';p.textContent='未知';tb.style.display='none';}
      const po=m.plug_on;
      const pp=$('mijiaPlugPill');
      const pb=$('mijiaPlugToggle');
      if(po===true){pp.className='pill on';pp.textContent='已开';pb.style.display='inline-block';pb.textContent='关';pb.className='mini-btn on';}
      else if(po===false){pp.className='pill off';pp.textContent='已关';pb.style.display='inline-block';pb.textContent='开';pb.className='mini-btn off';}
      else{pp.className='pill off';pp.textContent='未知';pb.style.display='none';}
      $('mijiaPowerW').textContent=m.power_w!=null?m.power_w+' W':'-';
    }
  }catch(e){}
  try{
    const ps=await fetchJSON('power_stats',8000);
    const st=ps&&ps.stats;
    if(st){
      $('mijiaToday').textContent=st.today_kwh!=null?st.today_kwh+' 度':'-';
      $('mijiaYesterday').textContent=st.yesterday_kwh!=null?st.yesterday_kwh+' 度':'-';
      $('mijiaMonth').textContent=st.month_kwh!=null?(st.month_kwh+' 度'+(st.month_start?'（'+st.month_start+'起）':'')):'-';
    }
  }catch(e){}
}
// 开机卡/插座 开关按钮（内联）
async function doMijiaPower(action, target){
  const actionPath=action==='on'?'power_on':'power_off';
  const label=action==='on'?'开机':'关机';
  try{
    const r=await fetch(API+actionPath,{method:'POST'});
    const j=await r.json();
    alert(j.ok?('✅ '+label+'指令已发送'):('❌ '+(j.error||'操作失败')));
  }catch(e){alert('❌ '+e.message);}
  setTimeout(refreshStatus,3000);
}
$('mijiaPowerToggle').onclick=()=>{
  const on=$('mijiaPowerPill').textContent==='已开机';
  doMijiaPower(on?'off':'on','power');
};
$('mijiaPlugToggle').onclick=()=>{
  const on=$('mijiaPlugPill').textContent==='已开';
  doMijiaPower(on?'off':'on','plug');
};
// 中断任务 / 重启 ComfyUI
$('interruptBtn').onclick=async()=>{
  if(!confirm('确定中断当前 ComfyUI 任务？'))return;
  try{
    const j=await postJSON('interrupt',{});
    alert(j.ok?'✅ 已中断':'❌ 失败: '+(j.error||''));
  }catch(e){alert('❌ 失败: '+e.message);}
};
$('restartComfyBtn').onclick=async()=>{
  if(!confirm('确定重启 XDN 的 ComfyUI 服务？（约 60-90 秒恢复）'))return;
  try{
    const j=await postJSON('restart_comfyui',{});
    alert(j.ok?'✅ 已发送重启指令（60-90秒恢复）':'❌ 失败: '+(j.error||''));
  }catch(e){alert('❌ 失败: '+e.message);}
  setTimeout(refreshStatus,5000);
};
function setPill(id,on,onTxt,offTxt){
  const el=$(id);el.className='pill '+(on?'on':'off');el.textContent=on?onTxt:offTxt;
}
// 图片压缩：canvas 缩到 maxSide + JPEG 质量，返回 dataURL（含 base64 部分）
function compressImage(dataUrl,maxSide,quality){
  return new Promise((resolve,reject)=>{
    const img=new Image();
    img.onload=()=>{
      let {width:w,height:h}=img;
      const scale=Math.min(1,maxSide/Math.max(w,h));
      if(scale<1){w=Math.round(w*scale);h=Math.round(h*scale);}
      const cv=document.createElement('canvas');cv.width=w;cv.height=h;
      cv.getContext('2d').drawImage(img,0,0,w,h);
      resolve(cv.toDataURL('image/jpeg',quality).split(',')[1]);
    };
    img.onerror=reject;
    img.src=dataUrl;
  });
}
// fetch + 真超时（AbortController）：超时后真正取消底层连接，避免假超时占住浏览器连接池（6 上限）导致刷新没反应
// [2026-08-20 修复] timeoutMs 未传时兜底 8s：undefined 会让 setTimeout(fn, undefined) 立即 abort，
// 导致请求被自己掐断（AbortError: signal is aborted without reason）——任务按钮点多次不弹的根因之一。
async function fetchJSON(path,timeoutMs){
  const ms=timeoutMs||8000;
  const ctl=new AbortController();
  const timer=setTimeout(()=>ctl.abort(),ms);
  try{
    const r=await fetch(API+path,{cache:'no-store',signal:ctl.signal});
    return await r.json();
  }catch(e){
    return null;
  }finally{
    clearTimeout(timer);
  }
}
// [2026-08-21 根治] 恢复旧版行为：不传 timeoutMs = 永不超时。
// 8-20 为修"任务按钮点多次不弹"加的 `||15000` 兜底，把"漏传超时的长操作"误伤成 15s 必断
// （反推走远程 agnes 视觉要 30-50s，8-20 起 15s 就被前端掐断 → 服务端发结果时连接已断）。
// 长操作必须显式传超时（reverse_prompt=120s、generate=420s/600s）；短操作不传超时也秒回，无副作用。
async function postJSON(path,obj,timeoutMs){
  const ctl=new AbortController();
  const ms=timeoutMs||0;
  const timer=ms?setTimeout(()=>ctl.abort(),ms):null;
  try{
    const r=await fetch(API+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(obj),signal:ctl.signal});
    return await r.json();
  }catch(e){
    throw e;
  }finally{
    if(timer)clearTimeout(timer);
  }
}
function setResult(id,show){$(id).classList.toggle('show',show);}

$('freeMem').onclick=async()=>{
  if(!confirm('确定清空 XDN 显存/内存？'))return;
  try{
    const j=await postJSON('free',{});
    alert(j.ok?'✅ 已清空显存/内存':'❌ 失败: '+(j.error||''));
  }catch(e){alert('❌ 失败: '+e.message);}
  setTimeout(refreshStatus,3000);
};

$('genImg').onclick=async()=>{
  let p=$('imgPrompt').value.trim();  // let：重新反推校验里会更新 p（原 const 赋值抛错导致生图中断）
  const tpl=$('tplSelect').value;
  const tplInfo=tpl? _TPL_LIST.find(x=>x.file===tpl):null;
  const isCaption=tplInfo&&(tplInfo.kind==='caption_img2img'||tplInfo.kind==='img2img');
  // 记录当前任务类型+工作流（进度条显示用）
  _curTask={type:'image',tpl:tplInfo?tplInfo.name:'Z-IMAGE 文生图'};
  if(!p&&!isCaption){alert('请输入提示词');return;}
  if(isCaption&&!_tplImgData&&!_histTplImg){alert('图生图/反推模板请先选择参考图（生图tab「📁 选参考图」/ 历史面板→参考图 / Ctrl+V）');return;}
  // [2026-08-15] 防"旧图提示词"：反推模板 + 提示词是自动填入的 + 当前图与提示词对应图不一致
  // → 强制重新反推当前图（覆盖旧提示词）。否则第二次换图反推没触发/失败时会按第一次的提示词生成。
  if(isCaption&&_autoPrompt&&_tplImgData&&_tplImgData.b64&&_revForImg&&_revForImg!==imgHash(_tplImgData.b64)){
    $('imgMeta').textContent='⏳ 图片已更换，重新反推当前图...';
    try{
      const jr=await postJSON('reverse_prompt',{image:_tplImgData.b64},120000);
      if(jr&&jr.ok&&jr.prompt){
        p=jr.prompt;
        $('imgPrompt').value=jr.prompt;_revForImg=imgHash(_tplImgData.b64);
        $('imgMeta').textContent='✅ 已按当前图重新反推';
      }else{
        $('imgErr').textContent='⚠️ 提示词对应旧图且重新反推失败（'+(jr&&jr.error||'')+'），请重新选图反推';
        $('genImg').disabled=false;$('genImg').innerHTML='🖼️ 生成图片';
        return;
      }
    }catch(e){
      $('imgErr').textContent='⚠️ 重新反推失败: '+e.message;
      $('genImg').disabled=false;$('genImg').innerHTML='🖼️ 生成图片';
      return;
    }
  }
  // [2026-08-20] 反推模板 + 空提示词：先反推并【显示】提示词，再开始生成（先见提示词、后见图）
  if(isCaption&&!p&&_tplImgData&&_tplImgData.b64){
    $('genImg').disabled=true;$('genImg').innerHTML='<span class="spin"></span>反推中...';
    $('imgMeta').textContent='⏳ 反推提示词中...';
    try{
      const jr=await postJSON('reverse_prompt',{image:_tplImgData.b64},120000);
      if(jr&&jr.ok&&jr.prompt){
        p=jr.prompt;
        $('imgPrompt').value=p;_autoPrompt=true;_revForImg=imgHash(_tplImgData.b64);
        $('imgMeta').textContent='✅ 已反推提示词，开始生成...';
      }else{
        $('imgErr').textContent='反推失败: '+((jr&&jr.error)||'返回空提示词');
        $('genImg').disabled=false;$('genImg').innerHTML='🖼️ 生成图片';
        return;
      }
    }catch(e){
      $('imgErr').textContent='反推失败: '+e.message;
      $('genImg').disabled=false;$('genImg').innerHTML='🖼️ 生成图片';
      return;
    }
  }
  const [w,h]=$('imgRatio').value.split(',');
  setResult('imgResult',true);$('imgErr').textContent='';
  $('imgMeta').textContent='⏳ 生成中 0s...';
  $('imgPlaceholder').style.display='block';
  $('imgLink').style.display='none';
  $('imgUrlRow').style.display='none';
  $('genImg').disabled=true;$('genImg').innerHTML='<span class="spin"></span>生成中...';
  const t0=Date.now();
  const tick=setInterval(()=>{$('imgMeta').textContent='⏳ 生成中 '+Math.round((Date.now()-t0)/1000)+'s...';},500);
  try{
    const body={prompt:p,width:+w,height:+h};
    if(tpl)body.template=tpl;
    // LoRA 由模板内置（只读展示），前端不再传 lora/lora_strength——生成始终用模板默认配置
    // 图生图/反推模板：参考图 base64（压缩到 1024px）或历史图 image_name
    // 参考图：生图tab/反推面板/剪贴板/历史统一走 _tplImgData（压缩 b64），历史名兜底
    if(_tplImgData&&_tplImgData.b64){
      body.image=_tplImgData.b64;
    }else if(_histTplImg){
      body.image_name=_histTplImg;
    }
    const j=await postJSON('generate',body,420000);  // [2026-08-15] 300s→420s：开机等待已放宽到 300s，前端留生图余量
    if(j.ok){
      clearInterval(tick);
      const url=API+'output/'+j.task_id;
      $('imgMeta').textContent='✅ 完成（'+Math.round((Date.now()-t0)/1000)+'s）'+(j.t_boot>0?(' ⏱开机'+j.t_boot+'s'):'');
      $('imgPlaceholder').style.display='none';
      $('imgLink').style.display='block';
      $('imgLink').href=url;
      $('imgOut').src=url;
      $('imgUrlRow').style.display='block';
      $('imgUrl').href=url;
      $('imgUrl').textContent='🔗 打开原图: /output/'+j.task_id;
      recentImg={name:j.task_id};
      refreshImgList();
      // 反推模板：服务端反推的提示词回填到生图框（用户可看到/修改）
      if(j.prompt&&!p){
        $('imgPrompt').value=j.prompt;_autoPrompt=true;if(_tplImgData&&_tplImgData.b64)_revForImg=imgHash(_tplImgData.b64);saveHist('img',j.prompt);
      }
    }else{
      clearInterval(tick);
      $('imgPlaceholder').style.display='none';
      $('imgErr').textContent='失败: '+(j.error||'');
    }
  }catch(e){
    clearInterval(tick);$('imgPlaceholder').style.display='none';
    // [2026-08-21] 网络断连 ≠ 任务失败：generate 是长请求，任务一旦提交 XDN 就后台执行到底，
    // 手机锁屏/切后台/关浏览器/网络抖动都会掐断连接但任务照常完成。此处识别网络类错误并引导去历史记录。
    const em=(e&&(e.message||e.name)||'').toLowerCase();
    const net=/load failed|failed to fetch|networkerror|network|abort|broken pipe|reset/i.test(em);
    $('imgErr').textContent=net?'⚠️ 网络中断，但生成任务已在后台继续执行。请刷新页面，在下方「历史记录」中查看结果。':'失败: '+((e&&e.message)||e);
  }
  finally{$('genImg').disabled=false;$('genImg').innerHTML='🖼️ 生成图片';}
};

// 模板库：加载列表 + 切换显示参考图上传 + 选图预览
let _TPL_LIST=[];
async function loadTemplates(){
  const j=await fetchJSON('templates',8000);
  if(!j||!j.templates){ // 首次失败（服务刚醒/XDN未就绪超时）→ 1.5s 后重试，避免只剩 HTML 预置的 1 个默认 option
    setTimeout(loadTemplates,1500);
    return;
  }
  _TPL_LIST=j.templates;
  const sel=$('tplSelect');
  sel.innerHTML='';
  // 生图模板：Krea2 Turbo-文生图 排第一并默认选中（2026-09-18 起为默认工作流，原为 Z-IMAGE文生图），其余按顺序
  const imgs=j.templates.filter(t=>t.kind!=='error'&&t.kind!=='video');
  const sorted=[...imgs].sort((a,b)=>{
    if(a.file==='Krea2 Turbo-文生图.json')return -1;
    if(b.file==='Krea2 Turbo-文生图.json')return 1;
    return 0;
  });
  for(const t of sorted){
    const icon=t.kind==='caption_img2img'?'🔁 ':'🖼️ ';
    const selFlag=(t.file==='Krea2 Turbo-文生图.json')?' selected':'';
    sel.insertAdjacentHTML('beforeend',`<option value="${t.file}"${selFlag}>${icon}${t.name}</option>`);
  }
  applyTplUI();
  // [2026-08-19] 视频改显式 4 模式下拉（vidMode），按模式显隐首/尾帧上传行
  function applyVidMode(){
    const m=$('vidMode').value;
    $('vidFrameRow').style.display=(m==='t2v')?'none':'flex';
    $('vidFirstGroup').style.display=(m==='i2v_first'||m==='i2v_both')?'flex':'none';
    $('vidLastGroup').style.display =(m==='i2v_last' ||m==='i2v_both')?'flex':'none';
    // [2026-08-20] 宽高比仅文生视频有效（分辨率由 ResolutionSelector 控制）；
    // 首帧/尾帧/首尾帧分辨率跟输入图走，比例选择器隐藏
    $('vidRatioWrap').style.display=(m==='t2v')?'inline':'none';
  }
  $('vidMode').onchange=applyVidMode;
  applyVidMode();
  // [2026-08-20] 记住上次选择的工作流/视频模式/时长，刷新不重置默认
  $('tplSelect').addEventListener('change',()=>{try{localStorage.setItem('tplSelect',$('tplSelect').value);}catch(e){}});
  $('vidMode').addEventListener('change',()=>{try{localStorage.setItem('vidMode',$('vidMode').value);}catch(e){}});
  $('vidDur').addEventListener('change',()=>{try{localStorage.setItem('vidDur',$('vidDur').value);}catch(e){}});
  $('vidRatio').addEventListener('change',()=>{try{localStorage.setItem('vidRatio',$('vidRatio').value);}catch(e){}});
  try{
    const st=localStorage.getItem('tplSelect');
    if(st&&_TPL_LIST.find(x=>x.file===st)){$('tplSelect').value=st;applyTplUI();}
  }catch(e){}
  try{
    const sv=localStorage.getItem('vidMode');
    if(sv&&['t2v','i2v_first','i2v_last','i2v_both'].includes(sv)){$('vidMode').value=sv;applyVidMode();}
  }catch(e){}
  try{
    const dv=localStorage.getItem('vidDur');
    if(dv&&[...$('vidDur').options].some(o=>o.value===dv)){$('vidDur').value=dv;}
  }catch(e){}
  try{
    const rv=localStorage.getItem('vidRatio');
    if(rv&&[...$('vidRatio').options].some(o=>o.value===rv)){$('vidRatio').value=rv;}
  }catch(e){}
}
function applyTplUI(){
  const tpl=$('tplSelect').value;
  const t=_TPL_LIST.find(x=>x.file===tpl);
  const fitRow=$('imgFitRow');
  if(t){
    const kinds={text2img:'文生图',img2img:'图生图',caption_img2img:'反推+图生图',video:'视频'};
    $('tplImgRow').style.display=t.need_image?'block':'none';
    if(!t.need_image){
      $('tplImgPrevWrap').style.display='none';$('tplImgClear').style.display='none';
    }else if(_tplImgData&&_tplImgData.dataUrl){
      $('tplImgPrevWrap').style.display='inline-block';$('tplImgClear').style.display='inline-block';
    }
    // 图生图/反推：隐藏尺寸/LoRA（尺寸自动匹配原图，LoRA 模板内置），同一行显示提示
    if(t.kind==='caption_img2img'){
      // [2026-08-20] 反推模板：提示词由图片反推生成 → 展示板样式（无光标竖杠/无 I-beam/无聚焦框/不可缩放）
      $('imgOptRow').style.display='none';
      fitRow.style.display='inline';
      fitRow.textContent='📐 尺寸自动匹配原图 · 提示词由图片反推自动生成';
      $('imgPrompt').readOnly=true;
      $('imgPrompt').style.caretColor='transparent';
      $('imgPrompt').style.cursor='default';
      $('imgPrompt').style.outline='none';
      $('imgPrompt').style.resize='none';
      $('imgPrompt').style.opacity='';
      $('imgPrompt').placeholder='提示词由图片反推自动生成（展示）';
      $('imgPromptZoom').style.display='inline-block';
    }else if(t.kind==='img2img'){
      $('imgOptRow').style.display='none';
      fitRow.style.display='inline';
      fitRow.textContent='📐 尺寸自动匹配原图';
      $('imgPrompt').readOnly=false;
      $('imgPrompt').style.caretColor='';$('imgPrompt').style.cursor='';
      $('imgPrompt').style.outline='';$('imgPrompt').style.resize='';
      $('imgPrompt').style.opacity='';
      $('imgPrompt').placeholder='输入提示词（图生图）';
      $('imgPromptZoom').style.display='none';
    }else{
      $('imgOptRow').style.display='flex';
      fitRow.style.display='none';
      $('imgPrompt').readOnly=false;
      $('imgPrompt').style.caretColor='';$('imgPrompt').style.cursor='';
      $('imgPrompt').style.outline='';$('imgPrompt').style.resize='';
      $('imgPrompt').style.opacity='';
      $('imgPrompt').placeholder='输入提示词，如：一个女孩在樱花树下微笑';
      $('imgPromptZoom').style.display='none';
    }
    // LoRA 只读展示：显示当前模板内置的 lora（名称 + 强度）
    const infoEl=$('imgLoraInfo');
    if(infoEl){
      if(t.lora&&t.lora.length){
        infoEl.innerHTML=t.lora.map(l=>{
          const st=(l.strength!=null)?(' · 强度 '+l.strength):'';
          return '<span style="color:var(--txt)">📦 '+l.name.replace(/\.safetensors$/i,'')+'</span>'+st;
        }).join('　');
      }else{
        infoEl.textContent='（模板未内置 lora）';
      }
    }
  }else{
    $('tplImgRow').style.display='none';
    $('imgOptRow').style.display='flex';
    fitRow.style.display='none';
    $('imgPrompt').placeholder='输入提示词，如：一个女孩在樱花树下微笑';
    const infoEl=$('imgLoraInfo');
    if(infoEl)infoEl.textContent='（模板内置，加载中...）';
  }
}
$('tplSelect').onchange=applyTplUI;
$('tplImgPick').onclick=()=>$('tplImg').click();
$('tplImg').onchange=()=>{
  const f=$('tplImg').files[0];
  if(!f)return;
  const rd=new FileReader();
  rd.onload=e=>{
    const dataUrl=e.target.result;
    $('tplImgPrev').src=dataUrl;
    $('tplImgPrevWrap').style.display='inline-block';$('tplImgClear').style.display='inline-block';
    // 捕获参考图：压缩后存 _tplImgData（input 随即重置，生成/反推都用这份数据）
    compressImage(dataUrl,1024,0.88).then(smallB64=>{
      _tplImgData={b64:smallB64,dataUrl:dataUrl};
      _idb.set('tplImgData', JSON.stringify(_tplImgData)); // 刷新不丢
      // [2026-08-20] 不再"选图即自动反推"（避免随便传图就触发远程 agnes 反推，省调用）：
      // 反推模板：提示词由图片反推决定，换图一律清空旧提示词（避免新图配旧词）；
      // 文生图模板：只清"自动反推填入"的旧词，手动输入保留。
      const t=$('tplSelect').value? _TPL_LIST.find(x=>x.file===$('tplSelect').value):null;
      if(t&&t.need_caption){
        $('imgPrompt').value='';_autoPrompt=false;_revForImg=null;
        $('imgMeta').textContent='参考图已就绪（生成时自动反推提示词）';
      }else{
        if(_autoPrompt){$('imgPrompt').value='';_autoPrompt=false;_revForImg=null;}
        $('imgMeta').textContent='参考图已就绪';
      }
    });
  };
  rd.readAsDataURL(f);
  // ⚠️ 重置 file input：再次选择同一张图也能触发 onchange（数据已存 _tplImgData）
  $('tplImg').value='';
};
setTimeout(loadTemplates,800);
// 手动编辑提示词后标记为"非自动"：自动反推只清空自动填入的旧值，不碰手动输入
$('imgPrompt').addEventListener('input',()=>{_autoPrompt=false;});
// [2026-08-20] 提示词输入持久化（刷新不丢）：生图提示词 + 视频提示词
$('imgPrompt').addEventListener('input',()=>{try{localStorage.setItem('imgPrompt',$('imgPrompt').value);}catch(e){}});
$('vidPrompt').addEventListener('input',()=>{try{localStorage.setItem('vidPrompt',$('vidPrompt').value);}catch(e){}});
try{var _p1=localStorage.getItem('imgPrompt');if(_p1!=null)$('imgPrompt').value=_p1;}catch(e){}
try{var _p2=localStorage.getItem('vidPrompt');if(_p2!=null)$('vidPrompt').value=_p2;}catch(e){}
// [2026-08-20] 放大查看提示词（展示板文字看全用）
$('imgPromptZoom').onclick=()=>{
  _promptModalTarget='img';
  $('promptModalText').value=$('imgPrompt').value;
  $('promptModalText').readOnly=true;$('promptModalText').style.outline='';
  $('promptModalEdit').textContent='✏️ 编辑';
  $('promptModal').style.display='flex';
};
// [2026-08-21] 弹窗保存目标：'img'=写回生图提示词框 / 'rev'=写回反推结果框
let _promptModalTarget='img';
// [2026-08-21] 弹窗：一键复制 + 编辑/保存。复制/保存的都是当前文本框内容（含编辑后的改文本）。
// 复制 fallback：8090 是 http 非安全上下文，navigator.clipboard 在手机浏览器不可用 → execCommand 兜底。
$('promptModalCopy').onclick=async()=>{
  const btn=$('promptModalCopy');
  const txt=$('promptModalText').value;
  try{
    if(navigator.clipboard&&window.isSecureContext){
      await navigator.clipboard.writeText(txt);
    }else{
      const ta=document.createElement('textarea');
      ta.value=txt;ta.style.position='fixed';ta.style.opacity='0';
      document.body.appendChild(ta);ta.focus();ta.select();ta.setSelectionRange(0,txt.length);
      const ok=document.execCommand('copy');document.body.removeChild(ta);
      if(!ok)throw new Error('execCommand copy 失败');
    }
    const t=btn.textContent;btn.textContent='✅ 已复制';setTimeout(()=>btn.textContent=t,1200);
  }catch(e){btn.textContent='❌ 复制失败: '+(e&&e.message||e);}
};
// [2026-08-21] 编辑/保存：保存后【不关闭弹窗】，停留在弹窗可直接一键复制改后的文本。
// 保存写回目标按 _promptModalTarget：生图框(img) 或 反推结果框(rev)。
$('promptModalEdit').onclick=()=>{
  const ta=$('promptModalText'),btn=$('promptModalEdit');
  if(ta.readOnly){
    ta.readOnly=false;ta.focus();ta.style.outline='2px solid var(--accent)';
    btn.textContent='💾 保存';
  }else{
    ta.readOnly=true;ta.style.outline='';
    if(_promptModalTarget==='rev'){
      $('revOut').value=ta.value;   // 写回反推结果框
    }else{
      $('imgPrompt').value=ta.value;   // 写回生图提示词框
      _autoPrompt=false;               // 手动编辑标记：自动反推不再覆盖手动输入
      try{localStorage.setItem('imgPrompt',ta.value);}catch(e){}
    }
    btn.textContent='✅ 已保存';
    setTimeout(()=>{if(btn.textContent==='✅ 已保存')btn.textContent='✏️ 编辑';},1200);  // 反馈后回到"编辑"(已退出编辑态)
    // 不关闭弹窗
  }
};
// [2026-08-21] 反推面板：放大查看提示词（复用 promptModal，保存写回 revOut）
$('revZoomBtn').onclick=()=>{
  const v=$('revOut').value;
  if(!v||v.indexOf('⏳')>=0)return;
  _promptModalTarget='rev';
  $('promptModalText').value=v;
  $('promptModalText').readOnly=true;$('promptModalText').style.outline='';
  $('promptModalEdit').textContent='✏️ 编辑';
  $('promptModal').style.display='flex';
};

// ===== 剪贴板图片暂存（Ctrl+V，持久化到服务器 runs/clip/，刷新/重启不丢；只有删除才消失）=====
let _clipItems=[];  // [{id, url, name, size, ts}]
let _clipSeq=0;
// 全局监听 paste：图片进入剪贴板列表并持久化到服务器
document.addEventListener('paste',e=>{
  const item=[...(e.clipboardData||e.originalEvent.clipboardData).items||[]].find(i=>i.type.startsWith('image/'));
  if(!item)return;
  e.preventDefault();
  const f=item.getAsFile();
  if(!f)return;
  const rd=new FileReader();
  rd.onload=async ev=>{
    const dataUrl=ev.target.result;
    try{
      const j=await postJSON('clip_add',{dataUrl});
      if(j&&j.ok){
        _clipSeq++;
        _clipItems.unshift({id:j.name,url:API+'clip/'+encodeURIComponent(j.name),name:f.name||j.name,size:f.size,ts:''});
        _renderClip();
        $('clipPanel').style.display='block';
      }
    }catch(err){}
  };
  rd.readAsDataURL(f);
});
// 页面加载：从服务器恢复剪贴板
async function loadClip(){
  try{
    const j=await fetchJSON('clip_list',8000);
    if(!j||!j.items)return;
    _clipItems=j.items.map(it=>({id:it.name,url:API+'clip/'+encodeURIComponent(it.name),name:it.name,size:0,ts:it.ts}));
    _renderClip();
  }catch(e){}
}
function _renderClip(){
  const box=$('clipList');
  if(!_clipItems.length){box.innerHTML='<div style="color:var(--dim);font-size:12px;padding:8px 0">暂无粘贴图片，Ctrl+V 粘贴</div>';return;}
  box.innerHTML=_clipItems.map(it=>`
    <div style="display:flex;align-items:center;gap:8px;border:1px solid var(--border);border-radius:6px;padding:6px">
      <img src="${it.url}" style="width:44px;height:44px;object-fit:cover;border-radius:4px;flex-shrink:0;cursor:zoom-in" title="点击放大" onclick="openImgModal(this.src)">
      <div style="flex:1;min-width:0">
        <div style="font-size:11px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${it.name}${it.ts?(' · '+it.ts):(it.size?(' ('+Math.round(it.size/1024)+'KB)'):'')}</div>
        <div style="display:flex;gap:4px;margin-top:4px">
          <button class="gray" style="font-size:11px;padding:2px 6px" onclick="clipFill('${it.id}','tpl')">→参考图</button>
          <button class="gray" style="font-size:11px;padding:2px 6px" onclick="clipFill('${it.id}','rev')">→反推</button>
          <button class="gray" style="font-size:11px;padding:2px 6px" onclick="clipFill('${it.id}','vidFrame')">→首帧</button>
          <button class="gray" style="font-size:11px;padding:2px 6px" onclick="clipFill('${it.id}','vidLast')">→尾帧</button>
          <button class="task-del" style="font-size:11px;padding:2px 6px" onclick="clipDel('${it.id}')">🗑</button>
        </div>
      </div>
    </div>`).join('');
}
// 填入指定位置：tpl=参考图 / vidFrame=视频首帧 / vidLast=视频尾帧
async function clipFill(id,target){
  const it=_clipItems.find(x=>x.id===id);
  if(!it)return;
  const f=await (await fetch(it.url)).blob();
  const file=new File([f],it.name||'clipboard.png',{type:f.type||'image/png'});
  const dt=new DataTransfer();
  dt.items.add(file);
  let inputId,label;
  if(target==='tpl'){inputId='tplImg';label='参考图';}
  else if(target==='rev'){inputId='revImg';label='反推';}
  else if(target==='vidFrame'){inputId='vidFrame';label='视频首帧';}
  else{inputId='vidLastFrame';label='视频尾帧';}
  const input=$(inputId);
  input.files=dt.files;
  input.dispatchEvent(new Event('change'));
  $('clipPanel').style.display='none';
}
// 删除剪贴板图片：服务器真删 + 内存移除（[2026-08-15] 持久化后删除必须同步服务器）
async function clipDel(id){
  const it=_clipItems.find(x=>x.id===id);
  if(!confirm('删除剪贴板图片：'+(it?it.name:id)+'？'))return;
  if(it){
    try{await fetch(API+'clip/'+encodeURIComponent(it.id),{method:'DELETE'});}catch(e){}
  }
  _clipItems=_clipItems.filter(x=>x.id!==id);
  _renderClip();
}

// ===== 所有历史记录面板（本地图片：选择插入 / 删除）=====
async function loadHistImgs(){
  const box=$('histImgList');
  box.innerHTML='<div style="color:var(--dim);font-size:12px;padding:8px 0">加载中...</div>';
  try{
    const j=await fetchJSON('local_images',8000);
    const imgs=(j&&j.images)||[];
    if(!imgs.length){box.innerHTML='<div style="color:var(--dim);font-size:12px;padding:8px 0">暂无本地图片</div>';return;}
    // 弹窗浏览列表 = 历史面板全部图片/视频 URL（支持左右切换）；音频不进弹窗（自带播放器）
    _histImgUrls=imgs.filter(im=>im.kind!=='audio').map(im=>API+'output/'+encodeURIComponent(im.name));
    let _mediaIdx=0;
    // 网格缩略图（本地全部媒体，点击选插入位置）
    box.innerHTML=imgs.map((im)=>{
      const url=API+'output/'+encodeURIComponent(im.name);
      const isVid=im.kind==='video';
      const isAud=im.kind==='audio';
      // [2026-10-26 老大令] 音频卡片照抄任务面板的紧凑样式（task-item + 🎵 图标块 + 30px 迷你播放条），
      // 不再用全宽大白条播放器
      if(isAud){
        // 与任务面板一致：标题=歌词，meta=时间·[模板]·文件名
        const ttl=(im.prompt||'').replace(/</g,'&lt;')||im.name.replace(/</g,'&lt;');
        return `<div class="task-item">
          <div class="task-thumb" style="display:flex;align-items:center;justify-content:center;font-size:26px">🎵</div>
          <div class="task-info">
            <div class="task-prompt">🎵 ${ttl}</div>
            <div class="task-meta">${im.ts}${im.tpl?' · ['+im.tpl.replace(/\.json$/,'')+']':''} · ${im.name.replace(/</g,'&lt;')}</div>
            <audio controls preload="none" src="${url}" style="width:100%;height:30px;margin-top:4px"></audio>
          </div>
          <button class="task-del" onclick="histDelFile('${im.name}')">🗑</button>
        </div>`;
      }
      let thumb,btns;
      {
        if(isVid){
          thumb=`<video src="${url}" muted preload="metadata" style="width:56px;height:56px;object-fit:cover;border-radius:4px;flex-shrink:0;cursor:pointer" title="点击弹窗播放" onclick="openImgModal('${url}', _histImgUrls, ${_mediaIdx})"></video>`;
          btns=`<button class="task-del" style="font-size:11px;padding:2px 6px" onclick="histDelFile('${im.name}')">🗑</button>`;
        }else{
          thumb=`<img src="${url}" style="width:56px;height:56px;object-fit:cover;border-radius:4px;flex-shrink:0;cursor:pointer" title="点击放大" onclick="openImgModal('${url}', _histImgUrls, ${_mediaIdx})">`;
          btns=`<button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${im.name}','tpl')">→参考图</button>
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${im.name}','rev')">→反推</button>
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${im.name}','vidFrame')">→首帧</button>
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${im.name}','vidLast')">→尾帧</button>
            <button class="task-del" style="font-size:11px;padding:2px 6px" onclick="histDelFile('${im.name}')">🗑</button>`;
        }
        _mediaIdx++;
      }
      return `<div style="display:flex;align-items:center;gap:8px;border:1px solid var(--border);border-radius:6px;padding:6px">
        ${thumb}
        <div style="flex:1;min-width:0">
          <div style="font-size:11px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${im.name}</div>
          <div style="font-size:10px;color:var(--dim)">${im.ts}${isVid?' 🎬':(isAud?' 🎵':'')}</div>
          <div style="display:flex;gap:4px;margin-top:4px">${btns}</div>
        </div>
      </div>`;
    }).join('');
  }catch(e){box.innerHTML='<div style="color:var(--bad);font-size:12px">加载失败: '+e.message+'</div>';}
}
// 删除本地图片文件（含任务记录）
async function histDelFile(name){
  if(!confirm('删除图片文件：'+name+'？'))return;
  const enc=encodeURIComponent(name);
  try{
    const r=await fetch(API+'output/'+enc,{method:'DELETE'});
    if(!r.ok)alert('❌ 删除失败');
  }catch(e){alert('❌ '+e.message);}
  loadHistImgs();loadTasks();
}
// 历史图填入位置：直接 POST /video 或 /generate 时用 task_id 引用（后端从 runs 找文件）
async function histFill(taskId,target){
  const map={tpl:['tplImg','参考图'],rev:['revImg','反推'],vidFrame:['vidFrame','视频首帧'],vidLast:['vidLastFrame','视频尾帧']};
  const conf=map[target];
  if(!conf)return;
  const [inputId,label]=conf;
  try{
    const r=await fetch(API+'output/'+encodeURIComponent(taskId));
    const blob=await r.blob();
    const file=new File([blob],taskId,{type:blob.type||'image/png'});
    const dt=new DataTransfer();
    dt.items.add(file);
    const input=$(inputId);
    input.files=dt.files;
    input.dispatchEvent(new Event('change'));
    // 参考图/首帧/尾帧：记录引用（生成时用），反推走 revImg 的 onchange 自动反推
    if(target==='tpl')_histTplImg=taskId;
    else if(target==='vidFrame')_histVidFrame=taskId;
    else if(target==='vidLast')_histVidLast=taskId;
  }catch(e){alert('❌ 填入失败: '+e.message);}
}
async function histDel(id,taskId){
  if(!confirm('删除历史记录（含本地文件）？'))return;
  await postJSON('tasks/delete',{id:id});
  // 删本地文件
  try{
    const r=await fetch(API+'output/'+encodeURIComponent(taskId),{method:'DELETE'});
    console.log('del local:',r.status);
  }catch(e){}
  loadHistImgs();
  loadTasks();
}
// ── [2026-10-26] 图片放大层缩放：滚轮锚点缩放 + 拖动平移 + 双击复位 ──
// 与 /preview 预览页同一套手感；100% = 适应窗口，点「1:1」才按原始像素显示。
let _zS=1, _zTx=0, _zTy=0;   // _zS: 相对"适应窗口"尺寸的倍数；_zTx/_zTy: 屏幕像素平移
function _imgZoomApply(){
  $('imgModalImg').style.transform='translate('+_zTx+'px,'+_zTy+'px) scale('+_zS+')';
  $('imgZoomPct').textContent=Math.round(_zS*100)+'%';
}
function _imgZoomReset(){
  _zS=1; _zTx=0; _zTy=0;
  const img=$('imgModalImg');
  if(img) img.style.transform='';
  const p=$('imgZoomPct');
  if(p) p.textContent='100%';
}
function _imgZoomAt(ns, cx, cy){
  const img=$('imgModalImg');
  if(!img || !img.naturalWidth) return;
  ns=Math.min(10, Math.max(0.1, ns));
  const r=img.getBoundingClientRect();
  if(cx===undefined){ cx=r.left+r.width/2; cy=r.top+r.height/2; }
  const rcx=r.left+r.width/2, rcy=r.top+r.height/2;
  // 逆向还原"未变换的布局中心"：变换后的中心 = 布局中心 + 平移量
  const lcx=rcx-_zTx, lcy=rcy-_zTy;
  const k=ns/_zS;
  // 保持鼠标下的那个像素不动
  _zTx = cx - (cx-rcx)*k - lcx;
  _zTy = cy - (cy-rcy)*k - lcy;
  _zS = ns;
  _imgZoomApply();
}
let _zDrag=false, _zLx=0, _zLy=0;
function _imgZoomBind(){
  const zi=$('imgModalImg');
  zi.addEventListener('wheel', (e)=>{
    if($('imgModal').style.display!=='block') return;
    e.preventDefault(); e.stopPropagation();
    _imgZoomAt(e.deltaY<0 ? _zS*1.18 : _zS/1.18, e.clientX, e.clientY);
  }, {passive:false});
  zi.addEventListener('pointerdown', (e)=>{
    if($('imgModal').style.display!=='block' || e.isPrimary===false) return;
    _zDrag=true; _zLx=e.clientX; _zLy=e.clientY;
    zi.style.cursor='grabbing';
    try{ zi.setPointerCapture(e.pointerId); }catch(_){}
  });
  zi.addEventListener('pointermove', (e)=>{
    if(!_zDrag) return;
    _zTx+=e.clientX-_zLx; _zTy+=e.clientY-_zLy;
    _zLx=e.clientX; _zLy=e.clientY;
    _imgZoomApply();
  });
  const endDrag=()=>{ if(!_zDrag)return; _zDrag=false; zi.style.cursor='grab'; };
  zi.addEventListener('pointerup', endDrag);
  zi.addEventListener('pointercancel', endDrag);
  zi.addEventListener('dblclick', (e)=>{
    e.preventDefault(); e.stopPropagation();
    if(_zS>1.02){ _imgZoomReset(); } else { _imgZoomAt(2.2, e.clientX, e.clientY); }
  });
  $('imgZoomIn').onclick=(e)=>{ e.stopPropagation(); _imgZoomAt(_zS*1.25); };
  $('imgZoomOut').onclick=(e)=>{ e.stopPropagation(); _imgZoomAt(_zS/1.25); };
  $('imgZoomFit').onclick=(e)=>{ e.stopPropagation(); _imgZoomReset(); };
  $('imgZoomReal').onclick=(e)=>{
    e.stopPropagation();
    if(!zi.naturalWidth || !zi.offsetWidth) return;
    _imgZoomAt(zi.naturalWidth/zi.offsetWidth);   // 原始像素 1:1
  };
  $('imgModalClose').onclick=(e)=>{
    e.stopPropagation();
    $('imgModal').style.display='none';
    _imgZoomReset();
  };
}
// 网页内图片放大弹窗（生成结果图 + 任务历史缩略图共用，支持左右切换）
let _modalList=[];  // 当前弹窗图片 URL 列表
let _modalIdx=0;    // 当前索引
let _histImgUrls=[]; // 历史面板全部图片 URL（左右切换用）
let _curTask=null;  // 当前提交任务 {type:'image'|'video', tpl:'工作流名'}
function openImgModal(src,list,idx){
  if(list&&list.length){
    _modalList=list;
    if(idx!=null){_modalIdx=idx;}
    else{
      _modalIdx=list.indexOf(src);
      if(_modalIdx<0){
        // src 可能是绝对 URL，list 是相对路径 → 按文件名匹配
        const fname=src.split('/').pop();
        _modalIdx=list.findIndex(u=>u.split('/').pop()===fname);
        if(_modalIdx<0)_modalIdx=0;
      }
    }
  }
  else{_modalList=[src];_modalIdx=0;}
  _renderModal();
  $('imgModal').style.display='block';
}
function _renderModal(){
  const src=_modalList[_modalIdx]||'';
  const isVid=/\.(mp4|mov|webm)(\?|#|$)/i.test(src);
  const isAud=/\.(mp3|wav|flac|ogg|m4a)(\?|#|$)/i.test(src);
  $('imgModalImg').style.display=(isVid||isAud)?'none':'block';
  // 视频/音频不参与图片缩放；切图时缩放状态归位（否则上一张的倍数会套到下一张）
  $('imgModalZoomBar').style.display=(isVid||isAud)?'none':'flex';
  _imgZoomReset();
  $('imgModalVid').style.display=isVid?'block':'none';
  $('imgModalAud').style.display=isAud?'block':'none';
  if(isVid){
    $('imgModalAud').pause(); $('imgModalAud').removeAttribute('src');
    $('imgModalVid').src=src; $('imgModalVid').play();
    $('imgModalLink').textContent='🔗 在新窗口打开视频 ↗';
  }else if(isAud){
    $('imgModalVid').pause(); $('imgModalVid').removeAttribute('src');
    $('imgModalAud').src=src; $('imgModalAud').play();
    $('imgModalLink').textContent='🔗 在新窗口打开歌曲 ↗';
  }else{
    $('imgModalVid').pause(); $('imgModalVid').removeAttribute('src');
    $('imgModalAud').pause(); $('imgModalAud').removeAttribute('src');
    $('imgModalImg').src=src;
    $('imgModalLink').textContent='🔗 在新窗口打开原图 ↗';
  }
  $('imgModalLink').href=src;
  const showNav=_modalList.length>1;
  $('imgModalPrev').style.display=showNav?'block':'none';
  $('imgModalNext').style.display=showNav?'block':'none';
  $('imgModalIdx').textContent=showNav?((_modalIdx+1)+' / '+_modalList.length):'';
}
function _modalPrev(){if(_modalList.length>1){_modalIdx=(_modalIdx-1+_modalList.length)%_modalList.length;_renderModal();}}
function _modalNext(){if(_modalList.length>1){_modalIdx=(_modalIdx+1)%_modalList.length;_renderModal();}}
$('imgModalPrev').onclick=e=>{e.stopPropagation();_modalPrev();};
$('imgModalNext').onclick=e=>{e.stopPropagation();_modalNext();};
document.addEventListener('keydown',e=>{
  if($('imgModal').style.display!=='block')return;
  if(e.key==='ArrowLeft')_modalPrev();
  else if(e.key==='ArrowRight')_modalNext();
  else if(e.key==='Escape'){$('imgModal').style.display='none';_imgZoomReset();}
});
_imgZoomBind();
// 图片点击放大（阻止冒泡到外层 <a target="_blank">，避免同时打开新窗口）
$('imgOut').onclick=(e)=>{
  e.preventDefault();
  e.stopPropagation();
  openImgModal($('imgOut').src);
};
// [2026-10-26] 只有点黑边空白才关闭；点图片/视频/音频本身不关（否则拖动、双击缩放会误关）
$('imgModal').onclick=(e)=>{
  if(e.target===$('imgModalImg')||e.target===$('imgModalVid')||e.target===$('imgModalAud'))return;
  $('imgModal').style.display='none';
  _imgZoomReset();
};
// [2026-08-21] 新窗口打开：本地参考图是 dataURL，Chrome 在新标签打开 data: URL 会被拦成 about:blank#blocked
// → 转 blob URL 打开；若仍被拦(弹窗拦截)则下载兜底。服务器 URL(/output /clip)走默认 target=_blank 正常。
$('imgModalLink').onclick=(e)=>{
  e.stopPropagation();
  const href=$('imgModalLink').href||'';
  if(!href.startsWith('data:'))return;
  e.preventDefault();
  try{
    const mm=href.match(/^data:([^;,]+)?/);const mime=(mm&&mm[1])||'image/png';
    const bin=atob(href.split(',')[1]);const arr=new Uint8Array(bin.length);
    for(let i=0;i<bin.length;i++)arr[i]=bin.charCodeAt(i);
    const u=URL.createObjectURL(new Blob([arr],{type:mime}));
    const w=window.open(u,'_blank');
    if(!w){const a=document.createElement('a');a.href=u;a.download='image.png';document.body.appendChild(a);a.click();document.body.removeChild(a);}
    setTimeout(()=>URL.revokeObjectURL(u),120000);
  }catch(err){alert('打开失败: '+err.message);}
};

async function refreshImgList(){
  // 已废弃：原「首帧/尾帧用已生成图」下拉改由「🖼️ 所有历史记录」面板承担
  return;
}

// 任务历史：加载渲染 + 删除
let lastTaskSig='';
async function loadTasks(){
  try{
    const j=await fetchJSON('tasks',8000);
    if(!j)return;
    if(!j.ok)return;
    const sig=j.tasks.length+':'+(j.tasks[0]?j.tasks[0].id:'');
    if(sig===lastTaskSig)return; // 无变化不重绘
    lastTaskSig=sig;
    // 弹窗浏览列表：所有成功任务的 URL（图片+视频，视频可弹窗播放），与任务列表索引一一对应
    _modalList=j.tasks.filter(t=>t.ok).map(t=>API+'output/'+encodeURIComponent(t.task_id));
    const list=$('taskList');
    $('taskHistCount').textContent=j.tasks.length;
    if(!j.tasks.length){
      list.innerHTML='<div style="color:var(--dim);font-size:13px;padding:10px 0">暂无任务</div>';
      return;
    }
    list.innerHTML=j.tasks.map((t)=>{
      const url=API+'output/'+encodeURIComponent(t.task_id);
      const icon=t.type==='image'?'🖼️':(t.type==='audio'?'🎵':'🎬');
      const isVid=t.type==='video';
      const isAud=t.type==='audio';
      // 缩略图索引：_modalList 含全部成功任务（含视频），按编码名精确匹配，避免"点谁都打开第1个"
      const mi=_modalList.findIndex(u=>u.split('/').pop()===encodeURIComponent(t.task_id));
      const mIdx=mi>=0?mi:0;
      const thumb=t.ok
        ? (isAud
            ? `<div class="task-thumb" style="display:flex;align-items:center;justify-content:center;font-size:26px;cursor:pointer" title="点击弹窗播放" onclick="openImgModal('${url}', _modalList, ${mIdx})">🎵</div>`
            : (isVid
            ? `<video src="${url}" muted preload="metadata" style="width:56px;height:56px;object-fit:cover;border-radius:4px;flex-shrink:0;cursor:pointer" title="点击弹窗播放" onclick="openImgModal('${url}', _modalList, ${mIdx})"></video>`
            : `<img src="${url}" style="width:56px;height:56px;object-fit:cover;border-radius:4px;flex-shrink:0;cursor:pointer" title="点击放大" onclick="openImgModal('${url}', _modalList, ${mIdx})" onerror="this.style.display='none'">`))
        : '<div class="task-thumb" style="display:flex;align-items:center;justify-content:center;color:var(--bad)">!</div>';
      // 歌曲内嵌迷你播放器（不点弹窗也能直接放）
      const audPlayer=isAud
        ? `<audio controls preload="none" src="${url}" style="width:100%;height:30px;margin-top:4px"></audio>`
        : '';
      // 图片任务：与历史面板一致提供插入按钮（视频/歌曲不可作参考图/帧，不提供）
      const insBtns=(t.ok&&t.type==='image')
        ? `<div style="display:flex;gap:4px;margin-top:4px">
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${t.task_id}','tpl')">→参考图</button>
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${t.task_id}','rev')">→反推</button>
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${t.task_id}','vidFrame')">→首帧</button>
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${t.task_id}','vidLast')">→尾帧</button>
          </div>`
        : '';
      return `<div class="task-item">
        ${thumb}
        <div class="task-info">
          <div class="task-prompt">${icon} ${t.prompt.replace(/</g,'&lt;')}</div>
          <div class="task-meta">${t.ts} · ${t.tpl?'['+t.tpl.replace(/\.json$/,'')+'] ':''}${t.ok?t.task_id:'失败'+(t.error?' '+t.error:'')}</div>
          ${audPlayer}
          ${insBtns}
        </div>
        <button class="task-del" onclick="delTask('${t.id}')">🗑</button>
      </div>`;
    }).join('');
  }catch(e){}
}
async function delTask(id){
  try{
    const j=await postJSON('tasks/delete',{id:id});
    lastTaskSig='';
    loadTasks();
    const btn=event&&event.target; // 简单反馈
  }catch(e){}
}
// 任务完成时刷新历史
function maybeLoadTasks(){loadTasks();}
setInterval(loadTasks,3000);
// 三个悬浮面板互斥开合（任务 / 历史记录 / 剪贴板 / 资源）：开一个自动收其他，面板跟随按钮
function togglePanel(panelId,btnId,onOpen){
  const p=$(panelId);
  const willOpen=p.style.display==='none';
  // 收起所有面板
  ['taskHistPanel','histImgPanel','clipPanel'].forEach(id=>{$(id).style.display='none';});
  if(willOpen){
    // 定位到按钮正下方：top=按钮底部+4px；桌面 right 对齐按钮右边
    const b=$(btnId);
    if(b){
      const r=b.getBoundingClientRect();
      p.style.top=(r.bottom+4)+'px';
      if(window.innerWidth<640){
        // [2026-08-15] 手机：全宽贴边（left 8 / right 8）——按钮在右侧时面板右对齐会把
        // 左侧图片挤出屏幕外（left 为负），只看到尾部按钮
        p.style.left='8px'; p.style.right='8px';
      }else{
        p.style.left=''; p.style.right=(window.innerWidth-r.right)+'px';
      }
    }
    p.style.display='block';
    if(onOpen)onOpen();
  }
}
$('taskHistBtn').onclick=()=>togglePanel('taskHistPanel','taskHistBtn',loadTasks);
$('histImgBtn').onclick=()=>togglePanel('histImgPanel','histImgBtn',loadHistImgs);
$('clipBtn').onclick=()=>togglePanel('clipPanel','clipBtn',loadClip);  // 打开面板时同步服务器剪贴板
$('taskHistClose').onclick=()=>{$('taskHistPanel').style.display='none';};
$('histImgClose').onclick=()=>{$('histImgPanel').style.display='none';};
$('clipClose').onclick=()=>{$('clipPanel').style.display='none';};
// 点击面板外部关闭（排除删除按钮、图片放大弹窗，避免点图时面板先关）
document.addEventListener('click',e=>{
  if(e.target.closest&&e.target.closest('.task-del'))return;
  if(e.target.closest&&e.target.closest('#imgModal'))return;
  const inTask=$('taskHistPanel').contains(e.target)||e.target.id==='taskHistBtn';
  const inHist=$('histImgPanel').contains(e.target)||e.target.id==='histImgBtn';
  const inClip=$('clipPanel').contains(e.target)||e.target.id==='clipBtn';
  if(!inTask&&!inHist&&!inClip){
    ['taskHistPanel','histImgPanel','clipPanel'].forEach(id=>{$(id).style.display='none';});
  }
});

$('genVid').onclick=async()=>{
  const p=$('vidPrompt').value.trim();
  if(!p){alert('请输入视频提示词');return;}
  // [2026-08-19] 显式 4 模式：按 vidMode 路由到对应 H3 工作流，缺失必填帧则拦截
  const VID_TPL={
    t2v:'minimax_h3（文生视频）.json',
    i2v_first:'minimax_h3（首帧文生视频）.json',
    i2v_last:'minimax_h3（尾帧文生视频）.json',
    i2v_both:'minimax_h3（首尾帧文生视频）.json'
  };
  const vmode=$('vidMode').value;
  const vtpl=VID_TPL[vmode];
  const hasFirst=!!($('vidFrame').files[0]||_histVidFrame||_vidFrameB64.v);
  const hasLast =!!($('vidLastFrame').files[0]||_histVidLast||_vidLastB64.v);
  // 必填帧校验：缺帧直接拦截，不发送
  if(vmode==='i2v_first'&&!hasFirst){alert('首帧文生视频需要上传「首帧图」');return;}
  if(vmode==='i2v_last' &&!hasLast ){alert('尾帧文生视频需要上传「尾帧图」');return;}
  if(vmode==='i2v_both' &&(!hasFirst||!hasLast)){alert('首尾帧文生视频需要同时上传「首帧图」和「尾帧图」');return;}
  const vInfo=_TPL_LIST.find(x=>x.file===vtpl);
  _curTask={type:'video',tpl:vInfo?vInfo.name:'H3 文生视频'};
  setResult('vidResult',true);$('vidErr').textContent='';
  $('vidMeta').textContent='⏳ 提交中 0s...';
  $('vidPlaceholder').style.display='block';
  $('vidOut').style.display='none';
  $('vidUrlRow').style.display='none';
  $('genVid').disabled=true;$('genVid').innerHTML='<span class="spin"></span>提交中...';
  const t0=Date.now();
  const elapsed=()=>Math.round((Date.now()-t0)/1000)+'s';
  const tick=setInterval(()=>{$('vidMeta').textContent='⏳ 生成中 '+elapsed()+'...';},500);
  // 排队状态轮询
  const qTimer=setInterval(async()=>{
    try{
      const q=await fetchJSON('queue',8000);
      if(q&&q.ok){
        const qd=q.queue;
        if(qd.running>0||qd.pending>0){
          $('vidMeta').textContent='⏳ 队列: 运行中 '+qd.running+' / 等待 '+qd.pending+' · 已耗时 '+elapsed();
        }
      }
    }catch(e){}
  },5000);
  try{
    const body={prompt:p,duration:+$('vidDur').value};
    // [2026-08-20] 文生视频才发宽高比（ResolutionSelector 控制 0.5K 下的比例）；帧模式分辨率跟图走
    if(vmode==='t2v')body.ratio=$('vidRatio').value;
    body.template=vtpl;  // 按 vidMode 显式路由到对应 H3 工作流
    let f1b64=_vidFrameB64.v, f2b64=_vidLastB64.v;
    const f1=$('vidFrame').files[0], f2=$('vidLastFrame').files[0];
    if(f1) f1b64=await fileToBase64(f1);
    if(f2) f2b64=await fileToBase64(f2);
    // [2026-08-20] 按 vidMode 只发对应帧：尾帧模式绝不带残留首帧（否则后端按[首,尾]注入，
    // 尾帧模板仅1个 LoadImage → 拿到首帧图）。t2v 不发任何帧。
    if(vmode==='i2v_first'||vmode==='i2v_both'){
      if(f1b64) body.first_image=f1b64;
      else if(_histVidFrame) body.first_image_name=_histVidFrame;
    }
    if(vmode==='i2v_last'||vmode==='i2v_both'){
      if(f2b64) body.last_image=f2b64;
      else if(_histVidLast) body.last_image_name=_histVidLast;
    }
    // 视频统一走模板引擎 /generate（模板名已在 body.template 显式指定）
    // [2026-08-28] 600s(10min)→1200s(20min)：MiniMax H3 生视频 5s 视频约 22 分钟，10min 必超时
    const j=await postJSON('generate',body,1200000);
    clearInterval(qTimer);clearInterval(tick);
    if(j.ok){
      const url=API+'output/'+j.task_id;
      $('vidMeta').textContent='✅ 完成（'+elapsed()+'）'+(j.t_boot>0?(' ⏱开机'+j.t_boot+'s'):'');
      $('vidPlaceholder').style.display='none';
      $('vidOut').style.display='block';
      $('vidOut').src=url;
      $('vidUrlRow').style.display='block';
      $('vidUrl').href=url;
      $('vidUrl').textContent='🔗 打开视频链接: /output/'+j.task_id;
    }else{
      $('vidPlaceholder').style.display='none';
      $('vidErr').textContent='失败: '+(j.error||'');
    }
  }catch(e){clearInterval(qTimer);clearInterval(tick);$('vidErr').textContent='失败: '+e.message;}
  finally{$('genVid').disabled=false;$('genVid').innerHTML='🎬 生成视频';}
};
function fileToBase64(f){return new Promise((res,rej)=>{const rd=new FileReader();rd.onload=()=>res(rd.result.split(',')[1]);rd.onerror=rej;rd.readAsDataURL(f);});}

// 首尾帧预览：上传文件即时显示缩略图，并持久化到 IndexedDB（刷新不丢；避开 localStorage 5MB 配额），支持 × 移除
let _vidFrameB64={v:null}, _vidLastB64={v:null};
// IndexedDB 键值小封装（大图 base64 也能存，刷新不丢）
const _idb={
  _db:null,
  open(){if(this._db)return Promise.resolve(this._db);
    return new Promise((res,rej)=>{try{const r=indexedDB.open('comfyui-frames',1);
      r.onupgradeneeded=()=>{try{r.result.createObjectStore('kv');}catch(e){}};
      r.onsuccess=()=>{this._db=r.result;res(r.result);};
      r.onerror=()=>rej(r.error);}catch(e){rej(e);}});},
  set(k,v){return this.open().then(db=>new Promise((res,rej)=>{try{const tx=db.transaction('kv','readwrite');tx.objectStore('kv').put(v,k);tx.oncomplete=res;tx.onerror=()=>rej(tx.error);}catch(e){rej(e);}})).catch(()=>{});},
  get(k){return this.open().then(db=>new Promise((res,rej)=>{try{const tx=db.transaction('kv','readonly');const rq=tx.objectStore('kv').get(k);rq.onsuccess=()=>res(rq.result||null);rq.onerror=()=>rej(rq.error);}catch(e){rej(e);}})).catch(()=>null);},
  del(k){return this.open().then(db=>new Promise((res,rej)=>{try{const tx=db.transaction('kv','readwrite');tx.objectStore('kv').delete(k);tx.oncomplete=res;tx.onerror=()=>rej(tx.error);}catch(e){rej(e);}})).catch(()=>{});}
};
function clearFrame(b64Holder, prevId, clearId, storeKey){
  b64Holder.v=null;
  _idb.del(storeKey);
  $(prevId).style.display='none';
  $(prevId+'Wrap').style.display='none';
  $(clearId).style.display='none';
}
function bindFilePreview(inputId, prevId, pickId, clearId, storeKey, b64Holder){
  if(pickId)$(pickId).onclick=()=>{$(inputId).click();};
  $(inputId).onchange=async()=>{
    const f=$(inputId).files[0];
    const p=$(prevId), c=$(clearId);
    if(f){
      // [2026-08-20] 用完整 data URL（带正确 mime，JPEG/WebP 预览才正常；
      // 之前写死 data:image/png 导致非 PNG 图预览空白只剩 ×）
      const dataUrl=await new Promise((res,rej)=>{const rd=new FileReader();rd.onload=()=>res(rd.result);rd.onerror=rej;rd.readAsDataURL(f);});
      const b64=dataUrl.split(',')[1];
      b64Holder.v=b64;
      _idb.set(storeKey, JSON.stringify({b64:b64, dataUrl:dataUrl}));
      // [2026-08-28 修复] 大 base64 图解码需时间，src 与显示容器同步设置会导致
      // 容器已显示但图未渲染（只见 × 按钮不见预览图）。改为 onload 后再显示容器。
      p.onload=()=>{$(prevId+'Wrap').style.display='inline-block';c.style.display='inline-block';};
      p.src=dataUrl;
    }else{
      clearFrame(b64Holder, prevId, clearId, storeKey);
    }
  };
  $(clearId).onclick=()=>{clearFrame(b64Holder, prevId, clearId, storeKey);$(inputId).value='';};
}
bindFilePreview('vidFrame','vidFramePrev','vidFramePick','vidFrameClear','vidFrameB64',_vidFrameB64);
bindFilePreview('vidLastFrame','vidLastFramePrev','vidLastFramePick','vidLastFrameClear','vidLastFrameB64',_vidLastB64);
// 页面加载时异步还原已选首/尾帧（刷新不丢；兼容旧存的裸 b64）
(async()=>{
  for(const [k,prevId,clearId,holder] of [['vidFrameB64','vidFramePrev','vidFrameClear',_vidFrameB64],['vidLastFrameB64','vidLastFramePrev','vidLastFrameClear',_vidLastB64]]){
    const raw=await _idb.get(k);
    if(!raw)continue;
    let d=null;
    try{d=JSON.parse(raw);}catch(e){}
    if(d&&d.b64&&d.dataUrl){
      holder.v=d.b64;
      $(prevId).src=d.dataUrl;
    }else if(typeof raw==='string'){
      holder.v=raw; // 旧格式：裸 b64（无 mime），按内容头嗅探真实格式再预览
      const head=raw.slice(0,16);
      let mime='data:image/png;base64,';
      if(head.startsWith('/9j'))mime='data:image/jpeg;base64,';
      else if(head.startsWith('UklGR'))mime='data:image/webp;base64,';
      else if(head.startsWith('R0lGOD'))mime='data:image/gif;base64,';
      $(prevId).src=mime+raw;
    }else{
      continue;
    }
    // [2026-08-28 修复] 与 bindFilePreview 一致：onload 后再显示容器，避免大图未解码时只见 × 按钮
    $(prevId).onload=()=>{$(prevId+'Wrap').style.display='inline-block';$(clearId).style.display='inline-block';};
  }
})();
// 已生成图下拉：选择后预览
function bindSelectPreview(selId, prevId, clearId){
  $(selId).onchange=()=>{
    const v=$(selId).value;
    const p=$(prevId);
    if(v){p.src=API+'output/'+v;p.style.display='block';if(clearId)$(clearId).style.display='inline-block';}
    else{p.style.display='none';if(clearId)$(clearId).style.display='none';}
  };
  if(clearId)$(clearId).onclick=()=>{
    $(selId).value='';
    $(prevId).style.display='none';
    $(clearId).style.display='none';
  };
}
// 历史面板选图引用（从「所有历史记录」面板选图，生成时按 task_id 用本地文件）
let _histTplImg=null;   // 参考图（图生图/反推模板）
let _autoPrompt=false;  // imgPrompt 当前值是否由自动反推填入（手动编辑后置 false）
let _tplImgData=null;   // 当前参考图 {b64,dataUrl}：生图tab/剪贴板/历史统一存这里（input 重置不影响）
let _revImgData=null;   // [2026-08-20] 反推面板选图 {b64,dataUrl}：与参考图相互独立，删除/持久化互不影响
let _revForImg=null;    // [2026-08-15] 提示词对应的参考图 hash（生成前检测"图已换但提示词是旧图的"→ 强制重新反推）
// [2026-08-20] 参考图 / 反推图：各自独立的 × 移除 + IndexedDB 持久化（删除互不影响）
function clearTplImg(){
  _tplImgData=null;_histTplImg=null;_revForImg=null;
  _idb.del('tplImgData');
  $('tplImgPrevWrap').style.display='none';$('tplImgClear').style.display='none';
  // 移除参考图：清掉自动反推的提示词；反推模板下无论来源一律清空（提示词本就该跟图走）
  const t=$('tplSelect').value? _TPL_LIST.find(x=>x.file===$('tplSelect').value):null;
  if(_autoPrompt||(t&&t.need_caption)){$('imgPrompt').value='';_autoPrompt=false;}
}
function clearRevImg(){
  _revImgData=null;
  _idb.del('revImgData');
  $('revImgPrevWrap').style.display='none';$('revImgClear').style.display='none';
}
$('tplImgClear').onclick=()=>{clearTplImg();$('tplImg').value='';};
$('revImgClear').onclick=()=>{clearRevImg();$('revImg').value='';};
// 页面加载：分别还原持久化的参考图与反推图
(async()=>{
  try{
    const rt=await _idb.get('tplImgData');
    if(rt){const d=JSON.parse(rt);if(d&&d.b64&&d.dataUrl){_tplImgData=d;$('tplImgPrev').src=d.dataUrl;$('tplImgPrevWrap').style.display='inline-block';$('tplImgClear').style.display='inline-block';}}
  }catch(e){}
  try{
    const rr=await _idb.get('revImgData');
    if(rr){const d=JSON.parse(rr);if(d&&d.b64&&d.dataUrl){_revImgData=d;$('revImgPrev').src=d.dataUrl;$('revImgPrevWrap').style.display='inline-block';$('revImgClear').style.display='inline-block';}}
  }catch(e){}
})();
function imgHash(b64){let h=0;const s=(b64||'').slice(0,4000);for(let i=0;i<s.length;i++){h=(h*31+s.charCodeAt(i))>>>0;}return h;}
let _histVidFrame=null; // 视频首帧
let _histVidLast=null;  // 视频尾帧

refreshStatus();
setInterval(refreshStatus,2000);
refreshMijia();
setInterval(refreshMijia,5000);
refreshImgList();
loadTasks();
loadClip();  // 页面加载恢复剪贴板（服务器 runs/clip/ 持久化）
// LoRA 已改为模板内置只读展示（applyTplUI 显示），不再加载可选择列表

// ===== 提示词历史（服务器端共享，各 10 条；任何电脑打开都看到同一份）[2026-08-15]=====
const _HIST={img:[],vid:[],rev:[]};
function getHist(k){return _HIST[k]||[];}
async function histPost(body){
  try{return await postJSON('prompt_hist',body);}catch(e){return null;}
}
async function loadHistAll(){
  const j=await fetchJSON('prompt_hist',8000);
  if(j&&j.hist){_HIST.img=j.hist.img||[];_HIST.vid=j.hist.vid||[];_HIST.rev=j.hist.rev||[];}
  refreshHist('img');refreshHist('vid');refreshHist('rev');
}
async function saveHist(k,p){
  if(!p||!p.trim())return;
  const j=await histPost({kind:k,prompt:p});
  if(j&&j.hist)_HIST[k]=j.hist;
  refreshHist(k);
}
let _histOpen=null;  // 当前展开的类别 img/vid/rev
function refreshHist(k){
  const h=getHist(k);
  const cnt=$({img:'imgHistCount',vid:'vidHistCount',rev:'revHistCount'}[k]);
  if(cnt)cnt.textContent=h.length;
  // 若该类别列表正展开，刷新内容
  if(_histOpen===k){
    const cont=$({img:'imgHistList',vid:'vidHistList',rev:'revHistList'}[k]);
    if(cont&&cont.style.display==='block')renderHistList(k);
  }
}
function renderHistList(k){
  const h=getHist(k);
  const cont=$({img:'imgHistList',vid:'vidHistList',rev:'revHistList'}[k]);
  if(!cont)return;
  if(!h.length){cont.innerHTML='<div style="color:var(--dim);font-size:12px;padding:6px 0">暂无历史</div>';return;}
  cont.innerHTML=h.map((p,i)=>`<div style="display:flex;align-items:center;gap:6px;padding:5px 6px;border-radius:5px;background:var(--bg);border:1px solid var(--border);margin-bottom:3px">
      <div onclick="fillHist('${k}','${i}')" style="flex:1;font-size:12px;color:var(--text);cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${p.replace(/"/g,'&quot;')}">${p.length>45?p.slice(0,45)+'…':p}</div>
      <button class="task-del" onclick="delHist('${k}','${i}')" title="删除这条">✕</button>
    </div>`).join('');
}
function toggleHist(k){
  const cont=$({img:'imgHistList',vid:'vidHistList',rev:'revHistList'}[k]);
  if(!cont)return;
  const open=cont.style.display==='block';
  // 收起其他类别的展开
  ['imgHistList','vidHistList','revHistList'].forEach(id=>{const el=$(id);if(el)el.style.display='none';});
  _histOpen=open?null:k;
  if(!open){cont.style.display='block';renderHistList(k);}
}

async function clearHist(k){
  const j=await histPost({kind:k,clear:true});
  if(j&&j.hist)_HIST[k]=j.hist;
  refreshHist(k);
}
function fillHist(k,i){
  const h=getHist(k);
  if(k==='rev'){ // 反推历史点击 → 回填反推框 + 亮出"填入生图框"
    $('revOut').value=h[i];
    $('revFillImg').style.display='block';
    $('revZoomWrap').style.display='block';
    return;
  }
  const inp=k==='img'?$('imgPrompt'):$('vidPrompt');
  inp.value=h[i];
}
async function delHist(k,i){
  const j=await histPost({kind:k,index:i});
  if(j&&j.hist)_HIST[k]=j.hist;
  refreshHist(k);
}
$('imgHistToggle').onclick=()=>toggleHist('img');
$('vidHistToggle').onclick=()=>toggleHist('vid');
$('revHistToggle').onclick=()=>toggleHist('rev');
$('imgHistClear').onclick=()=>clearHist('img');
$('vidHistClear').onclick=()=>clearHist('vid');
$('revHistClear').onclick=()=>clearHist('rev');
loadHistAll();
// 生图/生视频成功时记录提示词
const _origImgClick=$('genImg').onclick, _origVidClick=$('genVid').onclick;
$('genImg').onclick=async()=>{saveHist('img',$('imgPrompt').value);await _origImgClick();};
$('genVid').onclick=async()=>{saveHist('vid',$('vidPrompt').value);await _origVidClick();};

// ===== 图片反推提示词 =====
$('revPickBtn').onclick=()=>{$('revImg').click();};
$('revImg').onchange=()=>{
  const f=$('revImg').files[0];
  if(!f)return;
  $('revErr').textContent='';
  const rd=new FileReader();
  rd.onload=e=>{
    const dataUrl=e.target.result;
    compressImage(dataUrl,1024,0.88).then(b64=>{
      _revImgData={b64:b64,dataUrl:dataUrl};
      _idb.set('revImgData', JSON.stringify(_revImgData)); // 刷新不丢（与参考图各自独立）
      $('revImgPrev').src=dataUrl;$('revImgPrevWrap').style.display='inline-block';$('revImgClear').style.display='inline-block';
    });
  };
  rd.readAsDataURL(f);
};
let revT0=null;
$('revBtn').onclick=async()=>{
  const f=$('revImg').files[0];
  let b64;
  if(f)b64=await fileToBase64(f);
  else if(_revImgData&&_revImgData.dataUrl)b64=_revImgData.dataUrl.split(',')[1]; // 刷新后无 file，用反推图持久化数据
  if(!b64){$('revErr').textContent='请先选图';return;}
  $('revErr').textContent='';$('revOut').value='⏳ 反推中...';
  $('revBtn').disabled=true;$('revBtn').innerHTML='<span class="spin"></span>反推中...';
  revT0=Date.now();
  const tick=setInterval(()=>{
    if(revT0)$('revTimer').textContent='⏱ '+(Math.round((Date.now()-revT0)/100)/10)+'s';
  },100);
  try{
    // [2026-08-21 修复] 补超时 120s：反推走远程 agnes 视觉，网络/排队约 30s，
    // 之前不传 timeoutMs 走 postJSON 默认 15s → 手机端必在 15s abort（服务端报 ConnectionAborted）。
    // 与下方参考图生图的反推调用(1637/1658 行 120000)保持一致。
    const j=await postJSON('reverse_prompt',{image:b64},120000);
    if(j.ok){
      $('revOut').value=j.prompt;
      $('revFillImg').style.display='block';
      $('revZoomWrap').style.display='block';
      // 反推结果自动填入生图提示词框（用户预期：反推后提示词直接进框）
      $('imgPrompt').value=j.prompt;
      if(_tplImgData&&_tplImgData.b64)_revForImg=imgHash(_tplImgData.b64);
      saveHist('rev',j.prompt); // 反推结果进历史（去重+上限10条）
    }else{$('revErr').textContent='失败: '+(j.error||'');$('revOut').value='';}
  }catch(e){$('revErr').textContent='失败: '+e.message;}
  finally{
    clearInterval(tick);revT0=null;
    $('revBtn').disabled=false;$('revBtn').innerHTML='🔍 反推';
  }
};
$('revFillImg').onclick=()=>{
  if($('revOut').value&&$('revOut').value.indexOf('⏳')<0){
    $('imgPrompt').value=$('revOut').value;
    saveHist('img',$('revOut').value);
    $('revErr').textContent='✅ 已填入生图框';
    window.scrollTo({top:0,behavior:'smooth'});
  }
};

</script>
</body>
</html>'''

def auto_free_loop():
    """空闲自动清理：队列空且持续 N 秒无任务时，自动 /free 释放显存/内存。
    ⚠️ 60 秒：任务完成后模型留在显存给连续任务复用（避免重复加载卡死），
    空闲 60s 再释放（之前 10 分钟太久、且完成即 free 会导致连续任务重复加载）。
    [2026-09-27] 每段空闲期只释放一次：反复 /free 会触发 XDN e.reset() 每约 90s 刷
    "Using RAM pressure cache."；释放后等下一轮任务结束再释放。"""
    IDLE_SECONDS = 60
    idle_start = None
    already_freed = False
    while True:
        try:
            q = generator.get_queue()
            busy = (q.get('running', 0) or 0) > 0 or (q.get('pending', 0) or 0) > 0
            if busy:
                idle_start = None
                already_freed = False
            else:
                if idle_start is None:
                    idle_start = time.time()
                elif (not already_freed) and time.time() - idle_start > IDLE_SECONDS:
                    print(f'[autofree] 队列空闲 {IDLE_SECONDS} 秒，自动清空显存/内存', flush=True)
                    r = status.free_memory()
                    print(f'[autofree] 结果: {r}', flush=True)
                    already_freed = True
        except Exception as e:
            print(f'[autofree] 错误: {e}', flush=True)
        time.sleep(30)  # 每 30 秒检查一次

# ---------- 单实例锁 ----------
# [2026-08-21] 防重复实例：曾因手动 py 拉起第二个 server.py，其监视循环反复建连
# 顶满 XDN sshd MaxStartups 导致 SSH 全拒。用 Windows 命名互斥体（Global 命名空间，
# 服务 session 0 与手动 py session 1 共享；Local\ 会各自独立导致锁失效）。
# 锁必须放 main() 最开头：只有真正执行 server.py 的 python 进程（venv 的 python.exe
# 实为 py launcher，会 spawn 系统 python 执行本文件）才会走到这里，launcher 不执行
# 本文件代码不会碰锁。
_SINGLETON_MUTEX = None  # 模块级持有句柄，防 GC 释放导致锁失效


def _acquire_singleton_lock():
    """获取单实例锁。返回 True=本实例获得锁/继续运行；False=已有实例，应退出。
    异常时降级为 True（宁可无锁也不让锁 bug 卡死服务，只打日志）。"""
    global _SINGLETON_MUTEX
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        mutex = kernel32.CreateMutexW(None, False, 'Global\\ComfyUISvc_Singleton')
        if not mutex:
            err = ctypes.get_last_error()
            print(f'[singleton] CreateMutex 失败 err={err}，降级为无锁运行', flush=True)
            return True
        # ERROR_ALREADY_EXISTS = 183 → 已有实例持有锁
        already = ctypes.get_last_error() == 183
        if already:
            kernel32.CloseHandle(mutex)
            print('[singleton] 检测到已有 comfyui 实例在运行，本实例退出', flush=True)
            return False
        _SINGLETON_MUTEX = mutex  # 持有句柄直到进程退出（OS 自动释放）
        print('[singleton] 单实例锁已获取', flush=True)
        return True
    except Exception as e:
        print(f'[singleton] 单实例锁异常（降级为无锁）: {e}', flush=True)
        return True


# ---------- 启动 ----------
def main():
    if not _acquire_singleton_lock():
        sys.exit(0)  # 已有实例，正常退出
    # 加载持久化的任务历史（重启不丢失）
    _load_tasks()
    # 加载上游原名映射（历史交付链接靠它才能长期打开）
    _load_xdn_alias()
    # 加载出歌任务台账（重启后旧 prompt_id 仍能查到结果）
    _load_audio_jobs()
    # 加载提示词历史（服务器端共享）
    _load_prompt_hist()
    # 启动监视
    status.start()
    # 启动清理线程
    threading.Thread(target=cleanup_loop, daemon=True).start()
    # 启动空闲自动清显存线程
    threading.Thread(target=auto_free_loop, daemon=True).start()
    # 预热 mijia 缓存（后台查一次米家，避免用户首次刷新等待 2.7s）
    def _prewarm_mijia():
        global _MIJIA_CACHE, _MIJIA_CACHE_TS
        try:
            import power
            import asyncio
            m = asyncio.run(power.xdn_mijia_status())
            _MIJIA_CACHE = m
            _MIJIA_CACHE_TS = time.time()
            print(f'[prewarm] mijia 预热: power_on={m.get("power_on")}', flush=True)
        except Exception as e:
            print(f'[prewarm] mijia 预热失败: {e}', flush=True)
    threading.Thread(target=_prewarm_mijia, daemon=True).start()
    # 启动 HTTP
    server = http.server.ThreadingHTTPServer((config.HTTP_HOST, config.HTTP_PORT), Handler)
    server.daemon_threads = True  # 请求线程不阻止退出；页面 2s 轮询 keep-alive 挂起线程不堆积
    print(f'[comfysvc] 服务启动: http://{config.HTTP_HOST}:{config.HTTP_PORT}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        status.stop()

if __name__ == '__main__':
    main()
