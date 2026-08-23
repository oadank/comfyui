# ComfyUI 稳定服务（本地代理 + XDN 远程调度）

本机 ComfyUI 控制服务：常驻监视 XDN 远程 ComfyUI 状态 + 待机 + 任务触发开机 + 生图/生视频 + 目录管理。

- 地址：`http://<本机>:8090`（nssm 服务 `comfyui`）
- 远程 XDN ComfyUI：由环境变量 `COMFY_URL` 指定（真实生成引擎，Tailscale 网内）
- 模型推理走 XDN 的 ComfyUI；反推提示词走本机 LiteLLM (127.0.0.1:4000)

## 环境变量（nssm AppEnvironmentExtra 注入，不入库）

| 变量 | 用途 |
|---|---|
| `XDN_HOST` | XDN 主机地址（Tailscale 内网 IP） |
| `XDN_USER` | XDN SSH 用户名 |
| `XDN_PASS` | XDN SSH 密码 |
| `XDN_PORT` | SSH 端口（默认 22） |
| `COMFY_URL` | XDN ComfyUI 服务地址 |
| `COMFY_INPUT_DIR` | XDN ComfyUI input 目录 |
| `XDN_OUTPUT_SVC_DIR` | XDN ComfyUI output\\Svc 目录 |
| `XDN_LORAS_DIR` | XDN ComfyUI models\\loras 目录 |
| `XDN_POWER_DID` | 米家开机卡设备 ID |
| `XDN_PLUG_DID` | 米家插座设备 ID |
| `XDN_POWER_DEVICE` | 米家开机卡设备名 |
| `XDN_POWER_HOME` | 米家家庭名 |
| `LITELLM_API_KEY` | 本机 LiteLLM master key（server.py 反推提示词用） |

## 结构

- `server.py` — HTTP 服务 + 前端页面（内嵌）
- `config.py` — 配置（敏感值走环境变量）
- `xdn_client.py` — XDN SSH 长连接 / 状态监视 / ComfyUI 代理
- `power.py` — 米家开机卡控制（复用 `C:\D\opt\miot-mcp` 的 adapter）
- `template_engine.py` — 工作流模板引擎
- `templates/` — 生图/生视频工作流模板

## 运维

- 服务：`nssm restart comfyui`
- 日志：`C:\D\opt\comfyui\logs\comfyui-service.out.log` / `.err.log`
