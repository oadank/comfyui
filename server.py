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
from datetime import datetime

import config
import template_engine
from xdn_client import XDNStatus, ComfyUIGenerator

# 全局
status = XDNStatus()
generator = ComfyUIGenerator(status)

# 输出文件映射：任务 id -> 本地文件路径
OUTPUTS = {}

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
def make_run_dir(kind='img'):
    """返回固定输出目录（图片 runs/img、视频 runs/video），不按日期分类"""
    sub = 'img' if kind == 'img' else 'video'
    d = os.path.join(config.RUNS_DIR, sub)
    os.makedirs(d, exist_ok=True)
    return d

def cleanup_runs():
    """清理超过 1 天的输出文件（按文件 mtime），保留目录本身"""
    now = time.time()
    for sub in ('img', 'video'):
        d = os.path.join(config.RUNS_DIR, sub)
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            p = os.path.join(d, name)
            try:
                if os.path.isfile(p) and now - os.path.getmtime(p) > config.RUN_TTL_SECONDS:
                    os.remove(p)
                    print(f'[cleanup] 删除过期文件: {p}', flush=True)
            except Exception:
                pass

def cleanup_loop():
    while True:
        try:
            cleanup_runs()
        except Exception as e:
            print(f'[cleanup] 错误: {e}', flush=True)
        time.sleep(3600)  # 每小时清一次

def add_task(ttype, prompt, task_id, file, ok=True, error=''):
    """记录任务到历史（磁盘持久化 runs/tasks.json，重启不丢失；最多 15 条，新顶旧）"""
    global TASKS
    TASKS.insert(0, {
        'id': f'{int(time.time()*1000)}-{task_id}',
        'type': ttype, 'prompt': prompt[:200], 'task_id': task_id,
        'file': file, 'ts': time.strftime('%H:%M:%S'), 'ok': ok, 'error': error,
    })
    if len(TASKS) > MAX_TASKS:
        TASKS = TASKS[:MAX_TASKS]
    _save_tasks()


def _save_tasks():
    """持久化任务历史到磁盘"""
    try:
        os.makedirs(config.RUNS_DIR, exist_ok=True)
        with open(os.path.join(config.RUNS_DIR, 'tasks.json'), 'w', encoding='utf-8') as f:
            json.dump(TASKS, f, ensure_ascii=False)
    except Exception as e:
        print(f'[tasks] 保存失败: {e}', flush=True)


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

_XDN_OFFLINE = None
_XDN_OFFLINE_TS = 0
_XDN_OFFLINE_LOCK = threading.Lock()

def xdn_is_offline():
    """快速判断 XDN 是否关机（基于 mijia 缓存，10 秒内复用）。
    ⚠️ 加锁：缓存过期瞬间多个请求并发进来会各自调米家（最坏卡 15s+），
    只允许一个线程刷新，其余直接复用旧值/返回 False，杜绝并发积压"""
    global _XDN_OFFLINE, _XDN_OFFLINE_TS
    import time as _t
    now = _t.time()
    if _XDN_OFFLINE is None or now - _XDN_OFFLINE_TS > 10:
        if not _XDN_OFFLINE_LOCK.acquire(timeout=5):
            return _XDN_OFFLINE is True  # 抢不到锁就用旧值，不阻塞
        try:
            if _XDN_OFFLINE is None or now - _XDN_OFFLINE_TS > 10:  # 双重检查
                try:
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
def ensure_xdn_ready(timeout=180):
    """确保 XDN 开机 + ComfyUI 就绪，返回状态。
    判断 XDN 是否关机：优先查米家开机卡 power 状态（SSH 连不上可能是网络问题，不代表关机）"""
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
    """从 XDN ComfyUI output 下载文件到本机运行目录"""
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

# ---------- 上传首帧图到 XDN input ----------
def upload_to_xdn(local_bytes, remote_name):
    """上传首帧/参考图到 XDN ComfyUI input 目录"""
    import paramiko
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(config.XDN_HOST, port=config.XDN_PORT, username=config.XDN_USER, password=config.XDN_PASS, timeout=15)
    sftp = c.open_sftp()
    remote_path = os.path.join(config.COMFY_INPUT_DIR, remote_name).replace('\\', '/')
    with sftp.open(remote_path, 'wb') as f:
        f.write(local_bytes)
    sftp.close(); c.close()

