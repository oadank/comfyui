# ComfyUI 稳定服务（本地代理 + XDN 远程调度）

本机 ComfyUI 控制服务：常驻监视 XDN 远程 ComfyUI 状态 + 待机 + 任务触发开机 + 生图/生视频 + 目录管理。

- 地址：`http://<本机>:8090`（nssm 服务 `comfyui`）
- 远程 XDN ComfyUI：`http://100.119.140.33:8000`（真实生成引擎，Tailscale 网内）
- 模型推理走 XDN 的 ComfyUI；反推提示词走本机 LiteLLM (127.0.0.1:4000)

## 环境变量（nssm AppEnvironmentExtra 注入，不入库）

| 变量 | 用途 |
|---|---|
| `XDN_PASS` | XDN SSH 密码（config.py 读取） |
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
