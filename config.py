# config.py - ComfyUI 稳定服务配置
import os
import json

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# XDN SSH 信息（⚠️ 密码从环境变量读，勿硬编码；nssm AppEnvironmentExtra 注入 XDN_PASS）
XDN_HOST = '100.119.140.33'
XDN_USER = 'oadan'
XDN_PASS = os.environ.get('XDN_PASS', '')
XDN_PORT = 22

# ComfyUI
COMFY_URL = 'http://100.119.140.33:8000'
COMFY_INPUT_DIR = r'D:\ComfyUI\ComfyUI\input'  # XDN 上 ComfyUI input 目录（上传首帧/参考图）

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

# 米家开机：XDN 开机卡 device 名
XDN_POWER_DEVICE = '电脑'   # 城市之光·开机卡（lemesh.switch.sw0a04）
XDN_POWER_HOME = '城市之光'