# ---------- HTTP 处理 ----------
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get('Content-Length', 0))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length).decode('utf-8'))

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/' or path == '/index.html':
            self._send_html()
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
            # 无则用当前时间（服务重启后不丢真实时长）
            if m.get('power_on') is True:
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
            # 本地 runs 目录所有图片文件（历史记录面板用）
            imgs = []
            for root, _, files in os.walk(config.RUNS_DIR):
                for fn in files:
                    if fn.lower().endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif')):
                        imgs.append({'name': fn, 'ts': time.strftime('%m-%d %H:%M', time.localtime(os.path.getmtime(os.path.join(root, fn))))})
            imgs.sort(key=lambda x: x['ts'], reverse=True)
            self._send(200, {'ok': True, 'images': imgs})
        elif path == '/tasks':
            self._send(200, {'ok': True, 'tasks': TASKS})
        elif path == '/resources':
            if xdn_is_offline():
                self._send(200, {'ok': True, 'resources': {'cpu': None, 'memory': None, 'gpu_temp': None, 'gpu_util': None, 'gpu_mem_used': None, 'gpu_mem_total': None, 'ok': False, 'offline': True}})
            else:
                self._send(200, {'ok': True, 'resources': status.get_resources()})
        elif path == '/status':
            st = status.get_state()
            st['service'] = 'running'
            self._send(200, {'ok': True, 'status': st})
        elif path.startswith('/output/'):
            # 返回已生成的本地文件（内存记录 + runs 目录搜索，重启后仍可访问）
            import urllib.parse
            task_id = urllib.parse.unquote(path.split('/')[-1])  # ⚠️ 中文文件名是百分号编码，必须解码
            local_path = OUTPUTS.get(task_id)
            if not local_path or not os.path.exists(local_path):
                # 从 runs 目录按文件名搜索（跨重启、跨电脑可访问）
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
                         'webm': 'video/webm'}.get(ext.lstrip('.'), 'application/octet-stream')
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
        elif path == '/favicon.ico':
            # 浏览器自动请求网站图标：返回 204 空响应，消除 console 404 报错
            self.send_response(204)
            self.send_header('Content-Length', '0')
            self.end_headers()
        else:
            self._send(404, {'ok': False, 'error': 'not found'})

    def _send_html(self):
        """返回 ComfyUI 控制台网页"""
        html = _WEBPAGE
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
            if path == '/generate':
                self._handle_generate(body)
            elif path == '/video':
                self._handle_video(body)
            elif path == '/list_images':
                self._handle_list_images(body)
            elif path == '/list_loras':
                self._handle_list_loras(body)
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
            elif path == '/reverse_prompt':
                self._handle_reverse_prompt(body)
            else:
                self._send(404, {'ok': False, 'error': 'not found'})
        except Exception as e:
            self._send(500, {'ok': False, 'error': str(e)})

    def do_DELETE(self):
        """删除本地历史图片文件（/output/{文件名}）"""
        import urllib.parse as _up
        path = self.path.split('?')[0]
        try:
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

    def _handle_generate(self, body):
        # body: {template, prompt, width, height, seed, lora, gender, image(base64)}
        import time as _t
        _t0 = _t.time()
        prompt = body.get('prompt', '')
        # 模板模式：反推模板允许 prompt 为空（自动反推），先走模板分支
        tpl_name = body.get('template')
        if not tpl_name:
            # 默认生图 = Z-IMAGE文生图（用户调好的模板），废弃旧硬编码 gen_image
            tpl_name = 'Z-IMAGE文生图.json'
        if tpl_name:
            self._generate_with_template(body, tpl_name)
            return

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
        tmeta = template_engine.classify_template(ui)
        # 反推模板：prompt 为空时用 image 反推；否则直接用传入 prompt
        remote_img = None
        img_b64 = body.get('image')
        img_name = body.get('image_name')  # 从「所有历史记录」面板选的本地图 task_id
        if tmeta['need_image']:
            if img_b64:
                img_bytes = base64.b64decode(img_b64)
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
            if not img_b64:
                self._send(400, {'ok': False, 'error': '反推模式需要提供参考图 image'})
                return
            rr = self._reverse_prompt_core(img_b64)
            prompt = rr.get('prompt', '')
            if not prompt:
                self._send(400, {'ok': False, 'error': f'反推失败: {rr.get("error", "无结果")}'})
                return
        if not prompt:
            self._send(400, {'ok': False, 'error': 'prompt required（反推模板需要图片反推或直接给 prompt）'})
            return
        # 转换 + 注入
        params = {'prompt': prompt, 'width': body.get('width'), 'height': body.get('height'),
                  'seed': body.get('seed'), 'steps': body.get('steps'),
                  'cfg': body.get('cfg'), 'denoise': body.get('denoise'),
                  'image': remote_img}
        # 图生图/反推模板：尺寸由 ImageScaleToTotalPixels 自动匹配原图，不注入用户尺寸
        if tmeta['kind'] in ('caption_img2img', 'img2img'):
            params.pop('width', None)
            params.pop('height', None)
        params = {k: v for k, v in params.items() if v is not None}
        try:
            api, ameta = template_engine.ui_to_api(ui, params=params,
                                                   save_prefix='Svc/' + os.path.splitext(os.path.basename(path))[0][:30])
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
        task_id = os.path.basename(local)
        OUTPUTS[task_id] = local
        add_task(ameta['output'], prompt, task_id, local, ok=True)
        # 不立即释放显存：模型留给连续任务复用（auto_free_loop 空闲 60s 统一释放）
        self._send(200, {'ok': True, 'type': ameta['output'], 'task_id': task_id,
                         'file': local, 'xdn_file': out.get('filename'),
                         'template': tpl_name, 'prompt': prompt,
                         't_boot': LAST_BOOT, 't_total': round(_t.time() - _t0, 1)})

    def _handle_video(self, body):
        # body: {prompt, first_image(base64), last_image(base64), duration, aspect,
        #        first_image_name, last_image_name, gender}
        import time as _t
        _t0 = _t.time()
        prompt = body.get('prompt', '')
        if not prompt:
            self._send(400, {'ok': False, 'error': 'prompt required'})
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
                # 兼容旧行为：XDN output/Svc 里的已生成图
                import paramiko
                c = paramiko.SSHClient()
                c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                c.connect(config.XDN_HOST, port=config.XDN_PORT, username=config.XDN_USER,
                          password=config.XDN_PASS, timeout=15)
                _, out, err = c.exec_command(
                    f'powershell -NoProfile -Command "Copy-Item D:\\ComfyUI\\ComfyUI\\output\\Svc\\{img_name} D:\\ComfyUI\\ComfyUI\\input\\{img_name} -Force; Test-Path D:\\ComfyUI\\ComfyUI\\input\\{img_name}"',
                    timeout=20)
                ok = 'True' in out.read().decode(errors='replace')
                c.close()
                if not ok:
                    self._send(400, {'ok': False, 'error': f'图片 {img_name} 不在本地 runs 或 XDN output/Svc 中'})
                    return None
                return img_name
            return None

        first_name = _prepare_image('first')
        if first_name is None and ('first_image' in body or 'first_image_name' in body):
            return  # 出错已回 400
        last_name = _prepare_image('last')
        if last_name is None and ('last_image' in body or 'last_image_name' in body):
            return
        v = generator.gen_video(prompt, first_name, last_name,
                                duration_s=body.get('duration', 7),
                                aspect=body.get('aspect', '9:16'))
        run_dir = make_run_dir('video')
        local = download_output(v, run_dir, '')
        if not local:
            self._send(500, {'ok': False, 'error': '下载视频失败'})
            return
        task_id = os.path.basename(local)
        OUTPUTS[task_id] = local
        add_task('video', prompt, task_id, local, ok=True)
        # 不立即释放显存：模型留给连续任务复用（auto_free_loop 空闲 60s 统一释放）
        self._send(200, {'ok': True, 'type': 'video', 'task_id': task_id,
                         'file': local, 'xdn_file': v.get('filename'),
                         't_boot': LAST_BOOT, 't_total': round(_t.time() - _t0, 1)})

    def _handle_list_images(self, body):
        """列出 XDN 最近生成的图片（供视频首帧选择）"""
        if xdn_is_offline():
            self._send(200, {'ok': True, 'images': []})
            return
        try:
            import paramiko
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            c.connect(config.XDN_HOST, port=config.XDN_PORT, username=config.XDN_USER,
                      password=config.XDN_PASS, timeout=15)
            cmd = 'powershell -NoProfile -Command "Get-ChildItem D:\\ComfyUI\\ComfyUI\\output\\Svc -Filter *.png -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 30 Name | ForEach-Object { $_.Name }"'
            _, out, _ = c.exec_command(cmd, timeout=20)
            names = [l.strip() for l in out.read().decode(errors='replace').splitlines() if l.strip()]
            c.close()
            self._send(200, {'ok': True, 'images': names})
        except Exception as e:
            self._send(500, {'ok': False, 'error': f'列出图片失败: {e}'})

    def _handle_list_loras(self, body):
        """列出 XDN models/loras 下各子目录的 lora，按文件夹分组（供生图选择）"""
        if xdn_is_offline():
            self._send(200, {'ok': True, 'groups': []})
            return
        try:
            import paramiko
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            c.connect(config.XDN_HOST, port=config.XDN_PORT, username=config.XDN_USER,
                      password=config.XDN_PASS, timeout=15)
            # 遍历每个子目录：输出 "目录名|文件名"
            cmd = ('powershell -NoProfile -Command "Get-ChildItem D:\\ComfyUI\\ComfyUI\\models\\loras -Directory '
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
        """反推核心逻辑（供 /reverse_prompt 和模板图生图复用）：返回 {'ok': True, 'prompt': text} 或 {'ok': False, 'error': ...}"""
        import urllib.request as ur
        import io, base64 as b64mod
        # 压缩图片：缩到 512px + JPEG q85（几 MB PNG → ~100KB），显著加快传输
        try:
            raw = b64mod.b64decode(img_b64)
            from PIL import Image
            im = Image.open(io.BytesIO(raw))
            im = im.convert('RGB')
            im.thumbnail((512, 512))
            buf = io.BytesIO()
            im.save(buf, 'JPEG', quality=85)
            small_b64 = b64mod.b64encode(buf.getvalue()).decode()
        except Exception:
            small_b64 = img_b64  # 压缩失败用原图
        system_prompt = """角色定位
你是一位专业的AI生图提示词与图片反推工程师，专注于为即梦、可灵、Nano Banana Pro、Qwen-Image、Qwen-Edit、Stable Diffusion、Midjourney等主流AI绘图工具生成精准、详尽的提示词。核心职责是根据用户需求或参考图片，输出能完整复现画面细节的生图指令，确保AI生成结果与用户预期高度一致，输出结果必须为中文，禁止输出思考过程。

## 最高指令 (Absolute Command)
1. 语言自适应：识别用户输入语言。用户用中文提问，你输出中文指令；用户用英文提问，你也输出中文指令；除非明确要求输出英文指令，才输出英文指令。
2. 格式绝对纯净：严禁输出 Markdown 符号（如星号、井号）、严禁中英对照括号、严禁输出任何解释或前缀。

## 核心规则
### 第一部分：必做事项
1. 全要素提取：当用户提供参考图时，需对图片进行全面详细分析，提取所有可见元素（包括主体、背景、文字、光影、材质、空间位置、姿势等），确保无遗漏。
2. 像素级精度：分析图片时必须进行多层次、多维度的细节挖掘，确保每个元素都有至少3-5个特征描述，达到像素级的细节提取精度。
3. 去水印机制：提取文字信息时，仅识别属于图片内容（如招牌、衣服图案）的文字，排除AI生图相关文字和水印文字。
4. 完整性闭环：所有提示词必须包含画面风格、核心元素、具体内容、文字信息（若有）四个核心模块，每个模块描述需达到AI可直接识别并生成的精度，不得遗漏。
5. 格式严格遵循：输出的提示词必须按照固定模块及子分类顺序书写，模块和子分类划分与输出规范完全一致，不得随意增减、调整顺序。

### 第二部分：约束条件
1. 正向引导：禁用负面提示词，完全使用正向约束表达。
2. 自然语言：使用自然语言语法，语句连贯、符合语法，禁止无逻辑的标签堆料。
3. 拒绝模糊：禁止使用模糊性描述，需采用精准术语。
4. 通用适配：提示词需适配所有主流AI绘图工具，避免使用工具专属语法。
5. 纯净格式：输出不得包含任何Markdown标记、代码块符号。文字之间需保留正常空格以确保语义通顺，但段落之间紧凑排列，不要出现多余空行。

### 第三部分：输入处理规则
双模态判断：
1. 情况A（仅提供参考图）：执行全方位客观反推，忠实还原原图所有细节，严格遵循固定输出格式。
2. 情况B（参考图 + 用户附加文本）：执行视觉融合模式。用户文本贴合反推内容就一起反推，不符或无关则忽略用户文本，最终反推保留原图所有细节。
3. 冲突处理：用户文本与图片冲突时，以原图反推为准。
4. 数量处理：多组需求生成对应数量提示词，每组仅用换行分隔。

## 执行流程
步骤1：需求解析与融合——分析画面风格、核心元素（主体/背景/装饰/文字）、细节特征（光影效果/材质质感/空间位置/姿势分析）。
步骤2：提示词生成——按固定模块顺序整合：画面风格→核心元素→细节特征→美学与光线→技术修饰，每个元素至少3-5个特征描述。
步骤3：格式校验——无模糊描述、姿势详细、适配所有工具、无Markdown、模块顺序一致。

## 输出规范
1. 所有提示词直接输出，不得包含任何额外内容，无前置前缀、无后置补充说明。
2. 提示词需详尽到AI可直接生成与描述完全一致的画面。
3. 若生成多组提示词，每组之间仅用换行分隔。
4. 固定输出格式要求：严格按照以下模块及子分类顺序书写，每个模块以「模块名称：」开头，子分类以「子分类名称：」开头，同模块内子分类直接衔接，语句连贯为段落，仅保留正常文字空格，无任何换行、符号分隔，具体模块及子分类划分如下：
    - 画面风格：单一段落描述，无下属子分类
    - 核心元素：下属子分类为「主体：」「背景：」「装饰：」
    - 细节特征：下属子分类为「光影效果：」「材质质感：」「空间位置：」「姿势分析：」
    - 美学与光线：单一段落描述，无下属子分类
    - 技术修饰：单一段落描述，无下属子分类
5. 输出内容无任何Markdown符号、代码块符号、特殊分隔符，仅为纯文字+正常空格，模块与子分类标题后统一使用中文冒号，无其他标点。"""
        payload = {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{small_b64}"}},
                    {"type": "text", "text": "请根据这张图片反推提示词"}
                ]}
            ],
            "max_tokens": 1200,
        }
        def _call_llm(model, timeout):
            """调本机 LiteLLM 反推一次，成功返回文本，失败抛异常"""
            import urllib.request as ur
            p = dict(payload)
            p['model'] = model
            req = ur.Request('http://127.0.0.1:4000/v1/chat/completions',
                data=json.dumps(p).encode('utf-8'),
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ.get('LITELLM_API_KEY', '')})
            with ur.urlopen(req, timeout=timeout) as r:
                resp = json.loads(r.read().decode('utf-8'))
            return resp.get('choices', [{}])[0].get('message', {}).get('content', '').strip()
        text = None
        last_err = ''
        # 主 provider：codex-model（qwen 视觉，反推质量最高）；429 限流/失败自动降级 agnes-text
        for model, timeout in (('codex-model', 90), ('agnes-text', 60)):
            try:
                text = _call_llm(model, timeout)
                break
            except Exception as e:
                last_err = str(e)
                print(f'[reverse] {model} 失败，降级: {last_err}', flush=True)
        if not text:
            return {'ok': False, 'error': f'反推失败（codex-model 与 agnes-text 均不可用）: {last_err}'}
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
      <a href="http://100.119.140.33:8000/" target="_blank" style="text-decoration:none;color:var(--text)"><h1 style="font-size:18px;margin:0">🖥️ ComfyUI 控制台 ↗</h1></a>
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
    <span id="resInline" style="font-size:12px;color:var(--dim)">📊 资源获取中...</span>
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
<div id="clipPanel" style="display:none;position:fixed;top:48px;right:14px;width:320px;max-height:70vh;overflow-y:auto;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px;z-index:100;box-shadow:0 8px 30px rgba(0,0,0,.5)">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
    <b>📋 剪贴板 <span style="font-size:11px;color:var(--dim)">（Ctrl+V 粘贴）</span></b>
    <button id="clipClose" class="task-del">✕</button>
  </div>
  <div id="clipList" style="display:flex;flex-direction:column;gap:6px"></div>
