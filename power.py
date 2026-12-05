# power.py - 米家开机卡控制（复用 miot-mcp 登录态 + adapter）
import sys
import asyncio
import time

MIOT_MCP_DIR = r'C:\D\opt\miot-mcp'
if MIOT_MCP_DIR not in sys.path:
    sys.path.insert(0, MIOT_MCP_DIR)
# mijiaAPI 装在 miot-mcp 自己的 venv 里
MIOT_VENV_SP = r'C:\D\opt\miot-mcp\venv\Lib\site-packages'
if MIOT_VENV_SP not in sys.path:
    sys.path.insert(0, MIOT_VENV_SP)

# 设备 DID（环境变量注入，勿硬编码；nssm AppEnvironmentExtra 提供 XDN_POWER_DID/XDN_PLUG_DID）
import os as _os
XDN_POWER_DID = _os.environ.get('XDN_POWER_DID', '')   # 城市之光·「电脑」开机卡（lemesh.switch.sw0a04）
XDN_PLUG_DID = _os.environ.get('XDN_PLUG_DID', '')     # 电脑插座（zimi.plug.zncz01）

# adapter 内部用 `from config.mijia_config import ...`，而本服务已 import config（comfyui 的 config.py）
# 同名冲突：加载 adapter 前，临时把 sys.modules['config'] 移除，让 Python 按 sys.path 重新解析到 miot 的 config 包
_ORIG_CONFIG = None
_ADAPTER_CACHE = None   # 缓存 adapter + 设备，避免每次全量 discover
import threading
_MIJIA_LOCK = threading.Lock()   # 建连互斥：只允许一个线程建连，其余等待/复用，防并发各自建连
_LAST_CONNECT_FAIL = 0.0         # 最近一次建连失败时间（冷却期内不重试，快速失败）
_CONNECT_TIMEOUT = 15.0         # 建连+发现设备总超时（XDN 离线/米家云无响应时防永久卡死）
_CONNECT_COOLDOWN = 10.0        # 建连失败后的冷却秒数

def _ensure_mijia_loaded():
    """确保 miot-mcp 的 config 包可用（解决与 comfyui config.py 同名冲突）"""
    global _ORIG_CONFIG
    if _ORIG_CONFIG is not None:
        return
    import importlib
    _ORIG_CONFIG = sys.modules.get('config')
    # 移除已加载的 comfyui config，强制重新解析（miot-mcp 在 sys.path[0]）
    if 'config' in sys.modules:
        del sys.modules['config']
    try:
        importlib.import_module('config.mijia_config')
    except Exception:
        pass
    # 恢复 comfyui 的 config（server.py 依赖它）
    if _ORIG_CONFIG is not None:
        sys.modules['config'] = _ORIG_CONFIG


def _mijia_connect_sync(a):
    """同步执行 connect + discover_devices（在 to_thread 线程池里跑，防阻塞事件循环）。
    注意：adapter 的 connect/discover 内部是同步云 API 调用（mijiaAPI），
    米家云无响应时会无限阻塞——必须用 to_thread + wait_for 才能真超时。"""
    async def _inner():
        ok = await a.connect()
        if not ok:
            raise RuntimeError('米家连接失败')
        return await a.discover_devices()
    return asyncio.run(_inner())


async def _get_power_device():
    """获取 XDN 开机卡设备。复用 _get_mijia_context 的缓存/锁/冷却，避免重复建连与并发卡死"""
    a, by_did = await _get_mijia_context()
    d = by_did.get(XDN_POWER_DID)
    if d is None:
        raise RuntimeError('未找到 XDN 开机卡')
    return a, d


