# xdn_client.py - XDN 长连接 + 状态监视 + 生图/生视频
import threading
import time
import socket
import json
import os
import subprocess
import shutil
import urllib.request
import urllib.error

import paramiko
import requests

import config


def _prod_prefix(model, task):
    """产物命名前缀：<img|video|audio>/<模型>_<任务>_<月日-时分>
    与 template_engine.auto_save_prefix 同格式：ComfyUI output 下按媒体类型分目录，
    文件名直接看出是什么模型、什么任务出的。"""
    if task in ('t2v', 'i2v', 'l2v', 'fl2v', 'ref2v'):
        sd = 'video'
    elif task in ('music', 'cover', 'speech'):
        sd = 'audio'
    else:
        sd = 'img'
    return '%s/%s_%s_%s' % (sd, model, task, time.strftime('%m%d-%H%M'))


def _mdl_path(p):
    """模型子目录路径按当前后端 OS 转分隔符。
    [2026-10-26] 双机自适应：ComfyUI 枚举模型时 Windows(XDN) 用反斜杠、Linux(XDB) 用正斜杠，
    直构图写死 '/' 在 XDN 上会 value_not_in_list 400（视频全断）。"""
    return p.replace('/', '\\') if config.backend_os_name() == 'nt' else p


# [2026-10-26 双系统] XDB(Debian) 没装 nvidia-smi 二进制（nvidia-smi 包是 transitional 空壳），
# GPU 信息改走 ComfyUI venv 里的 pynvml。输出 name|util%|tempC|usedMiB|totalMiB。
_XDB_GPU_PY = (
    "/opt/ComfyUI/venv291/bin/python -c \"import pynvml;"
    "pynvml.nvmlInit();h=pynvml.nvmlDeviceGetHandleByIndex(0);"
    "n=pynvml.nvmlDeviceGetName(h);n=n.decode() if isinstance(n,bytes) else n;"
    "u=pynvml.nvmlDeviceGetUtilizationRates(h);m=pynvml.nvmlDeviceGetMemoryInfo(h);"
    "t=pynvml.nvmlDeviceGetTemperature(h,pynvml.NVML_TEMPERATURE_GPU);"
    "print('%s|%f|%f|%f|%f'%(n,u.gpu,t,m.used/1048576.0,m.total/1048576.0))\""
)


# ---------- SSH 长连接 ----------
class XDNConnection:
    """XDN SSH 长连接（常驻，实时可查可发指令）"""

    def __init__(self, host=None, user=None, password=None, port=None):
        self._host = host or config.XDN_HOST
        self._user = user or config.XDN_USER
        self._pass = password or config.XDN_PASS
        self._port = port or config.XDN_PORT
        self._client = None
        # ⚠️ RLock（可重入）：exec() 持锁期间会调 connect()/重连，普通 Lock 会自锁死
        self._lock = threading.RLock()
        self.status = 'disconnected'  # disconnected/connecting/connected
        self.last_error = ''

    def connect(self, timeout=15):
        with self._lock:
            if self._client:
                try:
                    # 已连接则确认存活
                    self._client.exec_command('echo ok', timeout=5)
                    self.status = 'connected'
                    return True
                except Exception:
                    self.close_locked()
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            try:
                c.connect(self._host, port=self._port,
                          username=self._user, password=self._pass,
                          timeout=timeout)
                # 保活
                c.get_transport().set_keepalive(30)
                self._client = c
                self.status = 'connected'
                self.last_error = ''
                return True
            except Exception as e:
                self.status = 'disconnected'
                self.last_error = str(e)
                return False

    def close_locked(self):
        try:
            if self._client:
                self._client.close()
        except Exception:
            pass
        self._client = None
        self.status = 'disconnected'

    def close(self):
        with self._lock:
            self.close_locked()

    def _exec_once(self, cmd, timeout, result):
        """在已连接的长连接上执行一次命令，结果写入 result。
        ⚠️ 看门狗：exec_command 在 TCP 半开（主机断电无 RST）时可能无界等待
        （channel event wait 不受 socket/channel timeout 约束），用独立线程 +
        join 硬超时；超时即断开连接（worker 线程随 transport 关闭退出）。
        返回 True=完成（result 含 out/err 或 exc），False=超时（连接已断开）。"""
        def _run():
            try:
                _, out, err = self._client.exec_command(cmd, timeout=timeout)
                result['out'] = out.read().decode('utf-8', errors='replace')
                result['err'] = err.read().decode('utf-8', errors='replace')
            except Exception as e:
                result['exc'] = e
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout + 2)
        if t.is_alive():
            self.close_locked()
            return False
        return True

    def exec(self, cmd, timeout=30):
        """在长连接上执行命令；连接失效时自动重连一次"""
        with self._lock:
            if not self._client:
                self.connect()
            if not self._client:
                raise ConnectionError('SSH 未连接')
            result = {}
            if not self._exec_once(cmd, timeout, result):
                raise ConnectionError(f'SSH 执行超时（{timeout}s）: {cmd[:40]}')
            if 'exc' not in result:
                return result['out'], result['err']
            # 连接已失效：清理 + 重连一次再试（RLock 可重入，不会自锁）
            self.close_locked()
            if not self.connect():
                raise result['exc']
            result = {}
            if not self._exec_once(cmd, timeout, result):
                raise ConnectionError(f'SSH 重连后执行超时（{timeout}s）: {cmd[:40]}')
            if 'exc' in result:
                raise result['exc']
            return result['out'], result['err']

    def is_connected(self):
        return self.status == 'connected'