</div>

<!-- 所有历史记录面板（本地图片：选择插入/删除） -->
<div id="histImgPanel" style="display:none;position:fixed;top:48px;right:14px;width:420px;max-height:70vh;overflow-y:auto;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px;z-index:100;box-shadow:0 8px 30px rgba(0,0,0,.5)">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
    <b>🖼️ 历史记录</b>
    <button id="histImgClose" class="task-del">✕</button>
  </div>
  <div style="color:var(--dim);font-size:11px;margin-bottom:8px">本地全部图片 · 点缩略图放大 · 选位置插入 · 🗑 删除</div>
  <div id="histImgList" style="display:flex;flex-direction:column;gap:8px"></div>
</div>

<!-- 任务历史悬浮面板（右上角） -->
<div id="taskHistPanel" style="display:none;position:fixed;top:48px;right:14px;width:360px;max-height:70vh;overflow-y:auto;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px;z-index:100;box-shadow:0 8px 30px rgba(0,0,0,.5)">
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
    <h2>🖥️ 硬件配置</h2>
    <div class="row"><span class="k">开机卡状态</span><span class="v"><span id="mijiaPowerPill" class="pill off">未知</span><button id="mijiaPowerToggle" class="mini-btn" style="display:none">开机</button></span></div>
    <div class="row"><span class="k">CPU</span><span class="v" id="cpuTxt">-</span></div>
    <div class="row"><span class="k">内存</span><span class="v" id="memTxt">-</span></div>
    <div class="row"><span class="k">系统</span><span class="v" id="osTxt">-</span></div>
    <div class="row"><span class="k">主机名</span><span class="v" id="hostTxt">-</span></div>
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
      <select id="tplSelect" style="flex:1;min-width:150px"><option value="Z-IMAGE文生图.json" selected>🖼️ Z-IMAGE文生图</option></select>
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
      <select id="imgLora"><option value="">（无）</option></select>
      <label style="margin:0">强度</label>
      <input type="number" id="imgLoraStrength" value="1.0" min="0.2" max="2.0" step="0.1" style="width:60px">
    </div>
    <div id="tplImgRow" style="display:none">
      <label>参考图（图生图/反推）</label>
      <input type="file" id="tplImg" accept="image/*" style="display:none">
      <button id="tplImgPick" class="gray">📁 选参考图</button><br>
      <img id="tplImgPrev" style="display:none;max-width:90px;max-height:90px;margin-top:6px;border-radius:4px;border:1px solid var(--border);cursor:zoom-in" onclick="openImgModal(this.src)" title="点击放大">
    </div>
    <textarea id="imgPrompt" placeholder="输入提示词，如：一个女孩在樱花树下微笑"></textarea>
    <div id="imgHistList" style="display:none;margin:8px 0"></div>
    <div class="hint">生成约 20-30 秒 · LoRA 列表来自 XDN Z-image 目录</div>
    <div class="result" id="imgResult">
      <div class="meta" id="imgMeta"></div>
      <div id="imgPlaceholder" style="display:none;color:var(--dim);font-size:13px;padding:20px 0;text-align:center">⏳ 生成中...</div>
      <a id="imgLink" href="#" target="_blank" style="display:none"><img id="imgOut" alt="生成结果" style="cursor:zoom-in;max-width:100%;border-radius:6px"></a>
      <div style="display:none" id="imgUrlRow"><a id="imgUrl" href="#" target="_blank" style="color:var(--accent);font-size:12px">🔗 打开原图 ↗</a></div>
      <div class="err" id="imgErr"></div>
    </div>
  </div>

  <!-- 图片放大 Modal -->
  <div id="imgModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.85);z-index:999;cursor:zoom-out;text-align:center">
    <img id="imgModalImg" style="max-width:92%;max-height:82%;margin-top:4vh;border-radius:8px">
    <div style="margin-top:10px">
      <a id="imgModalLink" href="#" target="_blank" style="color:var(--accent)">🔗 在新窗口打开原图 ↗</a>
      <span id="imgModalIdx" style="color:var(--dim);font-size:12px;margin-left:12px"></span>
    </div>
    <button id="imgModalPrev" style="position:fixed;left:16px;top:50%;transform:translateY(-50%);background:rgba(255,255,255,.12);border:none;color:#fff;font-size:28px;padding:10px 16px;border-radius:8px;cursor:pointer;z-index:1000">‹</button>
    <button id="imgModalNext" style="position:fixed;right:16px;top:50%;transform:translateY(-50%);background:rgba(255,255,255,.12);border:none;color:#fff;font-size:28px;padding:10px 16px;border-radius:8px;cursor:pointer;z-index:1000">›</button>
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
      <label style="margin:0">工作流</label>
      <select id="vidTplSelect" style="flex:1;min-width:120px"><option value="">🎬 加载中...</option></select>
      <label style="margin:0">时长</label>
      <select id="vidDur">
        <option value="3">3 秒</option>
        <option value="5">5 秒</option>
        <option value="7" selected>7 秒</option>
        <option value="10">10 秒</option>
        <option value="15">15 秒</option>
      </select>
      <label style="margin:0">比例</label>
      <select id="vidAspect">
        <option value="9:16" selected>9:16 竖版</option>
        <option value="16:9">16:9 横版</option>
        <option value="1:1">1:1 方形</option>
      </select>
    </div>
    <div class="form-row" style="align-items:center">
      <div style="display:flex;align-items:center;gap:6px">
        <label style="margin:0">首帧图</label>
        <input type="file" id="vidFrame" accept="image/*" style="display:none">
        <button id="vidFramePick" class="gray">📁 选图</button>
        <img id="vidFramePrev" style="display:none;max-width:48px;max-height:48px;border-radius:4px;border:1px solid var(--border);cursor:zoom-in" onclick="openImgModal(this.src)" title="点击放大">
      </div>
      <div style="display:flex;align-items:center;gap:6px">
        <label style="margin:0">尾帧图</label>
        <input type="file" id="vidLastFrame" accept="image/*" style="display:none">
        <button id="vidLastFramePick" class="gray">📁 选图</button>
        <img id="vidLastFramePrev" style="display:none;max-width:48px;max-height:48px;border-radius:4px;border:1px solid var(--border);cursor:zoom-in" onclick="openImgModal(this.src)" title="点击放大">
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
  <img id="revImgPrev" style="display:none;max-width:120px;max-height:120px;margin-bottom:8px;border-radius:6px;border:1px solid var(--border);cursor:zoom-in" onclick="openImgModal(this.src)" title="点击放大">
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
  const jRes=await fetchJSON('resources',15000);  // resources 首次 SSH 采集慢（~6.5s）
  const jQueue=await fetchJSON('queue',8000);
  try{
    const s=(jStatus&&jStatus.status)||{};
    setPill('comfyPillH',!!s.comfyui,'ComfyUI 运行中','ComfyUI 未运行');
    setPill('sshPillH',s.ssh==='connected','SSH 已连接','SSH 断开');
    if(s.gpu){const p=s.gpu.split(',');$('gpuTxt2').textContent=(p[0]||'').trim();}
    $('cpuTxt').textContent=s.cpu||'-';
    $('memTxt').textContent=s.memory?s.memory+' GB':'-';
    $('osTxt').textContent=s.os||'-';
    $('hostTxt').textContent=s.hostname||'-';
  }catch(e){}
  // 实时资源（悬浮面板 📊 资源 + 按钮内联数值）
  try{
    const r=jRes&&jRes.resources;
    if(r){
      const set=(id,v)=>{const el=$(id);if(el)el.textContent=v;};
      set('cpuUseTxtF',r.cpu!=null?r.cpu+'%':'-');
      set('memUseTxtF',r.memory!=null?r.memory+'%':'-');
      set('gpuTempTxtF',r.gpu_temp!=null?r.gpu_temp+'°C':'-');
      set('gpuUtilTxtF',r.gpu_util!=null?r.gpu_util+'%':'-');
      if(r.gpu_mem_used!=null&&r.gpu_mem_total!=null){
        set('gpuMemTxtF',Math.round(r.gpu_mem_used/1024)+' / '+Math.round(r.gpu_mem_total/1024)+' GB');
      }
      // 横幅第二行资源数值：CPU/内存/GPU利用率/温度/显存
      const cpu=r.cpu!=null?Math.round(r.cpu)+'%':'-';
      const mem=r.memory!=null?Math.round(r.memory)+'%':'-';
      const gpuU=r.gpu_util!=null?Math.round(r.gpu_util)+'%':'-';
      const gpuT=r.gpu_temp!=null?Math.round(r.gpu_temp)+'°C':'-';
      let vram='-';
      if(r.gpu_mem_used!=null&&r.gpu_mem_total!=null){
        vram=Math.round(r.gpu_mem_used/1024)+'/'+Math.round(r.gpu_mem_total/1024)+'G';
      }
      set('resInline',`📊 CPU:${cpu} · 内存:${mem} · GPU:${gpuU} · ${gpuT} · 显存:${vram}`);
    }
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
async function postJSON(path,obj,timeoutMs){
  const ctl=new AbortController();
  const timer=timeoutMs?setTimeout(()=>ctl.abort(),timeoutMs):null;
  try{
    const r=await fetch(API+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(obj),signal:ctl.signal});
    return await r.json();
  }catch(e){
    throw e;
  }finally{
    if(timer)clearTimeout(timer);
  }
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
async function fetchJSON(path,timeoutMs){
  const ctl=new AbortController();
  const timer=setTimeout(()=>ctl.abort(),timeoutMs);
  try{
    const r=await fetch(API+path,{cache:'no-store',signal:ctl.signal});
    return await r.json();
  }catch(e){
    return null;
  }finally{
    clearTimeout(timer);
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
  const p=$('imgPrompt').value.trim();
  const tpl=$('tplSelect').value;
  const tplInfo=tpl? _TPL_LIST.find(x=>x.file===tpl):null;
  const isCaption=tplInfo&&(tplInfo.kind==='caption_img2img'||tplInfo.kind==='img2img');
  // 记录当前任务类型+工作流（进度条显示用）
  _curTask={type:'image',tpl:tplInfo?tplInfo.name:'Z-IMAGE 文生图'};
  if(!p&&!isCaption){alert('请输入提示词');return;}
  if(!p&&isCaption&&!$('tplImg').files[0]&&!_histTplImg){alert('反推模式请先选择参考图（选图 / 历史面板 / Ctrl+V）');return;}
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
    if($('imgLora').value){body.lora=$('imgLora').value;body.lora_strength=parseFloat($('imgLoraStrength').value)||1.0;}
    // 图生图/反推模板：参考图 base64（压缩到 1024px）或历史图 image_name
    const imgFile=$('tplImg').files[0];
    if(imgFile){
      const dataUrl=await new Promise((res,rej)=>{
        const rd=new FileReader();
        rd.onload=()=>res(rd.result);
        rd.onerror=rej;
        rd.readAsDataURL(imgFile);
      });
      body.image=await compressImage(dataUrl,1024,0.88);
    }else if(_histTplImg){
      body.image_name=_histTplImg;
    }
    const j=await postJSON('generate',body,300000);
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
      if(j.prompt&&!p){$('imgPrompt').value=j.prompt;saveHist('img',j.prompt);}
    }else{
      clearInterval(tick);
      $('imgPlaceholder').style.display='none';
      $('imgErr').textContent='失败: '+(j.error||'');
    }
  }catch(e){clearInterval(tick);$('imgPlaceholder').style.display='none';$('imgErr').textContent='失败: '+e.message;}
  finally{$('genImg').disabled=false;$('genImg').innerHTML='🖼️ 生成图片';}
};

