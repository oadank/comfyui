# xdn_client.py - XDN 长连接 + 状态监视 + 生图/生视频
import threading
import time
import socket
import json
import os
import re
import subprocess
import shutil
import urllib.request
import urllib.error
import urllib.parse

import paramiko
import requests

import config

# 提示词里的参考图占位符 {{ref N}}（Toonflow 画布/8090 生图链路都用这个写法）
_RE_REF = re.compile(r'\{\{\s*ref\s*(\d+)\s*\}\}', re.I)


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


# [2026-11-02] 提交前统一兜模型名分隔符。
# 起因：gen_video / gen_video_ref2v 里 6 处 lora_name 是硬编码 'MiniMax-H3/xxx.safetensors'，
# 只有 UNETLoader 套了 _mdl_path，导致切到 XDN(Windows) 后所有视频/参考复刻全 400
# （node_errors 196 value_not_in_list，报的是 'MiniMax-H3/' 不在 ['MiniMax-H3\\'] 里）。
_MODEL_NAME_KEYS = ('lora_name', 'unet_name', 'vae_name', 'clip_name', 'ckpt_name')


def _fix_model_paths(payload):
    """把 payload 中所有模型名按后端 OS 转分隔符，返回同一对象（原地改）。"""
    if not isinstance(payload, dict):
        return payload
    for node in payload.values():
        if not isinstance(node, dict):
            continue
        ins = node.get('inputs')
        if not isinstance(ins, dict):
            continue
        for k in _MODEL_NAME_KEYS:
            v = ins.get(k)
            if isinstance(v, str) and '/' in v:
                ins[k] = _mdl_path(v)
    return payload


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

    # [2026-11-07] 按 prompt_id 精确取消。原来只有无差别 /interrupt，
    # Toonflow 那边不敢调（会把别人的生成一起打掉），于是「停止生成」只断本地等待、
    # ComfyUI 继续烧卡。这里把队列读出来，排队的精确删、正在跑的才 interrupt。
    def queue_ids(self):
        """返回 (running_ids, pending_ids)；取不到返回 (None, None)"""
        try:
            q = self._get('/queue')
            running = [str(item[1]) for item in (q.get('queue_running') or []) if len(item) > 1]
            pending = [str(item[1]) for item in (q.get('queue_pending') or []) if len(item) > 1]
            return running, pending
        except Exception:
            return None, None

    def queue_delete(self, prompt_ids):
        """从 ComfyUI 待执行队列里删掉指定 prompt_id（不影响正在执行的）"""
        try:
            body = json.dumps({'delete': list(prompt_ids)}).encode('utf-8')
            req = urllib.request.Request(f'{config.COMFY_URL}/queue', data=body,
                                         headers={'Content-Type': 'application/json'})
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
# ============ H3 Dials 滑块（2026-11-23） ============
# 用法：gen_video(..., dials=[{"name": "h3_motion", "strength": 2.0}])
# dial 文件在 XDB 的 models/loras/dials/*.safetensors（ComfyUI-Dials 节点包提供）。
# 强度语义：0 = 不生效（不进图）；负推向 A 端（motion -2 ≈ 近乎定格），正推向 B 端（motion +2 ≈ 2.7 倍动作量）。


def normalize_dials(dials):
    """归一成 [(dial 相对路径, 强度 float)]。
    接受 [{"name"/"dial":..., "strength"/"value":...}] 或 [["h3_motion", 2.0]] 或 ["h3_motion"]。"""
    out = []
    for it in (dials or []):
        if isinstance(it, str):
            nm, st = it, 1.0
        elif isinstance(it, dict):
            nm = it.get("name") or it.get("dial") or it.get("file") or ""
            st = it.get("strength", it.get("value", it.get("v", 1.0)))
        elif isinstance(it, (list, tuple)) and it:
            nm = it[0]
            st = it[1] if len(it) > 1 else 1.0
        else:
            continue
        nm = str(nm or "").strip()
        if not nm:
            continue
        if not nm.startswith("dials/"):
            nm = "dials/" + nm
        if not nm.endswith(".safetensors"):
            nm += ".safetensors"
        try:
            st = float(st)
        except (TypeError, ValueError):
            st = 1.0
        if abs(st) < 1e-6:
            continue
        out.append((nm, st))
    return out[:8]