# ---------- 状态监视 ----------
class XDNStatus:
    """实时监视 XDN: 长连接状态 + ComfyUI 8000 状态"""

    def __init__(self):
        self.ssh = XDNConnection()
        # [2026-10-26 双系统] XDB(Debian) 的 SSH 长连接：系统切到 XDB 时硬件/资源从这里采集
        self.ssh_xdb = XDNConnection(config.XDB_HOST, config.XDB_USER, config.XDB_PASS, config.XDB_PORT)
        self._lock = threading.Lock()
        self.state = {
            'ssh': 'disconnected',
            'comfyui': False,      # ComfyUI 8000 是否通
            'gpu': None,           # nvidia-smi 摘要
            'cpu': None,
            'memory': None,
            'os': None,
            'hostname': None,
            'uptime': None,
            'sysname': None,       # 当前启动的系统：'XDN'(Win11) / 'XDB'(Debian) / None(离线)
            'last_check': 0,
        }
        self._hw_sys = None           # 硬件信息是从哪个系统采的（切系统后要重采）
        self._active_sys_last = None  # 最近一次确认在跑的系统
        self._stop = False
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True
        if self.ssh:
            self.ssh.close()

    def _monitor_loop(self):
        """常驻监视：尝试保持 SSH 长连接 + 查 ComfyUI。
        ⚠️ SSH 操作一律放在锁外：XDN 关机时 connect 要等满 15s、nvidia-smi 8s，
        若在 status._lock 内执行会阻塞 /status 等所有读 state 的请求（页面刷新卡死）"""
        while not self._stop:
            try:
                # 1. 先查 ComfyUI（不依赖 SSH；config.COMFY_URL 会自动跟随当前后端）
                #    ⚠️ 必须排在 SSH 之前：XDN 系统没启动时 connect() 要卡满超时，
                #    排在后面会让 comfyui 状态长时间不刷新（明明后端活着却显示 offline）
                comfy_ok = self._check_comfyui()
                with self._lock:
                    self.state['comfyui'] = comfy_ok
                    self.state['last_check'] = time.time()

                # 2. 按当前活的后端选 SSH 目标（[2026-10-26 双系统] 后端活 = 对应系统在跑；
                #    后端不通时沿用上次结论，避免机器忙时误判）
                active = self._active_sys() if comfy_ok else self._active_sys_last
                conn = None
                if active:
                    conn = self.ssh if active == 'xdn' else self.ssh_xdb
                    self._active_sys_last = active

                gpu = None
                if conn is not None:
                    if not conn.is_connected():
                        conn.connect()
                    if conn.is_connected():
                        try:
                            gpu = self._gpu_name_line(conn, active)
                        except Exception:
                            pass
                        # 一次性采集硬件信息（切换系统后重采；失败只试一轮，避免关机时每轮重试拖慢）
                        if self._hw_sys != active:
                            try:
                                self._collect_hardware(conn, active)
                            except Exception as e:
                                print(f'[hw] 采集失败({active}): {e}', flush=True)
                with self._lock:  # 锁内只做快速赋值
                    self.state['ssh'] = conn.status if conn else 'disconnected'
                    self.state['sysname'] = active
                    if gpu:
                        self.state['gpu'] = gpu
            except Exception as e:
                with self._lock:
                    self.state['ssh'] = 'error'
            time.sleep(10)  # 每 10 秒监视一次（长连接保持，不是频繁建连）

    def _active_sys(self):
        """当前活着的后端对应哪个系统（同一台物理机双系统，后端活 = 那个系统在跑）"""
        try:
            url = config.current_comfy_url() or ''
        except Exception:
            return None
        if not url:
            return None
        if config.XDB_HOST in url:
            return 'xdb'
        return 'xdn'

    def _gpu_name_line(self, conn, active):
        """GPU 摘要行（name, used, total csv 格式）；前端 split(',')[0] 取型号。
        [2026-10-26] XDB 的 nvidia-smi 包是空壳（transitional dummy 无二进制），走 venv291 的 pynvml"""
        if active == 'xdb':
            out, _ = conn.exec(_XDB_GPU_PY, timeout=15)
            name, _u, _t, used, total = out.strip().split('|')[:5]
            return '%s, %d, %d' % (name, float(used), float(total))
        out, _ = conn.exec('nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader', timeout=8)
        return out.strip()

    def _gpu_stats(self, conn, active):
        """GPU 温度/利用率/显存 csv 行（temp,util,used,total，同 nvidia-smi nounits 顺序）"""
        if active == 'xdb':
            out, _ = conn.exec(_XDB_GPU_PY, timeout=15)
            _name, u, t, used, total = out.strip().split('|')[:5]
            return '%.0f,%.0f,%.0f,%.0f' % (float(t), float(u), float(used), float(total))
        out, _ = conn.exec(
            'nvidia-smi --query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits',
            timeout=15)
        return out.strip()

    def _check_comfyui(self):
        try:
            r = requests.get(f'{config.COMFY_URL}/system_stats', timeout=5)
            return r.status_code == 200
        except Exception:
            return False

    def _collect_hardware(self, conn, sysname):
        """一次性采集当前系统的硬件信息（SSH）。XDN=PowerShell，XDB=Linux 命令"""
        if sysname == 'xdn':
            cmds = {
                'cpu': 'powershell -NoProfile -Command "(Get-CimInstance Win32_Processor).Name"',
                'memory': 'powershell -NoProfile -Command "[Math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory/1GB,1)"',
                'os': 'powershell -NoProfile -Command "(Get-CimInstance Win32_OperatingSystem).Caption"',
                'hostname': 'powershell -NoProfile -Command "$env:COMPUTERNAME"',
                'boottime': 'powershell -NoProfile -Command "$t=(Get-Date)-((Get-CimInstance Win32_OperatingSystem).LastBootUpTime).ToLocalTime(); $t.TotalSeconds"',
            }
        else:
            cmds = {
                'cpu': "grep -m1 'model name' /proc/cpuinfo | cut -d: -f2 | sed 's/^ *//'",
                'memory': "awk '/MemTotal/{printf \"%.1f\", $2/1048576}' /proc/meminfo",
                'os': '. /etc/os-release && echo "$PRETTY_NAME"',
                'hostname': 'hostname',
                'boottime': "awk '{print $1}' /proc/uptime",
            }
        for key, cmd in cmds.items():
            try:
                out, _ = conn.exec(cmd, timeout=10)
                val = out.strip().split('\n')[0].strip()
                if val:
                    self.state[key] = val
            except Exception:
                pass
        self._hw_sys = sysname
        print(f"[hw] 硬件信息({sysname}): cpu={self.state['cpu']} mem={self.state['memory']}G os={self.state['os']}", flush=True)

    def refresh_boottime(self):
        """重新采集 XDN 系统开机时长（uptime 秒）[2026-08-15 修：XDN 重启后旧 boottime 不刷新导致开机时间显示错误]"""
        try:
            out, _ = self.ssh.exec(
                'powershell -NoProfile -Command "$t=(Get-Date)-((Get-CimInstance Win32_OperatingSystem).LastBootUpTime).ToLocalTime(); $t.TotalSeconds"',
                timeout=10)
            val = out.strip().split('\n')[0].strip()
            if val:
                with self._lock:
                    self.state['boottime'] = val
        except Exception:
            pass

    def get_state(self):
        with self._lock:
            return dict(self.state)

    def get_resources(self):
        """实时采集当前系统资源：CPU/内存/GPU温度/显存。30 秒内复用上次结果（避免高频 SSH 拖慢）
        [2026-10-26 双系统] XDN=PowerShell，XDB=vmstat/free（procps 是 Debian 必装）"""
        now = time.time()
        if getattr(self, '_res_cache', None) and now - self._res_cache_ts < 10:
            return self._res_cache
        res = {'cpu': None, 'memory': None, 'gpu_temp': None, 'gpu_util': None,
               'gpu_mem_used': None, 'gpu_mem_total': None, 'ok': False}
        active = self._active_sys_last or self._active_sys() or 'xdn'
        conn = self.ssh if active == 'xdn' else self.ssh_xdb
        try:
            # CPU + 内存（一条命令；exec 内部自动重连）
            if active == 'xdb':
                # vmstat 1 2 第二行 = 1 秒采样后的真实 CPU 使用率（$15=idle）；
                # 内存用 /proc/meminfo（XDB 的 free 是中文 locale，'/Mem:/' 匹配不上表头）
                out, _ = conn.exec(
                    "vmstat 1 2 | tail -1 | awk '{printf \"%.1f\", 100-$15}'; echo -n '|'; "
                    "awk '/MemTotal/{t=$2}/MemAvailable/{a=$2}END{printf \"%.1f\", (t-a)/t*100}' /proc/meminfo", timeout=25)
            else:
                out, _ = conn.exec(
                'powershell -NoProfile -Command "$p=Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter '
                '\'Name=\\\"_Total\\\"\'; $os=Get-CimInstance Win32_OperatingSystem; '
                'Write-Output ($p.PercentProcessorTime.ToString()+\'|\'+'
                '[Math]::Round((1-$os.FreePhysicalMemory/$os.TotalVisibleMemorySize)*100,1).ToString())"', timeout=15)
            parts = out.strip().split('|')
            if len(parts) >= 2:
                res['cpu'] = float(parts[0])
                res['memory'] = float(parts[1])
            # GPU 温度/利用率/显存
            out2 = self._gpu_stats(conn, active)
            g = out2.strip().split(',')
            if len(g) >= 4:
                res['gpu_temp'] = float(g[0].strip())
                res['gpu_util'] = float(g[1].strip())
                res['gpu_mem_used'] = float(g[2].strip())
                res['gpu_mem_total'] = float(g[3].strip())
            res['ok'] = True
        except Exception as e:
            res['error'] = str(e)
        self._res_cache = res
        self._res_cache_ts = now
        return res

    def free_memory(self):
        """调 ComfyUI /free 释放显存与内存（unload_models + free_memory）"""
        try:
            req = urllib.request.Request(f'{config.COMFY_URL}/free',
                data=json.dumps({'unload_models': True, 'free_memory': True}).encode('utf-8'),
                headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=30) as r:
                return {'ok': True, 'status': r.status}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def interrupt(self):
        """中断 XDN ComfyUI 当前执行的任务"""
        try:
            req = urllib.request.Request(f'{config.COMFY_URL}/interrupt', method='POST', data=b'')
            with urllib.request.urlopen(req, timeout=10) as r:
                return {'ok': True, 'status': r.status}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def restart_comfyui(self):
        """重启当前系统的 comfyui 服务（XDN=nssm restart，XDB=systemctl）"""
        active = self._active_sys_last or self._active_sys() or 'xdn'
        try:
            if active == 'xdb':
                conn = self.ssh_xdb
                if not conn.is_connected():
                    conn.connect()
                out, err = conn.exec(
                    f"echo {config.XDB_PASS} | sudo -S systemctl restart comfyui", timeout=40)
            else:
                if not self.ssh.is_connected():
                    self.ssh.connect()
                out, err = self.ssh.exec('nssm restart comfyui', timeout=40)
            return {'ok': True, 'output': (out + err)[:300]}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

