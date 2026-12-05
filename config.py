# config.py - ComfyUI 稳定服务配置
import os
import json
import time
import threading
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# XDN SSH 信息（⚠️ 内网拓扑/凭据一律从环境变量读，勿硬编码；nssm AppEnvironmentExtra 注入）
XDN_HOST = os.environ.get('XDN_HOST', '')
XDN_USER = os.environ.get('XDN_USER', '')
XDN_PASS = os.environ.get('XDN_PASS', '')
XDN_PORT = int(os.environ.get('XDN_PORT', '22'))

# XDB(Debian) SSH：环境变量可覆盖，兜底为固定凭据（与 COMFY_BACKENDS 同风格——不依赖 nssm 注入）。
# [2026-10-26] 状态页双系统识别：系统在 XDB 时硬件信息从 XDB 采集，不再只认 XDN。
XDB_HOST = os.environ.get('XDB_HOST', '100.121.146.75')
XDB_USER = os.environ.get('XDB_USER', 'oadank')
XDB_PASS = os.environ.get('XDB_PASS', 'd200418')
XDB_PORT = int(os.environ.get('XDB_PORT', '22'))

# ==================== ComfyUI 后端：动态识别当前跑的是哪个系统 ====================
# XDN(Windows, :8000) 与 XDB(Debian, :8000) 是【同一台物理机的两个系统】，
# 同一时刻只有一个在运行，所以不需要"故障转移"，只需要识别当前活着的是哪个后端。
# 其它模块继续写 config.COMFY_URL 即可，每次访问都会拿到当前可用后端。
#   COMFY_BACKENDS 环境变量：逗号分隔的候选列表，按优先级排列
#   COMFY_PROBE_TTL 探活结果缓存秒数（默认 10）
COMFY_BACKENDS = [
    u.strip().rstrip('/')
    for u in os.environ.get('COMFY_BACKENDS', '').split(',')
    if u.strip()
]
if not COMFY_BACKENDS:
    # 兜底：本机双系统的两个固定后端（同一台物理机，同一时刻只有一个在跑）。
    # 顺序即优先级；环境变量 COMFY_BACKENDS 可覆盖。
    # ⚠️ 不依赖 nssm 注入：实测 nssm 的 AppEnvironmentExtra 改动后子进程可能读不到。
    COMFY_BACKENDS = [
        'http://100.119.140.33:8000',   # XDN = Windows 11
        'http://100.121.146.75:8000',   # XDB = Debian 13
    ]

_COMFY_PROBE_TTL = float(os.environ.get('COMFY_PROBE_TTL', '10'))
_COMFY_PROBE_TIMEOUT = float(os.environ.get('COMFY_PROBE_TIMEOUT', '2'))
_comfy_cache = {'url': '', 'ts': 0.0}
_comfy_lock = threading.Lock()


def _probe_backend(url):
    """探活：/system_stats 返回 200 视为可用。"""
    if not url:
        return False
    try:
        req = urllib.request.Request(url + '/system_stats', method='GET')
        with urllib.request.urlopen(req, timeout=_COMFY_PROBE_TIMEOUT) as resp:
            return resp.status == 200
    except Exception:
        return False


def current_comfy_url():
    """返回当前可用的 ComfyUI 后端 URL（按 _COMFY_PROBE_TTL 缓存）。

    双系统场景下稳态几乎总是同一个后端，所以【优先探测上次成功的那个】，
    避免每次都要等另一个（离线系统）超时 —— 否则每个请求白等 2 秒。
    探测放在锁外，不阻塞并发请求。
    都不通时返回【上次已知后端】或首选后端，让上层报错指向真实的那台。
    """
    now = time.time()
    cached = _comfy_cache['url']
    if cached and (now - _comfy_cache['ts']) < _COMFY_PROBE_TTL:
        return cached

    order = list(COMFY_BACKENDS)
    if cached in order:
        order.remove(cached)
        order.insert(0, cached)

    chosen = ''
    for url in order:
        if _probe_backend(url):
            chosen = url
            break

    with _comfy_lock:
        if not chosen:
            chosen = cached or (COMFY_BACKENDS[0] if COMFY_BACKENDS else '')
        if chosen and chosen != _comfy_cache['url']:
            print('[config] ComfyUI 后端 -> %s' % chosen, flush=True)
        _comfy_cache['url'] = chosen
        _comfy_cache['ts'] = now
        return chosen


def backend_status():
    """诊断用：当前后端 + 各候选的实时探活结果（绕过缓存）。"""
    cur = current_comfy_url()
    detail = []
    for url in COMFY_BACKENDS:
        detail.append({
            'url': url,
            'alive': _probe_backend(url),
            'current': url == cur,
        })
    return {'current': cur, 'backends': detail}


