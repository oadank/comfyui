# config.py - ComfyUI 稳定服务配置
import os
import json

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# XDN SSH 信息（⚠️ 内网拓扑/凭据一律从环境变量读，勿硬编码；nssm AppEnvironmentExtra 注入）
XDN_HOST = os.environ.get('XDN_HOST', '')
XDN_USER = os.environ.get('XDN_USER', '')
XDN_PASS = os.environ.get('XDN_PASS', '')
XDN_PORT = int(os.environ.get('XDN_PORT', '22'))

# ComfyUI（XDN 远程）
COMFY_URL = os.environ.get('COMFY_URL', '')
COMFY_INPUT_DIR = os.environ.get('COMFY_INPUT_DIR', '')   # XDN 上 ComfyUI input 目录（上传首帧/参考图）
XDN_OUTPUT_SVC_DIR = os.environ.get('XDN_OUTPUT_SVC_DIR', '')  # XDN 上 ComfyUI output\Svc（已生成图目录）
XDN_LORAS_DIR = os.environ.get('XDN_LORAS_DIR', '')            # XDN 上 ComfyUI models\loras 目录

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
RUN_TTL_SECONDS = 86400  # 1 天

# HTTP 服务
HTTP_HOST = '0.0.0.0'
HTTP_PORT = 8090

# 米家开机：XDN 开机卡 device 名（环境变量注入，含设备 ID）
XDN_POWER_DEVICE = os.environ.get('XDN_POWER_DEVICE', '')
XDN_POWER_HOME = os.environ.get('XDN_POWER_HOME', '')