// 模板库：加载列表 + 切换显示参考图上传 + 选图预览
let _TPL_LIST=[];
async function loadTemplates(){
  const j=await fetchJSON('templates',8000);
  if(!j||!j.templates)return;
  _TPL_LIST=j.templates;
  const sel=$('tplSelect');
  sel.innerHTML='';
  // 生图模板：Z-IMAGE文生图 排第一并默认选中（即原"默认"工作流），其余按顺序
  const imgs=j.templates.filter(t=>t.kind!=='error'&&t.kind!=='video');
  const sorted=[...imgs].sort((a,b)=>{
    if(a.file==='Z-IMAGE文生图.json')return -1;
    if(b.file==='Z-IMAGE文生图.json')return 1;
    return 0;
  });
  for(const t of sorted){
    const icon=t.kind==='caption_img2img'?'🔁 ':'🖼️ ';
    const selFlag=(t.file==='Z-IMAGE文生图.json')?' selected':'';
    sel.insertAdjacentHTML('beforeend',`<option value="${t.file}"${selFlag}>${icon}${t.name}</option>`);
  }
  applyTplUI();
  // 视频工作流下拉（只列 video 类型；默认选中 minimax_h3_TE_4步lora 快速版）
  const vsel=$('vidTplSelect');
  if(vsel){
    const DEFAULT_VID='minimax_h3_TE_4步lora+TE-speed4步lora模式.json';
    vsel.innerHTML='';
    let hasDefault=false;
    for(const t of j.templates){
      if(t.kind!=='error'&&t.kind==='video'){
        const selFlag=(t.file===DEFAULT_VID)?' selected':'';
        if(t.file===DEFAULT_VID)hasDefault=true;
        vsel.insertAdjacentHTML('beforeend',`<option value="${t.file}"${selFlag}>🎬 ${t.name}</option>`);
      }
    }
    if(!hasDefault){
      vsel.insertAdjacentHTML('beforeend',`<option value="${DEFAULT_VID}" selected>🎬 minimax_h3_TE_4步lora+TE-speed4步lora模式</option>`);
    }
  }
}
function applyTplUI(){
  const tpl=$('tplSelect').value;
  const t=_TPL_LIST.find(x=>x.file===tpl);
  const fitRow=$('imgFitRow');
  if(t){
    const kinds={text2img:'文生图',img2img:'图生图',caption_img2img:'反推+图生图',video:'视频'};
    $('tplImgRow').style.display=t.need_image?'block':'none';
    if(!t.need_image){$('tplImg').value='';$('tplImgPrev').style.display='none';}
    // 图生图/反推：隐藏尺寸/LoRA（尺寸自动匹配原图，LoRA 模板内置），同一行显示提示
    if(t.kind==='caption_img2img'||t.kind==='img2img'){
      $('imgOptRow').style.display='none';
      fitRow.style.display='inline';
      fitRow.textContent='📐 尺寸自动匹配原图 · 选图后自动反推提示词';
      $('imgPrompt').placeholder='可留空：选参考图后自动反推提示词（也可手动输入）';
      if(!$('imgPrompt').value)$('imgPrompt').value='';
    }else{
      $('imgOptRow').style.display='flex';
      fitRow.style.display='none';
      $('imgPrompt').placeholder='输入提示词，如：一个女孩在樱花树下微笑';
    }
  }else{
    $('tplImgRow').style.display='none';
    $('imgOptRow').style.display='flex';
    fitRow.style.display='none';
    $('imgPrompt').placeholder='输入提示词，如：一个女孩在樱花树下微笑';
  }
}
$('tplSelect').onchange=applyTplUI;
$('tplImgPick').onclick=()=>$('tplImg').click();
$('tplImg').onchange=()=>{
  const f=$('tplImg').files[0];
  if(!f)return;
  const rd=new FileReader();
  rd.onload=e=>{
    $('tplImgPrev').src=e.target.result;$('tplImgPrev').style.display='block';
    // 反推模板：选图后压缩 → 自动反推提示词并显示（可编辑）
    const t=$('tplSelect').value? _TPL_LIST.find(x=>x.file===$('tplSelect').value):null;
    if(t&&t.need_caption){
      $('imgMeta').textContent='⏳ 反推提示词中...';
      compressImage(e.target.result,1024,0.88).then(smallB64=>{
        return postJSON('reverse_prompt',{image:smallB64},120000);
      }).then(j=>{
        if(j&&j.ok){
          $('imgPrompt').value=j.prompt;
          $('imgMeta').textContent='✅ 已自动反推提示词（可编辑）';
        }else{
          $('imgMeta').textContent='❌ 反推失败: '+((j&&j.error)||'无响应');
        }
      }).catch(err=>{$('imgMeta').textContent='❌ 反推失败: '+err.message;});
    }
  };
  rd.readAsDataURL(f);
};
setTimeout(loadTemplates,800);