# ---------- 生图/生视频（ComfyUI API）----------
class ComfyUIGenerator:
    """调用 XDN ComfyUI 生图/生视频"""

    @property
    def base(self):
        """当前后端地址 —— 不缓存快照，实时跟随 config.COMFY_URL。
        双系统切换后即使不重启 8090，提交与轮询也会一起走新后端。"""
        return config.COMFY_URL

    def __init__(self, status):
        self.status = status
        self.last_seed = None  # [2026-10-26] 最近一次生图/生视频实际用的种子，供上层回显复现
        self._progress = {'value': 0, 'max': 0, 'ts': 0, 'pid': None}  # WS 真实进度
        self._cur_pid = None  # 当前任务 prompt_id（提交时设置）
        self._ws_thread = threading.Thread(target=self._ws_listen, daemon=True)
        self._ws_thread.start()

    def set_current_pid(self, pid):
        """提交任务后记录 prompt_id，进度只匹配该任务"""
        self._cur_pid = pid

    def get_progress(self):
        """返回当前任务真实进度（WS 推送）：{value, max, pct}；无任务/非当前任务时 pct=0"""
        import time as _t
        if _t.time() - self._progress.get('ts', 0) > 30:
            return {'value': 0, 'max': 0, 'pct': 0}
        if self._progress.get('pid') != self._cur_pid:
            return {'value': 0, 'max': 0, 'pct': 0}  # 进度属于其他任务
        v = self._progress.get('value', 0)
        m = self._progress.get('max', 0)
        pct = round(v / m * 100) if m > 0 else 0
        return {'value': v, 'max': m, 'pct': pct}

    def _ws_listen(self):
        try:
            import websocket
        except Exception:
            return
        import time as _t
        backoff = 2
        while True:
            if self._cur_pid is None:
                backoff = 2
                _t.sleep(3)
                continue
            try:
                import urllib.parse
                ws = websocket.create_connection(
                    config.COMFY_URL.replace('http', 'ws') + '/ws?clientId=comfysvc-progress',
                    timeout=10)
                backoff = 2
                while True:
                    msg = ws.recv()
                    if not msg:
                        continue
                    try:
                        data = json.loads(msg)
                        if data.get('type') == 'progress':
                            d = data.get('data', {})
                            self._progress = {'value': d.get('value', 0), 'max': d.get('max', 0),
                                              'ts': _t.time(), 'pid': d.get('prompt_id')}
                    except Exception:
                        pass
            except Exception:
                _t.sleep(backoff)
                backoff = min(backoff * 2, 60)

    def _post(self, path, data):
        req = urllib.request.Request(f'{self.base}{path}',
                                     data=json.dumps(data).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode('utf-8'))

    def _get(self, path):
        with urllib.request.urlopen(f'{self.base}{path}', timeout=30) as r:
            return json.loads(r.read().decode('utf-8'))

    def get_queue(self):
        """返回 XDN ComfyUI 队列状态（running 数 + pending 提示词摘要）"""
        try:
            q = self._get('/queue')
            running = q.get('queue_running', [])
            pending = q.get('queue_pending', [])
            texts = []
            for item in running + pending:
                if len(item) > 2:
                    t = self._extract_prompt_text(item[2])
                    if t:
                        texts.append(t[:40])
            return {'running': len(running), 'pending': len(pending), 'prompts': texts}
        except Exception as e:
            return {'running': -1, 'pending': -1, 'error': str(e)}

    @staticmethod
    def _extract_prompt_text(node):
        """从 prompt 节点里提取提示词文本（尽力而为）"""
        out = []
        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in ('text',) and isinstance(v, str):
                        out.append(v)
                    else:
                        walk(v)
            elif isinstance(o, list):
                for x in o:
                    walk(x)
        walk(node)
        return out[0] if out else ''

    def wait_output(self, pid, kind='images', timeout=1800):
        start = time.time()
        while time.time() - start < timeout:
            try:
                h = self._get(f'/history/{pid}')
            except Exception:
                time.sleep(5); continue
            if pid in h:
                st = h[pid].get('status', {}).get('status_str')
                if st == 'success':
                    # [2026-08-20] 视频输出在 history 的 'gifs' 键下（VHS_VideoCombine），
                    # 图片在 'images'；统一扫描多键取第一个产物
                    # [2026-10-27] 优先取 type=output 的落盘产物：模板里 PreviewImage 只写 temp，
                    # 节点 id 又往往小于 SaveImage，直接取第一个会记录成 ComfyUI_temp_*.png
                    first = None
                    for nid, o in h[pid].get('outputs', {}).items():
                        for k in ('images', 'gifs', 'video'):
                            for item in o.get(k, []):
                                if isinstance(item, dict) and 'filename' in item:
                                    if (item.get('type') or 'output') == 'output':
                                        return item
                                    if first is None:
                                        first = item
                    return first
                elif st == 'error':
                    for m in h[pid].get('status', {}).get('messages', []):
                        print('H3 执行错误:', m, flush=True)
                    raise RuntimeError('ComfyUI 执行失败')
            time.sleep(5)
        raise TimeoutError('等待输出超时')

    def gen_image(self, prompt, w=1024, h=1536, seed=None, lora=None, lora_strength=1.0, prefix=None):
        """Z-Image 文生图，返回输出文件名。seed=None 时随机（避免 ComfyUI 缓存秒回）"""
        import random
        if seed is None:
            seed = random.randint(0, 2**31 - 1)
        if not prefix:
            prefix = _prod_prefix('zimage', 't2i')
        payload = {
            "2": {"class_type": "UNETLoader", "inputs": {"unet_name": "z_image\\z_image_turbo_bf16.safetensors", "weight_dtype": "default"}},
            "13": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen_3_4b.safetensors", "type": "lumina2"}},
            "3": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["13", 0], "text": prompt}},
            "5": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["3", 0]}},
            "16": {"class_type": "EmptyLatentImage", "inputs": {"width": w, "height": h, "batch_size": 1}},
            "1": {"class_type": "KSampler", "inputs": {"model": ["2", 0], "positive": ["3", 0], "negative": ["5", 0], "latent_image": ["16", 0], "seed": seed, "steps": 8, "cfg": 1, "sampler_name": "euler_ancestral", "scheduler": "FlowMatchEulerDiscreteScheduler", "denoise": 1}},
            "8": {"class_type": "VAELoader", "inputs": {"vae_name": "UltraFluxVAE.safetensors"}},
            "7": {"class_type": "VAEDecode", "inputs": {"samples": ["1", 0], "vae": ["8", 0]}},
            "12": {"class_type": "SaveImage", "inputs": {"images": ["7", 0], "filename_prefix": prefix}},
        }
        # 若指定 LoRA：Z-Image 必须用 NunchakuZImageTurboLoraStackV4（通用 LoraLoaderModelOnly 对 DiT 不生效）
        # 若指定 LoRA：官方 Z-Image 工作流用 LoraLoaderModelOnly（Z-image\xxx.safetensors + 强度）
        if lora:
            payload = {
                "2": payload["2"],
                "14": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["2", 0], "lora_name": lora, "strength_model": lora_strength}},
                "13": payload["13"], "3": payload["3"], "5": payload["5"], "16": payload["16"],
                "1": {**payload["1"], "model": ["14", 0]},
                "8": payload["8"], "7": payload["7"], "12": payload["12"],
            }
        res = self._post('/prompt', {"prompt": payload, "client_id": "comfysvc-img"})
        pid = res['prompt_id']
        img = self.wait_output(pid, 'images')
        return img

    def gen_video(self, prompt, first_image_remote=None, last_image_remote=None, duration_s=7, aspect='9:16', seed=None):
        """H3 视频生成，支持三种模式：
        - 文生视频：first_image_remote=None, last_image_remote=None（纯提示词）
        - 图生视频：只传 first_image_remote
        - 首尾帧：first_image_remote + last_image_remote 都传
        seed：None 时随机（否则同一 prompt 重复提交会命中 ComfyUI 缓存，0.1 秒拿回上一次的 mp4）；
              显式给值则钉死该值，用于复现同一条片子。
        返回输出视频文件名"""
        import random
        if seed is None:
            seed = random.randint(1, 2 ** 31 - 1)
        seed = int(seed)
        self.last_seed = seed
        _mode = 'fl2v' if (first_image_remote and last_image_remote) else ('i2v' if first_image_remote else 't2v')
        prefix = _prod_prefix('h3', _mode)
        asp_map = {'16:9': (960, 544), '9:16': (544, 960), '1:1': (960, 960)}
        w, h = asp_map.get(aspect, (544, 960))
        # length 帧数 @24fps 对齐 17k+5
        length = max(5, round(duration_s * 24))
        length = length + (5 - (length % 17)) % 17
        payload = {
            "129": {"class_type": "UNETLoader", "inputs": {"unet_name": _mdl_path("MINIMAX-H3/minimax_h3_fl2va_pruned_int8_convrot.safetensors"), "weight_dtype": "default"}},
            "196": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["129", 0], "lora_name": "minimax_h3_fl2v_lightx2v_turbo_4step_v0.1_comfy.safetensors", "strength_model": 0.75}},
            "181": {"class_type": "PathchSageAttentionKJ", "inputs": {"model": ["196", 0], "sage_attention": "disabled"}},
            "136": {"class_type": "TESpeedMiniMaxH3", "inputs": {"model": ["181", 0], "processing_control_value": 0.085, "processing_percent_1": 0.1, "processing_percent_2": 0.9, "mcs": 2, "device": "auto", "mode": "4-step LoRA"}},
            "130": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors", "type": "minimax"}},
            "121": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_video_vae_fp16.safetensors"}},
            "122": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}},
            "233": {"class_type": "CR Text", "inputs": {"text": prompt}},
            "131": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed, "noise_mode": "cpu"}},
            "128": {"class_type": "BasicGuider", "inputs": {"model": ["136", 0], "conditioning": ["133", 0]}},
            "125": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "res_multistep"}},
            "126": {"class_type": "BasicScheduler", "inputs": {"model": ["136", 0], "scheduler": "simple", "steps": 8, "denoise": 1}},
            "127": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["131", 0], "guider": ["128", 0], "sampler": ["125", 0], "sigmas": ["126", 0], "latent_image": ["133", 1]}},
            "124": {"class_type": "VAEDecode", "inputs": {"samples": ["127", 0], "vae": ["121", 0]}},
            "123": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["127", 0], "vae": ["122", 0]}},
            "132": {"class_type": "CreateVideo", "inputs": {"images": ["124", 0], "audio": ["123", 0], "fps": 24, "bit_depth": 8}},
            "161": {"class_type": "SaveVideo", "inputs": {"video": ["132", 0], "filename_prefix": prefix, "format": "auto", "codec": "auto"}},
        }
        # 首帧/尾帧可选：MiniMaxH3ImageToVideo 的 first_frame/last_frame 是 optional IMAGE
        mm_inputs = {
            "clip": ["130", 0], "vae": ["121", 0],
            "prompt": ["233", 0], "width": w, "height": h, "length": length,
        }
        if first_image_remote:
            payload["114"] = {"class_type": "LoadImage", "inputs": {"image": first_image_remote}}
            payload["119"] = {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["114", 0], "upscale_method": "lanczos", "megapixels": 1, "width": 32, "resolution_steps": 1}}
            mm_inputs["first_frame"] = ["119", 0]
        if last_image_remote:
            payload["114b"] = {"class_type": "LoadImage", "inputs": {"image": last_image_remote}}
            payload["119b"] = {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["114b", 0], "upscale_method": "lanczos", "megapixels": 1, "width": 32, "resolution_steps": 1}}
            mm_inputs["last_frame"] = ["119b", 0]
        payload["133"] = {"class_type": "MiniMaxH3ImageToVideo", "inputs": mm_inputs}
        res = self._post('/prompt', {"prompt": payload, "client_id": "comfysvc-vid"})
        pid = res['prompt_id']
        # VideoHelperSuite SaveVideo 把 mp4 输出在 'images' 键下（animated 只是 [true] 标志）
        v = self.wait_output(pid, 'images')
        return v

    def gen_video_ref2v(self, prompt, ref_images_remote, duration_s=7, aspect='9:16', seed=None,
                        postprocess=True):
        """H3 Ref2VA 参考复刻——完整质量链，与 XDN 工作流库
        视频/minimax_h3（多张关键帧参考复刻）.json 同构（不是 TE-H3 那种直出简版）：
        - 最多 9 张 ref_image_0..8（AD_MiniMax_Ref2V，ref_image_size=max）当 <Picture N> 角色/三视图参考
        - 画布尺寸跟随第一张参考图（LoadImage→ImageScaleToTotalPixels 0.5MP→GetImageSize），
          aspect 参数在参考模式下忽略（工作流本就不锁死画幅）
        - 后处理链：FL_RIFE rife49 2x 插帧(24→48fps) → ImageScaleBy lanczos ×2 → FastFilmGrain(0.015/0.25/1)
          → VHS_VideoCombine h264-mp4/yuv420p/crf19/48fps；链间 easy 清缓存节点是显存管理，禁删
          **postprocess=False 时整条链跳过**，VAEDecode 直连 VHS_VideoCombine @24fps 原尺寸（AI 出素材用）
        - 模型栈与首尾帧共用（fl2va int8 + turbo 4step LoRA@0.75 + TESpeed + 8 步）
        🔴 手工组图、不走 template_engine：其提示词注入只认类名含 'MiniMaxH3' 的节点，
        AD_MiniMax_Ref2V 不含该串，走模板路线提示词会静默为空（2026-09-23 白烧 75 分钟换来的教训）。
        返回输出视频文件名。"""
        if not ref_images_remote:
            raise ValueError('ref2v 至少需要一张参考图')
        import random
        if seed is None:
            seed = random.randint(1, 2 ** 31 - 1)
        seed = int(seed)
        self.last_seed = seed
        length = max(5, round(duration_s * 24))
        length = length + (5 - (length % 17)) % 17
        payload = {
            "129": {"class_type": "UNETLoader", "inputs": {"unet_name": _mdl_path("MINIMAX-H3/minimax_h3_fl2va_pruned_int8_convrot.safetensors"), "weight_dtype": "default"}},
            "196": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["129", 0], "lora_name": "minimax_h3_fl2v_lightx2v_turbo_4step_v0.1_comfy.safetensors", "strength_model": 0.75}},
            "181": {"class_type": "PathchSageAttentionKJ", "inputs": {"model": ["196", 0], "sage_attention": "disabled"}},
            "136": {"class_type": "TESpeedMiniMaxH3", "inputs": {"model": ["181", 0], "processing_control_value": 0.085, "processing_percent_1": 0.1, "processing_percent_2": 0.9, "mcs": 2, "device": "auto", "mode": "4-step LoRA"}},
            "130": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors", "type": "minimax"}},
            "121": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_video_vae_fp16.safetensors"}},
            "122": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}},
            "233": {"class_type": "CR Text", "inputs": {"text": prompt}},
            # 🔴 noise_mode=randomize（GPU 噪声）：照抄 XDN 参考复刻工作流。cpu 噪声与
            #   AD_MiniMax_Ref2V 的 CUDA latent 在 TESpeed cache 路径上撞设备（2026-10-04 实测）
            "131": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed, "noise_mode": "randomize"}},
            "128": {"class_type": "BasicGuider", "inputs": {"model": ["136", 0], "conditioning": ["133", 0]}},
            "125": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "res_multistep"}},
            "126": {"class_type": "BasicScheduler", "inputs": {"model": ["136", 0], "scheduler": "simple", "steps": 8, "denoise": 1}},
            "127": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["131", 0], "guider": ["128", 0], "sampler": ["125", 0], "sigmas": ["126", 0], "latent_image": ["133", 1]}},
            "124": {"class_type": "VAEDecode", "inputs": {"samples": ["127", 0], "vae": ["121", 0]}},
            "123": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["127", 0], "vae": ["122", 0]}},
            # 画布尺寸跟随第一张参考图（同 XDN 工作流 114→556→557→119→120→133 接线）。
            # 🔴 556/557 这对清缓存节点在采样前跑，专治 TESpeed _MiniMaxH3Cache 跨任务脏缓存
            # （分辨率变了不撞 cache 会直接 device mismatch execution_error，2026-10-04 实测）——禁删
            "114": {"class_type": "LoadImage", "inputs": {"image": ref_images_remote[0]}},
            "556": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["114", 0]}},
            "557": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["556", 0]}},
            "119": {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["557", 0], "upscale_method": "lanczos", "megapixels": 0.5, "resolution_steps": 32}},
            "120": {"class_type": "GetImageSize", "inputs": {"image": ["119", 0]}},
            # 完整后处理链（照抄 XDN 参考复刻工作流，含清缓存节点）
        }
        # [2026-10-27 老大令] postprocess=False = 干净通道：不插帧、不放大、不加颗粒。
        # 理由：AI 出的片后期还要二次加工，脏了没法回退；插帧放大颗粒是老大自己给成片加的，
        # 不该塞进 AI 的原始素材。干净通道直出 VAEDecode → 24fps 原尺寸。
        if postprocess:
            payload.update({
                "558": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["124", 0]}},
                "559": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["558", 0]}},
                "565": {"class_type": "FL_RIFE", "inputs": {"images": ["559", 0], "ckpt_name": "rife49", "multiplier": 2, "ensemble": True}},
                "560": {"class_type": "RebatchImages", "inputs": {"images": ["565", 0], "batch_size": 64}},
                "564": {"class_type": "ImageScaleBy", "inputs": {"image": ["560", 0], "upscale_method": "lanczos", "scale_by": 2.0}},
                "566": {"class_type": "FastFilmGrain", "inputs": {"images": ["564", 0], "grain_intensity": 0.015, "saturation_mix": 0.25, "batch_size": 1}},
                "573": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["566", 0]}},
                "572": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["573", 0]}},
                "562": {"class_type": "VHS_GetImageCount", "inputs": {"images": ["565", 0]}},
                "561": {"class_type": "RebatchImages", "inputs": {"images": ["572", 0], "batch_size": ["562", 0]}},
                "574": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["561", 0]}},
                "575": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["574", 0]}},
                "547": {"class_type": "VHS_VideoCombine", "inputs": {"images": ["575", 0], "audio": ["123", 0], "frame_rate": 48, "loop_count": 0, "filename_prefix": _prod_prefix('h3', 'ref2v'), "format": "video/h264-mp4", "pix_fmt": "yuv420p", "crf": 19, "save_metadata": False, "trim_to_audio": False, "pingpong": False, "save_output": True}},
            })
        else:
            payload["547"] = {"class_type": "VHS_VideoCombine", "inputs": {"images": ["124", 0], "audio": ["123", 0], "frame_rate": 24, "loop_count": 0, "filename_prefix": _prod_prefix('h3', 'ref2v'), "format": "video/h264-mp4", "pix_fmt": "yuv420p", "crf": 19, "save_metadata": False, "trim_to_audio": False, "pingpong": False, "save_output": True}}
        ref_inputs = {
            "clip": ["130", 0], "vae": ["121", 0], "audio_vae": ["122", 0],
            "prompt": ["233", 0], "width": ["120", 0], "height": ["120", 1],
            "length": length, "ref_image_size": "max",
            "ref_image_0": ["114", 0],
        }
        for i, name in enumerate(ref_images_remote[1:9], start=1):
            nid = str(200 + i)
            payload[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
            ref_inputs["ref_image_%d" % i] = [nid, 0]
        payload["133"] = {"class_type": "AD_MiniMax_Ref2V", "inputs": ref_inputs}
        res = self._post('/prompt', {"prompt": payload, "client_id": "comfysvc-vid"})
        pid = res['prompt_id']
        v = self.wait_output(pid, 'gifs')
        return v