def _inject_dials(payload, guider_key, dials):
    """在 model 链末端串上 Dials 节点，把 guider 的 model 指向链尾。返回实际生效列表。"""
    pairs = normalize_dials(dials)
    if not pairs:
        return []
    try:
        src_id = payload[guider_key]["inputs"]["model"][0]
    except Exception:
        return []
    nid = 4100
    for nm, st in pairs:
        while str(nid) in payload or str(nid + 1) in payload:
            nid += 2
        lid, aid = str(nid), str(nid + 1)
        payload[lid] = {"class_type": "DialsLoadDial", "inputs": {"dial_name": nm}}
        payload[aid] = {"class_type": "DialsApplyDial",
                        "inputs": {"strength": st, "model": [src_id, 0], "dial": [lid, 0]}}
        src_id = aid
        nid += 2
    payload[guider_key]["inputs"]["model"] = [src_id, 0]
    return pairs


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

    def estimate_wait_seconds(self, per_task_s=None, max_s=10800, duration_s=None):
        """按当前队列估算本任务的等待上限：running+pending 队列长度 × 单任务耗时。

        🔴 2026-11-11 二次修（老大令「别按 7 分钟找，按超时找」）：
        原来 per_task_s 写死 **420 秒（7 分钟）**。实测「1 个任务在跑」时
        n=1 → 上限 420 秒；而 15 秒的 H3 片段实际要 **543 秒**（09:03），
        于是必然超时：18:14 提交 → 18:21 判「等待输出超时」→ 18:23 片子才出来，
        白烧一趟还算成失败。**根因是这条 420 把一个正常任务算了 7 分钟。**
        改法：给了 duration_s 就按 H3 实测速率折算 —— 约 36 秒生成 1 秒视频，
        再留 1.6 倍余量（duration×45 + 180）。图片任务不传 duration_s，仍用 420 兜底。
        max_s 从 2 小时提到 3 小时：队列排十几条时别被上限截断。
        """
        if per_task_s is None:
            if duration_s:
                try:
                    per_task_s = max(420, int(float(duration_s) * 45) + 180)
                except Exception:
                    per_task_s = 420
            else:
                per_task_s = 420
        try:
            q = self.get_queue()
            n = int(q.get('running', 0)) + int(q.get('pending', 0))
        except Exception:
            n = 1
        if n < 1:
            n = 1
        return min(n * per_task_s, max_s)

    def wait_output(self, pid, kind='images', timeout=None, duration_s=None):
        # [2026-11-11 老大令] 等待输出超时不再写死：提交时按「队列长度 × 单任务耗时」动态算。
        # 排队 16 个 × 6 分钟 = 96 分钟，之前写死 1800s（30 分钟）必然超时——任务本身没坏，
        # 是账没算。timeout=None → 自动按当前队列折算；显式传了就用显式值。
        # 🔴 duration_s 必须透传：不给它就只能退回 420 秒的旧账，15 秒段必超时。
        if timeout is None:
            timeout = self.estimate_wait_seconds(duration_s=duration_s)
        start = time.time()
        miss = 0          # [2026-11-12 老大令] 去掉总时长上限：超时=任务真丢，不是分钟数到了。
        while True:       # 只有「连续查不到这个 prompt_id 且队列里也没有它」才判真丢。
            try:
                h = self._get(f'/history/{pid}')
            except Exception:
                time.sleep(5); continue
            if pid in h:
                miss = 0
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
            else:
                miss += 1
                # [2026-11-12 老大令] 真丢判据：history 里没有，且 ComfyUI 队列
                # （running+pending）里确实没有这个 pid，连续 6 次（30 秒）才判真丢。
                # 队列接口拿不到明细（-1/异常）时退化为继续等，不误杀。
                if miss >= 6:
                    inq = True
                    try:
                        raw = self._get('/queue')
                        qr = [str(it[1]) for it in (raw.get('queue_running') or []) if len(it) > 1]
                        qd = [str(it[1]) for it in (raw.get('queue_pending') or []) if len(it) > 1]
                        inq = pid in qr or pid in qd
                    except Exception:
                        inq = True
                    if not inq:
                        raise RuntimeError(f'任务 {pid[:8]} 已不在执行历史也不在 ComfyUI 队列里，被后端丢弃（本任务共等了 {int(time.time()-start)} 秒）')
                    miss = 0
            time.sleep(5)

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
        _fix_model_paths(payload)
        res = self._post('/prompt', {"prompt": payload, "client_id": "comfysvc-img"})
        pid = res['prompt_id']
        # [2026-11-04] 提交成功立刻回调：调用方把 prompt_id 落盘，
        # 进程挂掉后仍可凭它向 ComfyUI 查这个任务的结果，不再丢片。
        if on_submit:
            try:
                on_submit(pid)
            except Exception:
                pass
        img = self.wait_output(pid, 'images')
        return img

    def gen_video(self, prompt, first_image_remote=None, last_image_remote=None, duration_s=7,
                  aspect='9:16', seed=None, wushu=True, postprocess=False,
                  first_size=None, last_size=None, on_submit=None, megapixels=None, upscale=2.0,
                  dials=None):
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
        # [2026-11-01] 网页下拉传的是 "16:9 (Widescreen)" 这种带说明的串，先归一化再查表。
        # 全部取 32 的倍数（H3 硬要求）。0.5MP 量级 = 960x544 同档。
        asp_map = {
            '16:9': (864, 480), '9:16': (480, 864), '1:1': (864, 864),  # [2026-12-02 老大令] 2x 后=1728x960，与导演台二采1.60MP对齐
            '4:3': (960, 736), '3:4': (736, 960), '21:9': (1120, 480),
        }
        _a = str(aspect or '').strip()
        _key = next((k for k in asp_map if _a.startswith(k)), '9:16')
        w, h = asp_map[_key]
        # [2026-11-08 03:15] 按目标像素量出片（0.5M/1M/2K）：宽高按比例算，32 对齐
        if megapixels:
            try:
                _mp = float(megapixels)
                if _mp > 0.05:
                    _ar = float(w) / float(h)
                    _tw = int(((_mp * 1000000.0) * _ar) ** 0.5)
                    w = max(32, (_tw // 32) * 32)
                    h = max(32, (int(_tw / _ar) // 32) * 32)
                    print('[mp] 目标 %.2fMP -> %dx%d' % (_mp, w, h), flush=True)
            except Exception as _e:
                print('[mp] 覆盖失败，用默认档: %s' % _e, flush=True)
        # [2026-11-02 老大令] 首帧锁定画幅：有首帧图时按图真实比例算宽高，不许按 aspect 硬拉。
        # 起因：768x768 方图 + aspect=16:9 → 输出 960x544，首帧被压扁（任务 51938bdb）。
        # 算法：保持总像素 ~= 960*544（H3 的 0.5MP 档），宽高各自对齐 32 的倍数。
        _ratio = None
        if first_size and len(first_size) == 2 and first_size[0] and first_size[1]:
            try:
                _rw = float(first_size[0]) / float(first_size[1])
                if _rw > 0:
                    _ratio = _rw
                    _target = 960 * 544
                    _w = int(round((_target * _rw) ** 0.5))
                    _h = int(round(_w / _rw))
                    w = max(32, (_w // 32) * 32)
                    h = max(32, (_h // 32) * 32)
            except Exception:
                _ratio = None
        # 尾帧比例与首帧差太多时只告警不阻断（尾帧会被模型 resize，必然变形，源头在图）
        if _ratio and last_size and len(last_size) == 2 and last_size[1]:
            try:
                _lr = float(last_size[0]) / float(last_size[1])
                if abs(_lr - _ratio) / _ratio > 0.05:
                    print('[warn] 首尾帧比例不一致：首帧 %.3f / 尾帧 %.3f，尾帧会被拉伸变形'
                          % (_ratio, _lr), flush=True)
            except Exception:
                pass
        # length 帧数 @24fps 对齐 17k+5
        length = max(5, round(duration_s * 24))
        length = length + (5 - (length % 17)) % 17
        payload = {
            "129": {"class_type": "UNETLoader", "inputs": {"unet_name": _mdl_path("MINIMAX-H3/minimax_h3_fl2va_pruned_int8_convrot.safetensors"), "weight_dtype": "default"}},
            # [2026-11-01 老大令] 参考复刻跟上全局口径：turbo+TESpeed 换成 **Pika 6 步**（无 TESpeed）。
            # 与 minimax_h3（武戏）模板同源：pika 1.0 → [combat/wushu/spatial/motion] → Sage → Guider
            "196": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["129", 0], "lora_name": "MiniMax-H3/pika_h3_flex_fl2va_comfy_bf16.safetensors", "strength_model": 1.0}},
            "181": {"class_type": "PathchSageAttentionKJ", "inputs": {"model": ["196", 0], "sage_attention": "auto"}},
            # 武术 LoRA 链（wushu=False 时在下面被跳过，181 保持直连 196）
            "701": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["196", 0], "lora_name": "MiniMax-H3/H3_Combat_V2.safetensors", "strength_model": 0.4}},
            "702": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["701", 0], "lora_name": "MiniMax-H3/wushu_action_h3_lora_v5_3000_fl2va_no-adaln.safetensors", "strength_model": 0.9}},
            "703": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["702", 0], "lora_name": "MiniMax-H3/wushu_spatial_physics_clean_3000_pruned.safetensors", "strength_model": 0.3}},
            "704": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["703", 0], "lora_name": "MiniMax-H3/Motion_Repair_V2.safetensors", "strength_model": 0.7}},
            # [2026-11-25] Licon VBVR V2（物体一致性/动作逻辑），常开，不受 wushu 开关影响
            "706": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["704", 0], "lora_name": "H3-Licon-VBVR-I2V-V2.safetensors", "strength_model": 1.0}},
            "705": {"class_type": "PathchSageAttentionKJ", "inputs": {"model": ["706", 0], "sage_attention": "auto"}},
            "130": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors", "type": "minimax"}},
            "121": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_video_vae_fp16.safetensors"}},
            "122": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}},
            "233": {"class_type": "CR Text", "inputs": {"text": prompt}},
            "131": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed, "noise_mode": "cpu"}},
            "128": {"class_type": "BasicGuider", "inputs": {"model": ["705", 0], "conditioning": ["133", 0]}},
            "125": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "lcm"}},
            # Pika 官方 schedule（7 个 knot，6 步）
            "900": {"class_type": "ManualSigmas", "inputs": {"sigmas": "1.0, 0.972973, 0.923077, 0.8, 0.571429, 0.333333, 0.0"}},
            "127": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["131", 0], "guider": ["128", 0], "sampler": ["125", 0], "sigmas": ["900", 0], "latent_image": ["133", 1]}},
            "124": {"class_type": "VAEDecode", "inputs": {"samples": ["127", 0], "vae": ["121", 0]}},
            "123": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["127", 0], "vae": ["122", 0]}},
            # 干净通道（默认）：VAEDecode 直连 VHS @24fps 原尺寸
            "547": {"class_type": "VHS_VideoCombine", "inputs": {"images": ["124", 0], "audio": ["123", 0], "frame_rate": 24, "loop_count": 0, "filename_prefix": prefix, "format": "video/h264-mp4", "pix_fmt": "yuv420p", "crf": 19, "save_metadata": False, "trim_to_audio": False, "pingpong": False, "save_output": True}},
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
        # [2026-11-01] 与网页统一：wushu=False 时摘掉 701-705，181 直连 196
        if not wushu:
            for _n in ("701", "702", "703", "704"):
                payload.pop(_n, None)
            payload["706"]["inputs"]["model"] = ["196", 0]
            payload["128"]["inputs"]["model"] = ["706", 0]
        # [2026-11-01] 后处理通道（网页用）：RIFE 2x 插帧 → 放大 2x → 胶片颗粒，输出 48fps
        # 干净通道（AI 用，默认）：VAEDecode 直连 VHS @24fps 原尺寸
        if postprocess:
            payload["547"]["inputs"].update({"images": ["575", 0], "frame_rate": 48})
            payload.update({
                "558": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["124", 0]}},
                "559": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["558", 0]}},
                "565": {"class_type": "FL_RIFE", "inputs": {"images": ["559", 0], "ckpt_name": "rife49", "multiplier": 2, "ensemble": True}},
                "560": {"class_type": "RebatchImages", "inputs": {"images": ["565", 0], "batch_size": 64}},
                "564": {"class_type": "ImageScaleBy", "inputs": {"image": ["560", 0], "upscale_method": "lanczos", "scale_by": float(upscale)}},
                "566": {"class_type": "FastFilmGrain", "inputs": {"images": [("564" if float(upscale) > 1 else "560"), 0], "grain_intensity": 0.015, "saturation_mix": 0.25, "batch_size": 1}},
                "573": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["566", 0]}},
                "572": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["573", 0]}},
                "562": {"class_type": "VHS_GetImageCount", "inputs": {"images": ["565", 0]}},
                "561": {"class_type": "RebatchImages", "inputs": {"images": ["572", 0], "batch_size": ["562", 0]}},
                "574": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["561", 0]}},
                "575": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["574", 0]}},
            })
        # [2026-11-23] Dials 滑块：放在 wushu 分支之后，才能拿到最终 model 源
        _dl_used = _inject_dials(payload, "128", dials)
        if _dl_used:
            print('[dials] %s' % ', '.join('%s@%g' % (n.split('/')[-1].replace('.safetensors', ''), s)
                                           for n, s in _dl_used), flush=True)
        _fix_model_paths(payload)
        res = self._post('/prompt', {"prompt": payload, "client_id": "comfysvc-vid"})
        pid = res['prompt_id']
        # [2026-11-04] 提交成功立刻回调：调用方把 prompt_id 落盘，
        # 进程挂掉后仍可凭它向 ComfyUI 查这个任务的结果，不再丢片。
        if on_submit:
            try:
                on_submit(pid)
            except Exception:
                pass
        # VideoHelperSuite SaveVideo 把 mp4 输出在 'images' 键下（animated 只是 [true] 标志）
        v = self.wait_output(pid, 'images', duration_s=duration_s)
        return v

    def gen_video_ref2v(self, prompt, ref_images_remote, duration_s=7, aspect='9:16', seed=None,
                        postprocess=True, wushu=False, ref_videos_remote=None,
                        ref_audios_remote=None,
                        video_width=832, video_frame_cap=0, on_submit=None, megapixels=None, upscale=2.0,
                        variant=None, dials=None, vbvr=True):
        """H3 Ref2VA 参考复刻——完整质量链，与 XDN 工作流库
        视频/minimax_h3（多张关键帧参考复刻）.json 同构（不是 TE-H3 那种直出简版）：
        - 最多 9 张 ref_image_0..8（AD_MiniMax_Ref2V，ref_image_size=max）当 <Picture N> 角色/三视图参考
        - 画布尺寸：**显式给 aspect 就按 aspect 出**（16:9/9:16/1:1/4:3/3:4/21:9）；
          传 'auto' / 空 / 未识别才回落到老行为「跟随第一张参考图」
          （LoadImage→ImageScaleToTotalPixels 0.5MP→GetImageSize）。
          🔴 2026-11-02 修：以前照抄工作流把 width/height 硬接 GetImageSize，导致
          「选 16:9、参考图是 9:16 → 出竖屏」，aspect 形同虚设（老大第三段踩到）。
        - 后处理链：FL_RIFE rife49 2x 插帧(24→48fps) → ImageScaleBy lanczos ×2 → FastFilmGrain(0.015/0.25/1)
          → VHS_VideoCombine h264-mp4/yuv420p/crf19/48fps；链间 easy 清缓存节点是显存管理，禁删
          **postprocess=False 时整条链跳过**，VAEDecode 直连 VHS_VideoCombine @24fps 原尺寸（AI 出素材用）
        - 模型栈与首尾帧共用（fl2va int8 + turbo 4step LoRA@0.75 + TESpeed + 8 步）
        🔴 手工组图、不走 template_engine：其提示词注入只认类名含 'MiniMaxH3' 的节点，
        AD_MiniMax_Ref2V 不含该串，走模板路线提示词会静默为空（2026-09-23 白烧 75 分钟换来的教训）。
        返回输出视频文件名。"""
        if not ref_images_remote and not ref_videos_remote and not ref_audios_remote:
            raise ValueError('ref2v 至少需要一张参考图/一段参考视频/一条参考音频')
        ref_images_remote = list(ref_images_remote or [])
        ref_audios_remote = list(ref_audios_remote or [])[:3]
        # [2026-11-02] {{ref N}} → <Picture N>。
        # 视频链路以前**不做任何替换**，模型收到字面「{{ref 2}}」这种符号串 —— 单人物时看不出问题，
        # 两个人物就只能靠猜谁是谁（第二集片段1 提示词里换编号换了 4 次，每次都错得一模一样）。
        # <Picture N> 是 H3 Ref2VA 的官方指代写法（本地模板 minimax_h3-参考生视频.json 里
        # 就是 <Picture 1>…<Picture 9>），N = ref_image_(N-1)，与本机 8090 的 ref_images 顺序一致。
        prompt = _RE_REF.sub(lambda m: f'<Picture {int(m.group(1))}>', prompt or '')
        import random
        if seed is None:
            seed = random.randint(1, 2 ** 31 - 1)
        seed = int(seed)
        self.last_seed = seed
        # [2026-11-02 老大令] 参考模式也听 aspect。以前这里照抄 XDN 工作流，把 133 的
        # width/height 硬接 GetImageSize(ref_image_0)，于是「选 16:9、参考图 9:16 → 出竖屏」，
        # aspect 参数形同虚设（第三段踩到）。现在：显式比例就用字面值；'auto'/空/未识别 →
        # 保持老行为跟随第一张参考图。数值与 gen_video 同一张表（0.5MP 档，×2 后即 1920×1088）。
        _asp_map = {
            '16:9': (864, 480), '9:16': (480, 864), '1:1': (864, 864),  # [2026-12-02 老大令] 2x 后=1728x960，与导演台二采1.60MP对齐
            '4:3': (960, 736), '3:4': (736, 960), '21:9': (1120, 480),
        }
        _a = str(aspect or '').strip()
        _asp_key = next((k for k in _asp_map if _a.startswith(k)), None)
        _forced_wh = _asp_map[_asp_key] if _asp_key else None
        # [2026-11-08 03:15] 同一套像素量参数：画布 + 参考图缩放档一起跟着走
        _ref_mp = 0.5
        if megapixels:
            try:
                _mp2 = float(megapixels)
                if _mp2 > 0.05:
                    _ref_mp = _mp2
                    if _forced_wh:
                        _ar2 = float(_forced_wh[0]) / float(_forced_wh[1])
                        _tw2 = int(((_mp2 * 1000000.0) * _ar2) ** 0.5)
                        _forced_wh = (max(32, (_tw2 // 32) * 32), max(32, (int(_tw2 / _ar2) // 32) * 32))
                    print('[mp-ref] 目标 %.2fMP -> %s' % (_mp2, str(_forced_wh)), flush=True)
            except Exception as _e:
                print('[mp-ref] 覆盖失败: %s' % _e, flush=True)
        length = max(5, round(duration_s * 24))
        length = length + (5 - (length % 17)) % 17
        # [2026-11-25 16:18 老大令] ref链路默认底模 = 官方 ref2va pruned int8（20G，共享盘 MINIMAX-H3/）。
        # A/B已测：动作/转身/近景两档一致（多种子5/5转身成功），耗时同为约175-190s。要回退改回 fl2va 文件名即可。
        # LoRA/采样/CLIP/VAE 沿用原 fl2va 链（盘上无 ref2va turbo LoRA）。要回退改回 fl2va 文件名即可。
        payload = {
            "129": {"class_type": "UNETLoader", "inputs": {"unet_name": _mdl_path("MINIMAX-H3/minimax_h3_ref2va_pruned_int8_convrot.safetensors"), "weight_dtype": "default"}},
            # [2026-11-01 老大令] 参考复刻跟上全局口径：turbo+TESpeed 换成 **Pika 6 步**（无 TESpeed）。
            # 与 minimax_h3（武戏）模板同源：pika 1.0 → [combat/wushu/spatial/motion] → Sage → Guider
            "196": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["129", 0], "lora_name": "MiniMax-H3/pika_h3_flex_fl2va_comfy_bf16.safetensors", "strength_model": 1.0}},
            "181": {"class_type": "PathchSageAttentionKJ", "inputs": {"model": ["196", 0], "sage_attention": "auto"}},
            "130": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors", "type": "minimax"}},
            "121": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_video_vae_fp16.safetensors"}},
            "122": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}},
            "233": {"class_type": "CR Text", "inputs": {"text": prompt}},
            # 🔴 noise_mode=randomize（GPU 噪声）：照抄 XDN 参考复刻工作流。cpu 噪声与
            #   AD_MiniMax_Ref2V 的 CUDA latent 在 TESpeed cache 路径上撞设备（2026-10-04 实测）
            "131": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed, "noise_mode": "randomize"}},
            "128": {"class_type": "BasicGuider", "inputs": {"model": ["181", 0], "conditioning": ["133", 0]}},
            "125": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "lcm"}},
            # Pika 官方 schedule（7 个 knot，6 步）
            "900": {"class_type": "ManualSigmas", "inputs": {"sigmas": "1.0, 0.972973, 0.923077, 0.8, 0.571429, 0.333333, 0.0"}},
            "127": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["131", 0], "guider": ["128", 0], "sampler": ["125", 0], "sigmas": ["900", 0], "latent_image": ["133", 1]}},
            "124": {"class_type": "VAEDecode", "inputs": {"samples": ["127", 0], "vae": ["121", 0]}},
            "123": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["127", 0], "vae": ["122", 0]}},
            # 画布尺寸跟随第一张参考图（同 XDN 工作流 114→556→557→119→120→133 接线）。
            # 🔴 556/557 这对清缓存节点在采样前跑，专治 TESpeed _MiniMaxH3Cache 跨任务脏缓存
            # （分辨率变了不撞 cache 会直接 device mismatch execution_error，2026-10-04 实测）——禁删
            "114": {"class_type": "LoadImage", "inputs": {"image": (ref_images_remote[0] if ref_images_remote else '')}},
            "556": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["114", 0]}},
            "557": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["556", 0]}},
            "119": {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["557", 0], "upscale_method": "lanczos", "megapixels": locals().get("_ref_mp", 0.5), "resolution_steps": 32}},
            "120": {"class_type": "GetImageSize", "inputs": {"image": ["119", 0]}},
            # 完整后处理链（照抄 XDN 参考复刻工作流，含清缓存节点）
        }
        # [2026-11-27] Singularity 2/4/8 步变体已删（权重已从后端移除）。
        _variant = str(variant or '').strip().lower()
        if _variant == 'official':
            # [2026-11-25 老大点头 A/B] 官方 ref2va pruned int8 底模档。
            # 只换底模这一样；LoRA/采样/CLIP/VAE/接线全部沿用现役 fl2va 链路 → 单一变量可对比。
            payload['129']['inputs']['unet_name'] = _mdl_path(
                'MINIMAX-H3/minimax_h3_ref2va_pruned_int8_convrot.safetensors')
            print('[variant] official -> 官方 ref2va pruned int8 底模（其余沿用现役链路）', flush=True)
        # [2026-11-23] Dials 滑块（参考复刻链路；guider 128 的 model 此时指向 181）
        _dl_used = _inject_dials(payload, "128", dials)
        if _dl_used:
            print('[dials] %s' % ', '.join('%s@%g' % (n.split('/')[-1].replace('.safetensors', ''), s)
                                           for n, s in _dl_used), flush=True)
        # [2026-11-02 老大令] 视频参考：H3 的 ref_video_0..2 是 IMAGE（帧序列），
        # 用 VHS_LoadVideo 解码；同节点的 AUDIO 输出（口 2）接 ref_video_audio_N 保留原声。
        # 🔴 15s 素材按原尺寸解码会吃掉十几 GB 内存，所以默认降到 832 宽再进模型。
        _vid_nodes = []
        for i, name in enumerate((ref_videos_remote or [])[:3]):
            nid = str(300 + i)
            payload[nid] = {
                "class_type": "VHS_LoadVideo",
                "inputs": {
                    "video": name, "force_rate": 0,
                    "custom_width": int(video_width or 0), "custom_height": 0,
                    "frame_load_cap": int(video_frame_cap or 0),
                    "skip_first_frames": 0, "select_every_nth": 1,
                    "format": "None",
                },
            }
            _vid_nodes.append(nid)
        # [2026-11-04] 音频参考（锁音色）：LoadAudio → ref_audio_0..2。
        # 提示词里用官方指代 <Audio N>（N 从 1 起，与 ref_audio_(N-1) 对应）。
        # 用途：一条干净的同一人声样本，接进每一段，模型就照这个嗓子念台词并对口型
        # ——《共生》原片全片音色统一就是这么做的，靠文字描述音色锁不住。
        _aud_nodes = []
        for i, name in enumerate(ref_audios_remote):
            nid = str(400 + i)
            payload[nid] = {"class_type": "LoadAudio", "inputs": {"audio": name}}
            _aud_nodes.append(nid)
        # 没给参考图时，画布尺寸跟第一段视频走（GetImageSize 需要 IMAGE 输入）
        if _vid_nodes and not ref_images_remote:
            payload.pop("114", None)
            payload["556"]["inputs"]["anything"] = [_vid_nodes[0], 0]
        # 只有音频参考时没有任何 IMAGE 源：拆掉「跟图定尺寸」那条链，画布按 aspect 或默认 960x544
        _audio_only = bool(_aud_nodes) and not ref_images_remote and not _vid_nodes
        if _audio_only:
            for _nid in ("114", "556", "557", "119", "120"):
                payload.pop(_nid, None)
        # [2026-10-27 老大令] postprocess=False = 干净通道：不插帧、不放大、不加颗粒。
        # 理由：AI 出的片后期还要二次加工，脏了没法回退；插帧放大颗粒是老大自己给成片加的，
        # 不该塞进 AI 的原始素材。干净通道直出 VAEDecode → 24fps 原尺寸。
        if postprocess:
            payload.update({
                "558": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["124", 0]}},
                "559": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["558", 0]}},
                "565": {"class_type": "FL_RIFE", "inputs": {"images": ["559", 0], "ckpt_name": "rife49", "multiplier": 2, "ensemble": True}},
                "560": {"class_type": "RebatchImages", "inputs": {"images": ["565", 0], "batch_size": 64}},
                "564": {"class_type": "ImageScaleBy", "inputs": {"image": ["560", 0], "upscale_method": "lanczos", "scale_by": float(upscale)}},
                "566": {"class_type": "FastFilmGrain", "inputs": {"images": [("564" if float(upscale) > 1 else "560"), 0], "grain_intensity": 0.015, "saturation_mix": 0.25, "batch_size": 1}},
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
        print("[ref2v] unet=%s" % payload["129"]["inputs"]["unet_name"], flush=True)
        ref_inputs = {
            "clip": ["130", 0], "vae": ["121", 0], "audio_vae": ["122", 0],
            "prompt": ["233", 0],
            # 给了明确比例 → 字面值；否则跟随第一张参考图（GetImageSize 120）
            "width": _forced_wh[0] if _forced_wh else (["120", 0] if not _audio_only else 960),
            "height": _forced_wh[1] if _forced_wh else (["120", 1] if not _audio_only else 544),
            "length": length, "ref_image_size": "max",
        }
        if ref_images_remote:
            ref_inputs["ref_image_0"] = ["114", 0]
        for i, nid in enumerate(_vid_nodes):
            ref_inputs["ref_video_%d" % i] = [nid, 0]
            ref_inputs["ref_video_audio_%d" % i] = [nid, 2]
        for i, nid in enumerate(_aud_nodes):
            ref_inputs["ref_audio_%d" % i] = [nid, 0]
        for i, name in enumerate(ref_images_remote[1:9], start=1):
            nid = str(200 + i)
            payload[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
            ref_inputs["ref_image_%d" % i] = [nid, 0]
        # [2026-11-01] 锁人物对比开关：wushu=True 时在 turbo 与 Sage 之间插 combat/wushu/spatial/motion。
        # 其余（turbo、TESpeed、8 步、res_multistep、后处理）完全不动，保证对比只差这几个 LoRA。
        _EXTRA_LORAS = [
            ("701", "MiniMax-H3/H3_Combat_V2.safetensors", 0.4),
            ("702", "MiniMax-H3/wushu_action_h3_lora_v5_3000_fl2va_no-adaln.safetensors", 0.9),
            ("703", "MiniMax-H3/wushu_spatial_physics_clean_3000_pruned.safetensors", 0.3),
            ("704", "MiniMax-H3/Motion_Repair_V2.safetensors", 0.7),
        ]
        # [2026-11-25] Licon VBVR V2（物体一致性/动作逻辑）；vbvr=False 可关掉做对比
        _VBVR = ("706", "H3-Licon-VBVR-I2V-V2.safetensors", 1.0)
        prev = "196"
        if wushu:
            for nid, name, strength in _EXTRA_LORAS:
                payload[nid] = {"class_type": "LoraLoaderModelOnly",
                                "inputs": {"model": [prev, 0], "lora_name": name,
                                           "strength_model": strength}}
                prev = nid
        if vbvr:
            payload[_VBVR[0]] = {"class_type": "LoraLoaderModelOnly",
                                 "inputs": {"model": [prev, 0], "lora_name": _VBVR[1],
                                            "strength_model": _VBVR[2]}}
            prev = _VBVR[0]
        payload["181"]["inputs"]["model"] = [prev, 0]
        payload["133"] = {"class_type": "AD_MiniMax_Ref2V", "inputs": ref_inputs}
        _fix_model_paths(payload)
        res = self._post('/prompt', {"prompt": payload, "client_id": "comfysvc-vid"})
        pid = res['prompt_id']
        # [2026-11-04] 提交成功立刻回调：调用方把 prompt_id 落盘，
        # 进程挂掉后仍可凭它向 ComfyUI 查这个任务的结果，不再丢片。
        if on_submit:
            try:
                on_submit(pid)
            except Exception:
                pass
        v = self.wait_output(pid, 'gifs', duration_s=duration_s)  # 超时=按队列 + 本段时长折算
        return v

    # ============ [2026-11-29] 导演台精修（F）出片 + rife49 48fps 插帧 ============
    # 🔴 实际配置以模板 templates/_director_f_payload.json 为准，别再照抄本注释当事实：
    #   一采 = pika 6 步（32号 ManualSigmas 七个 knot）+ LoRA pika_h3_flex_ref2va_v1
    #   中间 = SelfLift（60号，3d_bf16）+ 二采 Refine 1.6MP → 1728×960
    #   二采 = 108号 BasicScheduler steps=1 / denoise=0.2（2026-12-02 老大令 4→1）+ hybrid_fl2va_ref2va_b25-49-int8
    #   后处理 = FL_RIFE(rife49) → 48fps；约 290-330s（视时长/参考图数）
    # 旧注释「pika 一采 3 步 + 二采 1 步 + mv1.5 → 1696×928」已过时（2026-12-02 清理）。
    # 本函数在其后挂一道 FL_RIFE(rife49, ensemble=True) → 48fps / 349帧（实测 16s，音轨保留）。
    # 注意：rife47 静默不插帧（175帧进175帧出但标48fps=加速播放），一律用 rife49，别改。
    def gen_video_director_f(self, prompt, ref_images_remote, duration_s=7, seed=None,
                             on_submit=None, filename_prefix=None, interpolate=True):
        """导演台精修档 F：4 张参考图（场景/人/人/场景）→ 修脸成片 → 可选 48fps 插帧。
        参数化自实测模板 templates/_director_f_payload.json（G04 小磊下台阶那版），
        只改 seed / 4 张参考图 / 分镜 prompt / 帧数 / 产物名，其余精修配置原样保留。
        返回最终视频 dict（含 filename/subfolder/metadata）。"""
        import copy
        refs = list(ref_images_remote or [])
        if not refs:
            raise ValueError('导演台精修至少需要一张参考图（场景1/人物2/人物3/场景4，按画布顺序）')
        # [2026-12-01 老大令] 导演台精修图片上限 4 → 9（与 Pika/Ref2V 一致）。
        # 节点 MiniMaxH3DirectorGroupReferenceToVideo 的 ref_images 是 COMFY_AUTOGROW_V3，max=9。
        _img_nodes = ['40', '41', '42', '43', '44', '45', '46', '47', '48']
        if len(refs) > 9:
            refs = refs[:9]
        while len(refs) < 1:
            raise ValueError('导演台精修至少需要一张参考图')
        if seed is None:
            import random
            seed = random.randint(1, 2 ** 31 - 1)
        seed = int(seed)
        self.last_seed = seed
        length = max(5, round(duration_s * 24))
        length = length + (5 - (length % 17)) % 17
        _tpl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates', '_director_f_payload.json')
        with open(_tpl_path, 'r', encoding='utf-8') as _f:
            _tpl = json.load(_f)
        _orig4 = [_tpl[n]['inputs']['image'] for n in _img_nodes]
        n_used = len(refs)
        _used_nodes = _img_nodes[:n_used]
        payload = copy.deepcopy(_tpl)
        # 按实际图数裁掉多余槽位与 LoadImage 节点（不足 9 张时不多塞重复图）
        for _i in range(n_used, 9):
            payload['50']['inputs'].pop('ref_images.ref_image_%d' % _i, None)
            payload.pop(_img_nodes[_i], None)
        for nid, rname in zip(_used_nodes, refs):
            payload[nid]['inputs']['image'] = rname
        _td = str(payload['5']['inputs'].get('timeline_data') or '')
        for _o, _r in zip(_orig4[:n_used], refs):
            _td = _td.replace(_o, _r)
        payload['5']['inputs']['timeline_data'] = _td
        payload['5']['inputs']['seed'] = seed
        payload['5']['inputs']['total_frames'] = length
        payload['50']['inputs']['prompt'] = _RE_REF.sub(lambda m: f'<Picture {int(m.group(1))}>', prompt or '')
        # 🔴 [2026-11-29 22:40 慢动作真根因] 节点50(MiniMaxH3DirectorGroupReferenceToVideo)
        # 有独立 duration_sec=7.2917（模板写死），导演台按它出 175 帧。
        # 必须跟 timeline 一起改成 length/24，否则 timeline 改了也出 7.29s = 慢动作。
        if 'duration_sec' in payload['50']['inputs']:
            payload['50']['inputs']['duration_sec'] = round(length / 24.0, 4)
        try:
            _tdj = json.loads(_td)
            # 🔴 [2026-11-29] 慢动作根因：模板 timeline 里有 9 处 175（totalFrames /
            # video.sourceFrameCount / videoClips / segments.length / frameCount /
            # durationSec / gen.defaultFrameCount / segments._videoFrameCount 等）。
            # 旧代码只改 4 处，MiniMaxH3Director 以 sourceFrameCount / _videoFrameCount 为准
            # → 永远出 175 帧=7.29s，2s 的戏铺在 7s 里播放=慢动作。
            # 递归把所有帧数字段从模板值改成实际 length；同时改 durationSec。
            _TPL_FRAMES = 175
            _FRAME_KEYS = {'totalFrames', 'sourceFrameCount', 'length', 'frameCount',
                           'defaultFrameCount', '_videoFrameCount', 'startFrame', 'endFrame'}
            def _fix_frames(_o):
                if isinstance(_o, dict):
                    for _k, _v in _o.items():
                        if _k in _FRAME_KEYS and isinstance(_v, int) and _v >= 5:
                            _o[_k] = length
                        elif _k == 'durationSec':
                            _o[_k] = round(length / 24.0, 3)
                        else:
                            _fix_frames(_v)
                elif isinstance(_o, list):
                    for _x in _o: _fix_frames(_x)
            _fix_frames(_tdj)
            _tdj['totalFrames'] = length
            if _tdj.get('gen'):
                _tdj['gen']['defaultFrameCount'] = length
            payload['5']['inputs']['timeline_data'] = json.dumps(_tdj, ensure_ascii=False)
            print('[director-f] timeline 帧数同步: 175 -> %d (duration_s=%s)' % (length, duration_s), flush=True)
        except Exception as _e:
            print('[director-f] timeline 帧数同步失败（用原值）: %s' % _e, flush=True)
        payload['7']['inputs']['filename_prefix'] = filename_prefix or _prod_prefix('director', 'ref2v')
        # 长段（>10s / >260 帧）二采 1728×960 在 20G 3080 上易爆显存，自动开启 latent chunking 与空间分块防 OOM
        if length > 260 and '52' in payload and isinstance(payload['52'].get('inputs'), dict):
            payload['52']['inputs']['enable_latent_chunking'] = True
            payload['52']['inputs']['enable_tiling'] = True
            print('[director-f] 长段(%d帧)自动开启二采分块(latent_chunking + tiling)' % length, flush=True)
        _fix_model_paths(payload)
        res = self._post('/prompt', {"prompt": payload, "client_id": "comfysvc-director-f"})
        pid = res['prompt_id']
        if on_submit:
            try:
                on_submit(pid)
            except Exception:
                pass
        print('[director-f] F 出片提交 %s，等约 291s' % pid[:8], flush=True)
        v = self.wait_output(pid, 'gifs', duration_s=duration_s)
        if not interpolate:
            return v
        return self.interpolate_2x(v, duration_s=duration_s, on_submit=on_submit)

    def interpolate_2x(self, video, duration_s=7, on_submit=None):
        """把已有成片 24fps→48fps 插帧。只认 rife49+ensemble=True（rife47 静默不插帧）。
        video = wait_output 返回的 dict（含 filename/subfolder）。返回插帧后的 dict。
        🔴 F 成片在 output/video，VHS_LoadVideo 只从 input 读 —— 先 /view 下载字节再 /upload/image 搬进 input。"""
        _fname = video.get('filename')
        _sub = video.get('subfolder') or 'video'
        if not _fname:
            raise ValueError('interpolate_2x 需要带 filename 的成片')
        import uuid as _uuid
        _q = urllib.parse.quote(_fname)
        _view = '%s/view?filename=%s&subfolder=%s&type=output' % (
            self.base, _q, urllib.parse.quote(_sub or ''))
        _bytes = urllib.request.urlopen(_view, timeout=120).read()
        if not _bytes:
            raise RuntimeError('插帧前下载 F 成片失败: %s' % _fname)
        _vp = 'interp_src_%s.mp4' % _uuid.uuid4().hex[:8]
        _bd = '----gw' + _uuid.uuid4().hex
        _body = b''.join([
            ('--%s\r\nContent-Disposition: form-data; name="image"; filename="%s"\r\n'
             'Content-Type: application/octet-stream\r\n\r\n' % (_bd, _vp)).encode(),
            _bytes,
            ('\r\n--%s\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n--%s--\r\n'
             % (_bd, _bd)).encode()])
        _ureq = urllib.request.Request(self.base + '/upload/image', data=_body,
                                       headers={'Content-Type': 'multipart/form-data; boundary=%s' % _bd})
        urllib.request.urlopen(_ureq, timeout=120).read()
        print('[director-f] 成片搬入 input: %s' % _vp, flush=True)
        # 🔴 必须显式带 video/ 目录：裸 f48 前缀会走兜底落 img/，8090 /output 按扩展名猜 video/ → 404。
        _out_prefix = 'video/director_f48_' + time.strftime('%m%d-%H%M')
        _pp = {
            "1": {"class_type": "VHS_LoadVideo", "inputs": {
                "video": _vp, "force_rate": 0, "custom_width": 0, "custom_height": 0,
                "frame_load_cap": 0, "skip_first_frames": 0, "select_every_nth": 1, "format": "AnimateDiff"}},
            "2": {"class_type": "FL_RIFE", "inputs": {
                "images": ["1", 0], "ckpt_name": "rife49", "multiplier": 2, "ensemble": True}},
            "3": {"class_type": "VHS_VideoCombine", "inputs": {
                "images": ["2", 0], "audio": ["1", 2], "frame_rate": 48, "loop_count": 0,
                "filename_prefix": _out_prefix, "format": "video/h264-mp4", "pix_fmt": "yuv420p",
                "crf": 19, "save_metadata": False, "trim_to_audio": False, "pingpong": False,
                "save_output": True}},
        }
        res = self._post('/prompt', {"prompt": _pp, "client_id": "comfysvc-director-f48"})
        pid = res['prompt_id']
        if on_submit:
            try:
                on_submit(pid)
            except Exception:
                pass
        print('[director-f] 插帧提交 %s，等约 16s' % pid[:8], flush=True)
        return self.wait_output(pid, 'gifs', duration_s=duration_s)

    # ===================== [2026-11-13] HyperFlow H3 Flash INT8 直连通道 =====================
    def gen_hyperflow_video(self, prompt, mode='t2v', ref_images_remote=None,
                            first_image_remote=None, last_image_remote=None,
                            duration_s=5, width=960, height=544, seed=None,
                            postprocess=False, upscale=2.0, on_submit=None,
                            steps=6, patcher='legacy', prefix=None):
        """HyperFlow H3 Flash INT8 出片（fl2va 文生/首尾帧；ref2va 参考图）。

        - 主模型走 HyperFlowINT8Loader（不是普通 UNETLoader），6 步、euler、CFG1（BasicGuider 无负向）
        - postprocess=True 时挂产线同款后处理链：FL_RIFE rife49 2x 插帧 → lanczos 2x 放大
          → FastFilmGrain(0.015/0.25) → VHS 48fps；与 h3-video 出片同一水平线，可直接对比
        返回输出视频文件名。
        """
        import random
        is_ref = (mode == 'ref')
        if is_ref and not ref_images_remote:
            raise ValueError('hyperflow ref2v 至少需要一张参考图')
        ref_images_remote = list(ref_images_remote or [])[:9]
        prompt = _RE_REF.sub(lambda m: '<Picture %d>' % int(m.group(1)), prompt or '')
        if seed is None:
            seed = random.randint(1, 2 ** 31 - 1)
        seed = int(seed)
        self.last_seed = seed
        length = max(5, round(duration_s * 24))
        length = length + (5 - (length % 17)) % 17
        unet = ('minimax_h3_ref2va_hyperflow_flash_int8_convrot.safetensors' if is_ref
                else 'minimax_h3_fl2va_hyperflow_flash_int8_convrot.safetensors')
        prefix = prefix or _prod_prefix('hyperflow', 'ref2v' if is_ref else mode)
        payload = {
            "1": {"class_type": "HyperFlowINT8Loader",
                  "inputs": {"unet_name": _mdl_path(unet), "patcher": patcher}},
            "2": {"class_type": "CLIPLoader",
                  "inputs": {"clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
                             "type": "minimax", "device": "default"}},
            "3": {"class_type": "VAELoader",
                  "inputs": {"vae_name": "minimax_h3_video_vae_fp16.safetensors"}},
            "4": {"class_type": "VAELoader",
                  "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}},
            "6": {"class_type": "HyperFlowSigmas", "inputs": {"model": ["1", 0], "steps": int(steps)}},
            "7": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
            "8": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
            "9": {"class_type": "BasicGuider", "inputs": {"model": ["1", 0], "conditioning": ["5", 0]}},
            "10": {"class_type": "SamplerCustomAdvanced",
                   "inputs": {"noise": ["8", 0], "guider": ["9", 0], "sampler": ["7", 0],
                              "sigmas": ["6", 0], "latent_image": ["5", 1]}},
            "11": {"class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["3", 0]}},
            "12": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["10", 0], "vae": ["4", 0]}},
        }
        if is_ref:
            payload["5"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": {
                "clip": ["2", 0], "vae": ["3", 0], "audio_vae": ["4", 0],
                "prompt": prompt, "width": int(width), "height": int(height),
                "length": length, "ref_image_size": "match"}}
            for i, name in enumerate(ref_images_remote):
                nid = str(20 + i)
                payload[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
                payload["5"]["inputs"]["ref_images.ref_image_%d" % i] = [nid, 0]
        else:
            payload["5"] = {"class_type": "MiniMaxH3ImageToVideo", "inputs": {
                "clip": ["2", 0], "vae": ["3", 0], "prompt": prompt,
                "width": int(width), "height": int(height), "length": length}}
            if first_image_remote:
                payload["30"] = {"class_type": "LoadImage", "inputs": {"image": first_image_remote}}
                payload["5"]["inputs"]["first_frame"] = ["30", 0]
            if last_image_remote:
                payload["31"] = {"class_type": "LoadImage", "inputs": {"image": last_image_remote}}
                payload["5"]["inputs"]["last_frame"] = ["31", 0]
        # 后处理链：与 h3-video 完全同参（24→48fps 插帧 + 2x 放大 + 胶片颗粒）
        if postprocess:
            payload.update({
                "558": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["11", 0]}},
                "559": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["558", 0]}},
                "565": {"class_type": "FL_RIFE", "inputs": {"images": ["559", 0], "ckpt_name": "rife49",
                                                            "multiplier": 2, "ensemble": True}},
                "560": {"class_type": "RebatchImages", "inputs": {"images": ["565", 0], "batch_size": 64}},
                "564": {"class_type": "ImageScaleBy", "inputs": {"image": ["560", 0],
                                                                 "upscale_method": "lanczos",
                                                                 "scale_by": float(upscale)}},
                "566": {"class_type": "FastFilmGrain", "inputs": {"images": ["564", 0],
                                                                  "grain_intensity": 0.015,
                                                                  "saturation_mix": 0.25, "batch_size": 1}},
                # 按插帧后的真实帧数再批一次，否则 VHS 会按 batch 切成多个 mp4（产线同款解法）
                "562": {"class_type": "VHS_GetImageCount", "inputs": {"images": ["565", 0]}},
                "561": {"class_type": "RebatchImages", "inputs": {"images": ["566", 0],
                                                                  "batch_size": ["562", 0]}},
                "547": {"class_type": "VHS_VideoCombine", "inputs": {
                    "images": ["561", 0], "audio": ["12", 0], "frame_rate": 48, "loop_count": 0,
                    "filename_prefix": prefix, "format": "video/h264-mp4", "pix_fmt": "yuv420p",
                    "crf": 19, "save_metadata": False, "trim_to_audio": False,
                    "pingpong": False, "save_output": True}},
            })
        else:
            payload["547"] = {"class_type": "VHS_VideoCombine", "inputs": {
                "images": ["11", 0], "audio": ["12", 0], "frame_rate": 24, "loop_count": 0,
                "filename_prefix": prefix, "format": "video/h264-mp4", "pix_fmt": "yuv420p",
                "crf": 19, "save_metadata": False, "trim_to_audio": False,
                "pingpong": False, "save_output": True}}
        _fix_model_paths(payload)
        res = self._post('/prompt', {"prompt": payload, "client_id": "comfysvc-vid"})
        pid = res['prompt_id']
        if on_submit:
            try:
                on_submit(pid)
            except Exception:
                pass
        return self.wait_output(pid, 'gifs', duration_s=duration_s)

    # ============ [2026-11-13] HyperFlow + SelfLift 渐进采样加速版 ============
    def gen_hyperflow_selflift_video(self, prompt, mode='t2v', ref_images_remote=None,
                                     first_image_remote=None, last_image_remote=None,
                                     duration_s=5, width=960, height=544, seed=None,
                                     postprocess=False, upscale=2.0, on_submit=None,
                                     steps=6, transition_step=3, lowres_scale=0.5,
                                     patcher='legacy', prefix=None):
        """HyperFlow INT8 + SelfLift 渐进采样：前 transition_step 步跑半分辨率，
        学习式放大器提到全分辨率后跑余下步。4090 实测同规格 5.5 倍提速。
        SelfLift 要求标准 CFG 接口，所以负向条件用 ConditioningZeroOut（等价 CFG=1）。
        参数：upscaler=默认第一个 h3 模型、rho=0（外部放大器模式）、upscaler_unload=开。
        返回输出视频文件名。"""
        import random
        is_ref = (mode == 'ref')
        if is_ref and not ref_images_remote:
            raise ValueError('selflift ref2v 至少需要一张参考图')
        ref_images_remote = list(ref_images_remote or [])[:9]
        prompt = _RE_REF.sub(lambda m: '<Picture %d>' % int(m.group(1)), prompt or '')
        if seed is None:
            seed = random.randint(1, 2 ** 31 - 1)
        seed = int(seed)
        self.last_seed = seed
        length = max(5, round(duration_s * 24))
        length = length + (5 - (length % 17)) % 17
        unet = ('minimax_h3_ref2va_hyperflow_flash_int8_convrot.safetensors' if is_ref
                else 'minimax_h3_fl2va_hyperflow_flash_int8_convrot.safetensors')
        prefix = prefix or _prod_prefix('hyperflowsl', 'ref2v' if is_ref else mode)
        payload = {
            "1": {"class_type": "HyperFlowINT8Loader",
                  "inputs": {"unet_name": _mdl_path(unet), "patcher": patcher}},
            "2": {"class_type": "CLIPLoader",
                  "inputs": {"clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
                             "type": "minimax", "device": "default"}},
            "3": {"class_type": "VAELoader",
                  "inputs": {"vae_name": "minimax_h3_video_vae_fp16.safetensors"}},
            "4": {"class_type": "VAELoader",
                  "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}},
            "6": {"class_type": "HyperFlowSigmas", "inputs": {"model": ["1", 0], "steps": int(steps)}},
            "7": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
            "8": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
            # SelfLift 要 standard CFG 接口：正向=5 的条件，负向=零化（等价 CFG=1）
            "9": {"class_type": "BasicGuider", "inputs": {"model": ["1", 0], "conditioning": ["5", 0]}},
            "9n": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["5", 0]}},
            "15": {"class_type": "SelfLiftH3Sampler", "inputs": {
                "model": ["1", 0], "positive": ["5", 0], "negative": ["9n", 0],
                "vae": ["3", 0], "latent_image": ["5", 1],
                "sampler": ["7", 0], "sigmas": ["6", 0], "seed": seed,
                "cfg": 1.0, "transition_step": int(transition_step),
                "lowres_scale": float(lowres_scale),
                "upscaler_model": "minimax_h3_latent_upscaler_3d_conv_v1_bf16.safetensors",
                "rho": 0.0, "w_min": 0.5, "w_max": 1.0,
                "upscaler_unload": True, "highres_tiling": False}},
            "11": {"class_type": "VAEDecode", "inputs": {"samples": ["15", 0], "vae": ["3", 0]}},
            "12": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["15", 0], "vae": ["4", 0]}},
        }
        if is_ref:
            payload["5"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": {
                "clip": ["2", 0], "vae": ["3", 0], "audio_vae": ["4", 0],
                "prompt": prompt, "width": int(width), "height": int(height),
                "length": length, "ref_image_size": "match"}}
            for i, name in enumerate(ref_images_remote):
                nid = str(20 + i)
                payload[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
                payload["5"]["inputs"]["ref_images.ref_image_%d" % i] = [nid, 0]
        else:
            payload["5"] = {"class_type": "MiniMaxH3ImageToVideo", "inputs": {
                "clip": ["2", 0], "vae": ["3", 0], "prompt": prompt,
                "width": int(width), "height": int(height), "length": length}}
            if first_image_remote:
                payload["30"] = {"class_type": "LoadImage", "inputs": {"image": first_image_remote}}
                payload["5"]["inputs"]["first_frame"] = ["30", 0]
            if last_image_remote:
                payload["31"] = {"class_type": "LoadImage", "inputs": {"image": last_image_remote}}
                payload["5"]["inputs"]["last_frame"] = ["31", 0]
        if postprocess:
            payload.update({
                "558": {"class_type": "easy clearCacheAll", "inputs": {"anything": ["11", 0]}},
                "559": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["558", 0]}},
                "565": {"class_type": "FL_RIFE", "inputs": {"images": ["559", 0], "ckpt_name": "rife49",
                                                            "multiplier": 2, "ensemble": True}},
                "560": {"class_type": "RebatchImages", "inputs": {"images": ["565", 0], "batch_size": 64}},
                "564": {"class_type": "ImageScaleBy", "inputs": {"image": ["560", 0],
                                                                 "upscale_method": "lanczos",
                                                                 "scale_by": float(upscale)}},
                "566": {"class_type": "FastFilmGrain", "inputs": {"images": ["564", 0],
                                                                  "grain_intensity": 0.015,
                                                                  "saturation_mix": 0.25, "batch_size": 1}},
                "562": {"class_type": "VHS_GetImageCount", "inputs": {"images": ["565", 0]}},
                "561": {"class_type": "RebatchImages", "inputs": {"images": ["566", 0],
                                                                  "batch_size": ["562", 0]}},
                "547": {"class_type": "VHS_VideoCombine", "inputs": {
                    "images": ["561", 0], "audio": ["12", 0], "frame_rate": 48, "loop_count": 0,
                    "filename_prefix": prefix, "format": "video/h264-mp4", "pix_fmt": "yuv420p",
                    "crf": 19, "save_metadata": False, "trim_to_audio": False,
                    "pingpong": False, "save_output": True}},
            })
        else:
            payload["547"] = {"class_type": "VHS_VideoCombine", "inputs": {
                "images": ["11", 0], "audio": ["12", 0], "frame_rate": 24, "loop_count": 0,
                "filename_prefix": prefix, "format": "video/h264-mp4", "pix_fmt": "yuv420p",
                "crf": 19, "save_metadata": False, "trim_to_audio": False,
                "pingpong": False, "save_output": True}}
        _fix_model_paths(payload)
        res = self._post('/prompt', {"prompt": payload, "client_id": "comfysvc-vid"})
        pid = res['prompt_id']
        if on_submit:
            try:
                on_submit(pid)
            except Exception:
                pass
        return self.wait_output(pid, 'gifs', duration_s=duration_s)