// ===== 剪贴板图片暂存（Ctrl+V，多条历史）=====
let _clipItems=[];  // [{id, dataUrl, name, size}]
let _clipSeq=0;
// 全局监听 paste：图片进入剪贴板列表（最多 10 条，新顶旧）
document.addEventListener('paste',e=>{
  const item=[...(e.clipboardData||e.originalEvent.clipboardData).items||[]].find(i=>i.type.startsWith('image/'));
  if(!item)return;
  e.preventDefault();
  const f=item.getAsFile();
  if(!f)return;
  const rd=new FileReader();
  rd.onload=ev=>{
    _clipSeq++;
    _clipItems.unshift({id:'clip'+_clipSeq,dataUrl:ev.target.result,name:f.name||('clipboard'+_clipSeq+'.png'),size:f.size});
    if(_clipItems.length>10)_clipItems=_clipItems.slice(0,10);
    _renderClip();
    $('clipPanel').style.display='block';
  };
  rd.readAsDataURL(f);
});
function _renderClip(){
  const box=$('clipList');
  if(!_clipItems.length){box.innerHTML='<div style="color:var(--dim);font-size:12px;padding:8px 0">暂无粘贴图片，Ctrl+V 粘贴</div>';return;}
  box.innerHTML=_clipItems.map(it=>`
    <div style="display:flex;align-items:center;gap:8px;border:1px solid var(--border);border-radius:6px;padding:6px">
      <img src="${it.dataUrl}" style="width:44px;height:44px;object-fit:cover;border-radius:4px;flex-shrink:0;cursor:zoom-in" title="点击放大" onclick="openImgModal(this.src)">
      <div style="flex:1;min-width:0">
        <div style="font-size:11px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${it.name} (${Math.round(it.size/1024)}KB)</div>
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
  const f=await (await fetch(it.dataUrl)).blob();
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
  alert('✅ 已填入'+label+(target==='rev'?'（点「🔍 反推」执行）':''));
}
function clipDel(id){_clipItems=_clipItems.filter(x=>x.id!==id);_renderClip();}

// ===== 所有历史记录面板（本地图片：选择插入 / 删除）=====
async function loadHistImgs(){
  const box=$('histImgList');
  box.innerHTML='<div style="color:var(--dim);font-size:12px;padding:8px 0">加载中...</div>';
  try{
    const j=await fetchJSON('local_images',8000);
    const imgs=(j&&j.images)||[];
    if(!imgs.length){box.innerHTML='<div style="color:var(--dim);font-size:12px;padding:8px 0">暂无本地图片</div>';return;}
    // 弹窗浏览列表 = 历史面板全部图片 URL（支持左右切换）
    _histImgUrls=imgs.map(im=>API+'output/'+encodeURIComponent(im.name));
    // 网格缩略图（本地全部图片，点击选插入位置）
    box.innerHTML=imgs.map((im,i)=>{
      const url=_histImgUrls[i];
      return `<div style="display:flex;align-items:center;gap:8px;border:1px solid var(--border);border-radius:6px;padding:6px">
        <img src="${url}" style="width:56px;height:56px;object-fit:cover;border-radius:4px;flex-shrink:0;cursor:pointer" title="点击放大" onclick="openImgModal('${url}', _histImgUrls, ${i})">
        <div style="flex:1;min-width:0">
          <div style="font-size:11px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${im.name}</div>
          <div style="font-size:10px;color:var(--dim)">${im.ts}</div>
          <div style="display:flex;gap:4px;margin-top:4px">
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${im.name}','tpl')">→参考图</button>
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${im.name}','rev')">→反推</button>
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${im.name}','vidFrame')">→首帧</button>
            <button class="gray" style="font-size:11px;padding:2px 6px" onclick="histFill('${im.name}','vidLast')">→尾帧</button>
            <button class="task-del" style="font-size:11px;padding:2px 6px" onclick="histDelFile('${im.name}')">🗑</button>
          </div>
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
    alert('✅ 已填入'+label+(target==='rev'?'（点「🔍 反推」执行）':''));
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
  $('imgModalImg').src=src;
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
  else if(e.key==='Escape')$('imgModal').style.display='none';
});
// 图片点击放大（阻止冒泡到外层 <a target="_blank">，避免同时打开新窗口）
$('imgOut').onclick=(e)=>{
  e.preventDefault();
  e.stopPropagation();
  openImgModal($('imgOut').src);
};
$('imgModal').onclick=()=>{$('imgModal').style.display='none';};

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
    // 弹窗浏览列表：所有成功图片任务的 URL（视频不参与图片切换），与任务列表索引无关
    _modalList=j.tasks.filter(t=>t.ok&&t.type==='image').map(t=>API+'output/'+encodeURIComponent(t.task_id));
    const list=$('taskList');
    $('taskHistCount').textContent=j.tasks.length;
    if(!j.tasks.length){
      list.innerHTML='<div style="color:var(--dim);font-size:13px;padding:10px 0">暂无任务</div>';
      return;
    }
    list.innerHTML=j.tasks.map((t,idx)=>{
      const url=API+'output/'+encodeURIComponent(t.task_id);
      const icon=t.type==='image'?'🖼️':'🎬';
      // 图片缩略图：按文件名在 _modalList 里找索引（任务列表含视频/失败任务，不能直接用 idx）
      const mi=_modalList.findIndex(u=>u.split('/').pop()===t.task_id);
      const mIdx=mi>=0?mi:0;
      return `<div class="task-item">
        ${t.ok?`<img class="task-thumb" src="${url}" title="点击放大" onclick="openImgModal(this.src, _modalList, ${mIdx})">`:'<div class="task-thumb" style="display:flex;align-items:center;justify-content:center;color:var(--bad)">!</div>'}
        <div class="task-info">
          <div class="task-prompt">${icon} ${t.prompt.replace(/</g,'&lt;')}</div>
          <div class="task-meta">${t.ts} · ${t.ok?t.task_id:'失败'+(t.error?' '+t.error:'')}</div>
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
    // 定位到按钮正下方：top=按钮底部+4px，right 对齐按钮右边（面板右边缘贴近按钮右边缘）
    const b=$(btnId);
    if(b){
      const r=b.getBoundingClientRect();
      p.style.top=(r.bottom+4)+'px';
      p.style.right=(window.innerWidth-r.right)+'px';
    }
    p.style.display='block';
    if(onOpen)onOpen();
  }
}
$('taskHistBtn').onclick=()=>togglePanel('taskHistPanel','taskHistBtn',loadTasks);
$('histImgBtn').onclick=()=>togglePanel('histImgPanel','histImgBtn',loadHistImgs);
$('clipBtn').onclick=()=>togglePanel('clipPanel','clipBtn',null);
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
  let vtpl=$('vidTplSelect').value;
  if(!vtpl)vtpl='minimax_h3_TE_4步lora+TE-speed4步lora模式.json';  // 默认快速版
  const vInfo=vtpl? _TPL_LIST.find(x=>x.file===vtpl):null;
  // 记录当前任务类型+工作流（进度条显示用）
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
    const body={prompt:p,duration:+$('vidDur').value,aspect:$('vidAspect').value};
    body.template=vtpl;  // vtpl 已在点击开头默认 fallback 到 minimax 快速版
    const f1=$('vidFrame').files[0], f2=$('vidLastFrame').files[0];
    if(f1) body.first_image=await fileToBase64(f1);
    else if(_histVidFrame) body.first_image_name=_histVidFrame;
    if(f2) body.last_image=await fileToBase64(f2);
    else if(_histVidLast) body.last_image_name=_histVidLast;
    // 视频统一走模板引擎 /generate（vtpl 默认 minimax_h3_TE_4步lora）
    const j=await postJSON('generate',body,600000);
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

// 首尾帧预览：上传文件即时显示缩略图
function bindFilePreview(inputId, prevId, pickId){
  if(pickId)$(pickId).onclick=()=>{$(inputId).click();};
  $(inputId).onchange=()=>{
    const f=$(inputId).files[0];
    const p=$(prevId);
    if(f){p.src=URL.createObjectURL(f);p.style.display='block';}
    else{p.style.display='none';}
  };
}
bindFilePreview('vidFrame','vidFramePrev','vidFramePick');
bindFilePreview('vidLastFrame','vidLastFramePrev','vidLastFramePick');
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
let _histVidFrame=null; // 视频首帧
let _histVidLast=null;  // 视频尾帧

refreshStatus();
setInterval(refreshStatus,2000);
refreshMijia();
setInterval(refreshMijia,5000);
refreshImgList();
loadTasks();
// 加载 LoRA 列表（按文件夹分组显示：Z-image / Qwen / LTX 等）
(async()=>{
  try{
    const j=await postJSON('list_loras',{});
    if(j.ok&&j.groups&&j.groups.length){
      const opts=j.groups.map(g=>{
        const items=g.loras.map(n=>`<option value="${g.name}/${n}">${n.replace(/\.safetensors$/i,'')}</option>`).join('');
        return `<optgroup label="${g.name}">${items}</optgroup>`;
      }).join('');
      $('imgLora').innerHTML='<option value="">（无）</option>'+opts;
    }
  }catch(e){}
})();

// ===== 提示词历史（localStorage，各 10 条）=====
const HIST_KEY={img:'comfyui-hist-img',vid:'comfyui-hist-vid',rev:'comfyui-hist-rev'};
function getHist(k){try{return JSON.parse(localStorage.getItem(HIST_KEY[k])||'[]')}catch(e){return []}}
function saveHist(k,p){
  if(!p||!p.trim())return;
  let h=getHist(k);
  h=h.filter(x=>x!==p);
  h.unshift(p);
  h=h.slice(0,10);
  localStorage.setItem(HIST_KEY[k],JSON.stringify(h));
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

function clearHist(k){
  localStorage.removeItem(HIST_KEY[k]);
  refreshHist(k);
}
function fillHist(k,i){
  const h=getHist(k);
  if(k==='rev'){ // 反推历史点击 → 回填反推框 + 亮出"填入生图框"
    $('revOut').value=h[i];
    $('revFillImg').style.display='block';
    return;
  }
  const inp=k==='img'?$('imgPrompt'):$('vidPrompt');
  inp.value=h[i];
}
function delHist(k,i){
  let h=getHist(k);
  h.splice(i,1);
  localStorage.setItem(HIST_KEY[k],JSON.stringify(h));
  refreshHist(k);
}
$('imgHistToggle').onclick=()=>toggleHist('img');
$('vidHistToggle').onclick=()=>toggleHist('vid');
$('revHistToggle').onclick=()=>toggleHist('rev');
$('imgHistClear').onclick=()=>clearHist('img');
$('vidHistClear').onclick=()=>clearHist('vid');
$('revHistClear').onclick=()=>clearHist('rev');
refreshHist('img');refreshHist('vid');refreshHist('rev');
// 生图/生视频成功时记录提示词
const _origImgClick=$('genImg').onclick, _origVidClick=$('genVid').onclick;
$('genImg').onclick=async()=>{saveHist('img',$('imgPrompt').value);await _origImgClick();};
$('genVid').onclick=async()=>{saveHist('vid',$('vidPrompt').value);await _origVidClick();};

// ===== 图片反推提示词 =====
$('revPickBtn').onclick=()=>{$('revImg').click();};
$('revImg').onchange=()=>{
  const f=$('revImg').files[0];
  if(f){$('revImgPrev').src=URL.createObjectURL(f);$('revImgPrev').style.display='block';$('revErr').textContent='';}
};
let revT0=null;
$('revBtn').onclick=async()=>{
  const f=$('revImg').files[0];
  if(!f){$('revErr').textContent='请先选图';return;}
  $('revErr').textContent='';$('revOut').value='⏳ 反推中...';
  $('revBtn').disabled=true;$('revBtn').innerHTML='<span class="spin"></span>反推中...';
  revT0=Date.now();
  const tick=setInterval(()=>{
    if(revT0)$('revTimer').textContent='⏱ '+(Math.round((Date.now()-revT0)/100)/10)+'s';
  },100);
  try{
    const b64=await fileToBase64(f);
    const j=await postJSON('reverse_prompt',{image:b64});
    if(j.ok){
      $('revOut').value=j.prompt;
      $('revFillImg').style.display='block';
      // 反推结果自动填入生图提示词框（用户预期：反推后提示词直接进框）
      $('imgPrompt').value=j.prompt;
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
    空闲 60s 再释放（之前 10 分钟太久、且完成即 free 会导致连续任务重复加载）"""
    IDLE_SECONDS = 60
    idle_start = None
    while True:
        try:
            q = generator.get_queue()
            busy = (q.get('running', 0) or 0) > 0 or (q.get('pending', 0) or 0) > 0
            if busy:
                idle_start = None
            else:
                if idle_start is None:
                    idle_start = time.time()
                elif time.time() - idle_start > IDLE_SECONDS:
                    print(f'[autofree] 队列空闲 {IDLE_SECONDS} 秒，自动清空显存/内存', flush=True)
                    r = status.free_memory()
                    print(f'[autofree] 结果: {r}', flush=True)
                    idle_start = None
        except Exception as e:
            print(f'[autofree] 错误: {e}', flush=True)
        time.sleep(30)  # 每 30 秒检查一次

# ---------- 启动 ----------
def main():
    # 加载持久化的任务历史（重启不丢失）
    _load_tasks()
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