async def _get_mijia_context():
    """获取（adapter, {did: device}），带缓存复用连接。
    建连互斥 + 失败冷却：防止并发各自建连、防止失败后每个请求都重试卡死"""
    global _ADAPTER_CACHE, _LAST_CONNECT_FAIL
    _ensure_mijia_loaded()
    if _ADAPTER_CACHE is not None:
        return _ADAPTER_CACHE
    if not _MIJIA_LOCK.acquire(timeout=_CONNECT_TIMEOUT):
        raise RuntimeError('米家建连锁等待超时')
    try:
        if _ADAPTER_CACHE is not None:  # 双重检查：锁内可能已被别的线程建好
            return _ADAPTER_CACHE
        now = time.time()
        if now - _LAST_CONNECT_FAIL < _CONNECT_COOLDOWN:
            raise RuntimeError('米家建连失败冷却中（%.0fs 后重试）' % (_CONNECT_COOLDOWN - (now - _LAST_CONNECT_FAIL)))
        # [2026-11-23] 凭据文件被多进程共用（8090 + 6 个 miot-mcp mcp_server），
        # 任一进程刷新 token 落盘的瞬间，别的进程 open('r') 会撞 Windows 共享冲突，
        # 报 [Errno 13] Permission denied。这是瞬时锁，短退避重试即可穿过，不该当致命错。
        from adapter.mijia_adapter import MijiaAdapter
        a = None
        devs = None
        conn_err = None
        for _attempt in range(4):
            a = MijiaAdapter()
            try:
                devs = await asyncio.wait_for(
                    asyncio.to_thread(_mijia_connect_sync, a),
                    timeout=_CONNECT_TIMEOUT)
                conn_err = None
                break
            except Exception as e:
                conn_err = e
                try:
                    await a.disconnect()
                except Exception:
                    pass
                msg = str(e)
                transient = ('Permission denied' in msg or 'Errno 13' in msg
                             or 'being used by another process' in msg)
                if transient and _attempt < 3:
                    await asyncio.sleep(0.5 * (_attempt + 1))
                    continue
                _LAST_CONNECT_FAIL = time.time()
                raise RuntimeError(f'米家建连超时/失败: {e}') from e
        if conn_err is not None:
            _LAST_CONNECT_FAIL = time.time()
            raise RuntimeError(f'米家建连超时/失败: {conn_err}') from conn_err
        by_did = {getattr(d, 'did', ''): d for d in devs}
        _ADAPTER_CACHE = (a, by_did)
        return _ADAPTER_CACHE
    finally:
        _MIJIA_LOCK.release()


async def xdn_is_on() -> bool:
    """查米家开机卡 power 状态：True=XDN 开机，False=关机。异常时返回 None"""
    try:
        adapter, dev = await _get_power_device()
        try:
            v = dev.get('on')
            return bool(v)
        finally:
            try:
                await adapter.disconnect()
            except Exception:
                pass
    except Exception as e:
        print(f'[power] 状态查询失败: {e}', flush=True)
        return None


async def xdn_mijia_status() -> dict:
    """返回 XDN 米家电源状态：开机卡 on/off + 插座开关/功率/累计用电"""
    result = {'ok': False, 'power_on': None, 'plug_on': None,
              'power_w': None, 'total_kwh': None, 'work_min': None, 'error': ''}
    try:
        a, by_did = await _get_mijia_context()
        # 开机卡状态
        dev = by_did.get(XDN_POWER_DID)
        if dev is not None:
            try:
                result['power_on'] = bool(dev.get('on'))
            except Exception:
                pass
        # 插座：主开关（on-2 siid2 piid1）+ 功率（electric-power-3 单位 0.01W）+ 累计用电
        plug = by_did.get(XDN_PLUG_DID)
        if plug is not None:
            try:
                result['plug_on'] = bool(plug.get('on-2'))  # 主开关状态
            except Exception:
                pass
            try:
                v = plug.get('electric-power-3')  # 0.01W 精度
                if v is not None:
                    result['power_w'] = round(float(v) / 100.0, 2)
            except Exception:
                pass
            try:
                v = plug.get('power-consumption')  # 累计耗电量（0.01kWh）
                if v is not None:
                    result['total_kwh'] = float(v) / 100.0
            except Exception:
                pass
            try:
                v = plug.get('working-time')  # 已工作时间（分钟）
                if v is not None:
                    result['work_min'] = int(v)
            except Exception:
                pass
        result['ok'] = True
    except Exception as e:
        result['error'] = str(e)
        # 连接失败时清缓存，下次重连
        global _ADAPTER_CACHE
        _ADAPTER_CACHE = None
    return result