def has_live_backend():
    """是否有任一后端存活。用于快速判定"机器在线"，避免去等 SSH 超时/米家查询。"""
    return bool(current_comfy_url()) and _probe_backend(current_comfy_url())


_backend_os_cache = {'os': '', 'ts': 0.0}


def backend_os_name():
    """当前后端的系统类型：'posix'(Linux/macOS) / 'nt'(Windows) / ''(探测失败)。

    用途：工作流里的模型/LoRA 路径分隔符要跟着后端走 ——
    同一套模板在 Windows 后端要用 '\\'，在 Linux 后端要用 '/'。
    """
    now = time.time()
    if _backend_os_cache['os'] and (now - _backend_os_cache['ts']) < 60:
        return _backend_os_cache['os']
    url = current_comfy_url()
    if not url:
        return ''
    try:
        with urllib.request.urlopen(url + '/system_stats', timeout=_COMFY_PROBE_TIMEOUT) as resp:
            data = json.loads(resp.read().decode('utf-8', 'replace'))
        osname = str(data.get('system', {}).get('os', ''))
        # [2026-10-26] ComfyUI 实际上报 sys.platform 风格（Windows='win32'，Linux='linux'），
        # 本函数约定返回 os.name 风格（'nt'/'posix'）。不映射的话所有 == 'nt' 的调用方
        # （template_engine._normalize_path_sep / xdn_client._mdl_path）在 Windows 后端
        # 永远不命中 → 分隔符校正失效 → 模型路径 value_not_in_list 400（XDN 侧视频/krea2 模板全断）
        if osname.startswith('win'):
            osname = 'nt'
        elif osname:
            osname = 'posix'
    except Exception:
        osname = ''
    if osname:
        _backend_os_cache['os'] = osname
        _backend_os_cache['ts'] = now
    return osname




def __getattr__(name):
    """PEP 562：把 COMFY_URL 从静态常量变成动态属性，30+ 处调用点无需改动。"""
    if name == 'COMFY_URL':
        return current_comfy_url()
    raise AttributeError('module %r has no attribute %r' % (__name__, name))


# ==================================================================================

COMFY_INPUT_DIR = os.environ.get('COMFY_INPUT_DIR', '')   # XDN 上 ComfyUI input 目录（上传首帧/参考图）
XDN_OUTPUT_SVC_DIR = os.environ.get('XDN_OUTPUT_SVC_DIR', '')  # XDN 上 ComfyUI output\Svc（已生成图目录）
XDN_LORAS_DIR = os.environ.get('XDN_LORAS_DIR', '')            # XDN 上 ComfyUI models\loras 目录
# XDB(Debian) 上 ComfyUI 的 loras 目录：实际指向 XDN 系统盘在 XDB 下的共享 NTFS 挂载
# （/mnt/xdn-models，rw，XDB 与 XDN 双系统共用同一份模型）。XDB 自己的 /opt/ComfyUI/models/loras 只是空占位。
XDB_LORAS_DIR = os.environ.get('XDB_LORAS_DIR', '/mnt/xdn-models/ComfyUI/ComfyUI/models/loras')


# 米家（开机卡）— Reasonix 的 miot-mcp 工具，通过本机 /api/send 体系外的 MCP 调用
# 这里用 MCP 工具，由 Reasonix 进程提供；本服务通过 http 调 reasonix 的 MCP 端口
# 简化：开机通过调用一个本地脚本调米家（mcp__mijia__turn_on_device）
# 这里用 REST：本机 reasonix 有 mijia MCP，但服务是独立进程，用 HTTP 调 mcp 网关
# 配置米家开机：直接调本机 reasonix 的 mijia MCP（通过 mcp-stdio 不行，用 http）
# 我们用一个简单的开机 helper：调 mcp__mijia__turn_on_device（通过 reasonix 提供的 HTTP 桥）
# 占位：米家开机动作由 Reasonix 的 mcp__mijia__turn_on_device 完成
# 服务通过调用本机一个脚本触发（reasonix cli 或 http）

# 目录
TEMPLATES_DIR = os.path.join(BASE_DIR, 'templates')   # 模板工作流（只读）
RUNS_DIR = os.path.join(BASE_DIR, 'runs')            # 运行目录（每次任务创建，1天后删）
OUTPUT_DIR = os.path.join(BASE_DIR, 'output')        # 服务输出

# 运行目录保留时间（秒）
RUN_TTL_SECONDS = 86400 * 3  # 3 天（2026-10-26 老大定：孤儿产物 3 天后自动清理）

# HTTP 服务
HTTP_HOST = '0.0.0.0'
HTTP_PORT = 8090

# 米家开机：XDN 开机卡 device 名（环境变量注入，含设备 ID）
XDN_POWER_DEVICE = os.environ.get('XDN_POWER_DEVICE', '')
XDN_POWER_HOME = os.environ.get('XDN_POWER_HOME', '')