async def xdn_power_stats() -> dict:
    """查插座用电统计：今日/昨日/本月（stat_day_v3 + stat_month_v3，单位 0.01kWh）"""
    result = {'ok': False, 'today_kwh': None, 'yesterday_kwh': None,
              'month_kwh': None, 'month_start': None, 'error': ''}
    try:
        _ensure_mijia_loaded()
        from adapter.mijia_adapter import MijiaAdapter
        a = MijiaAdapter()
        ok = await a.connect()
        if not ok:
            result['error'] = '米家连接失败'
            return result
        try:
            api = a._api
            did = XDN_PLUG_DID
            now = int(time.time())
            # 今日 + 昨日（按天）
            day = api.get_statistics({
                'did': did, 'key': '3.2', 'data_type': 'stat_day_v3',
                'limit': 3,
                'time_start': now - 24*3600*3,
                'time_end': now,
            })
            days = {}
            for item in day or []:
                try:
                    v = eval(item['value'])[0]
                    ts = item['time']
                    d = time.strftime('%Y-%m-%d', time.localtime(ts))
                    days[d] = v
                except Exception:
                    pass
            today = time.strftime('%Y-%m-%d')
            yest = time.strftime('%Y-%m-%d', time.localtime(now - 24*3600))
            if today in days:
                result['today_kwh'] = round(days[today] * 0.01, 2)
            if yest in days:
                result['yesterday_kwh'] = round(days[yest] * 0.01, 2)
            # 本月（stat_month_v3，value = 月初至今累计 0.01kWh）
            mon = api.get_statistics({
                'did': did, 'key': '3.2', 'data_type': 'stat_month_v3',
                'limit': 2,
                'time_start': now - 24*3600*40,
                'time_end': now,
            })
            for item in mon or []:
                try:
                    v = eval(item['value'])[0]
                    ts = item['time']
                    # 找到当前月的记录（time 是月初）
                    if time.strftime('%Y-%m', time.localtime(ts)) == time.strftime('%Y-%m'):
                        result['month_kwh'] = round(v * 0.01, 2)
                        result['month_start'] = time.strftime('%m-%d', time.localtime(ts))
                except Exception:
                    pass
            result['ok'] = True
        finally:
            try:
                await a.disconnect()
            except Exception:
                pass
    except Exception as e:
        result['error'] = str(e)
    return result


async def xdn_power_on() -> bool:
    """XDN 开机（米家开机卡）"""
    adapter, dev = await _get_power_device()
    try:
        dev.set('on', True)
        return True
    except Exception as e:
        print(f'[power] 开机失败: {e}', flush=True)
        return False
    finally:
        try:
            await adapter.disconnect()
        except Exception:
            pass


async def xdn_power_off() -> bool:
    adapter, dev = await _get_power_device()
    try:
        dev.set('on', False)
        return True
    except Exception as e:
        print(f'[power] 关机失败: {e}', flush=True)
        return False
    finally:
        try:
            await adapter.disconnect()
        except Exception:
            pass


if __name__ == '__main__':
    action = sys.argv[1] if len(sys.argv) > 1 else 'on'
    if action == 'on':
        r = asyncio.run(xdn_power_on())
        print('XDN 开机指令结果:', r)
    elif action == 'off':
        r = asyncio.run(xdn_power_off())
        print('XDN 关机指令结果:', r)
    elif action == 'status':
        r = asyncio.run(xdn_is_on())
        print('XDN 电源状态:', r)
    elif action == 'mijia':
        r = asyncio.run(xdn_mijia_status())
        print('XDN 米家状态:', r)
    elif action == 'stats':
        r = asyncio.run(xdn_power_stats())
        print('XDN 用电统计:', r)
