# 8090 ComfyUI 网关对接 XDB(Debian) 后端 · 前期勘察报告

- **勘察日期**：2026-10-25
- **勘察范围**：`server.py`（4355 行，全文）、`config.py`、`xdn_client.py`（576 行）、`power.py`、`template_engine.py`（grep 无硬编码）、`templates/*.json`（19 个模板）、nssm 服务配置（注册表只读查询）
- **性质**：纯只读勘察。**未修改任何代码、未改任何配置、未重启任何服务。** 本文档中的命令均为后续实施时的操作建议，本次均未执行。

---

## 0. 一句话结论

| # | 维度 | 结论 |
|---|---|---|
| 1 | **总体可行性** | 可行。网关与后端之间实际只有 **四条通道**：① HTTP（`COMFY_URL`）② SFTP 上传（paramiko）③ SSH 执行远端命令（powershell/nssm）④ 米家电源（power.py）。**①② 天然跨平台，改 nssm 环境变量即可指向 XDB；③④ 写死了 Windows/nssm/XDN 这台机器，是全部必改代码点** |
| 2 | **必改代码量** | 小而集中：**7 处 SSH 远端命令**（powershell×6 + nssm×1）、**2 个米家耦合函数**（`ensure_xdn_ready` / `xdn_is_offline` 的异常路径）、**8 个模板 + xdn_client.py 3 处带 `\` 的模型路径**、3 处死代码/硬编码文案。全是函数级小改，无架构重写 |
| 3 | **最大风险** | ① 环境变量是**单后端设计**（`XDN_*` 只有一套），"同时服务 XDN+XDB"需要引入后端抽象，是开工前必须定的决策点；② **8 个模板里的 `MINIMAX-H3\…`、`z_image\…` 反斜杠模型路径在 Linux ComfyUI 上必然失效**（Linux 下 `\` 不是路径分隔符）；③ XDB 侧模型/自定义节点不齐会导致提交即 400，需按 §4 清单核对 |
| 4 | **零改动部分** | 约 20 个纯本地路由（`/output` `/tasks` `/clip*` `/prompt_hist` `/templates` `/v1/models` `/file_info` 等）、litellm 代理、agnes 反推、ffmpeg 转码（跑在网关本机）——完全不受后端切换影响 |
| 5 | **回退基础** | 代码在 git，**但当前工作区有未提交改动（server.py / xdn_client.py / template_engine.py / 1 个模板）——动工前必须先打基线 commit**；配置回退 = 恢复 nssm `AppEnvironmentExtra` + 重启服务，备份命令见 §5.0 |

---

## 1. 现状速览

### 1.1 拓扑

```
BeefTV / CDTV / 魔哈(moha) / Toonflow / 网页控制台
        │  http://<网关>:8090
        ▼
┌─ Windows 网关（本机）────────────────────────┐
│ nssm 服务 comfyui                            │
│   venv\Scripts\python.exe server.py  (:8090) │
│   ├─ 通道① HTTP → COMFY_URL (XDN :8000)      │
│   ├─ 通道② SFTP → XDN:22 (paramiko 上传图)   │
│   ├─ 通道③ SSH exec → XDN (powershell/nssm)  │
│   ├─ 通道④ 米家云 → XDN 开机卡/插座 (power.py)│
│   └─ 本地依赖: litellm:4000 / agnes 视觉 /   │
│      ffmpeg / miot-mcp(C:\D\opt\miot-mcp)    │
└──────────────────────────────────────────────┘
        目标：通道①②③ 可指向 XDB(Debian 13, 100.121.146.75:8188, /opt/ComfyUI)
```

### 1.2 nssm 当前注入的环境变量（AppEnvironmentExtra，实测值，密码略）

| 变量 | 当前值（指向 XDN） | 接 XDB 时应改为 |
|---|---|---|
| `COMFY_URL` | `http://100.119.140.33:8000` | `http://100.121.146.75:8188` |
| `XDN_HOST` | `100.119.140.33` | `100.121.146.75` |
| `XDN_USER` / `XDN_PASS` / `XDN_PORT` | `oadan` / （略）/ `22` | XDB 的 SSH 账号 / 密码 / 22 |
| `COMFY_INPUT_DIR` | `D:\ComfyUI\ComfyUI\input` | `/opt/ComfyUI/input`（POSIX 路径） |
| `XDN_OUTPUT_SVC_DIR` | `D:\ComfyUI\ComfyUI\output\Svc` | `/opt/ComfyUI/output/Svc`（或 XDB 实际 output 子目录） |
| `XDN_LORAS_DIR` | `D:\ComfyUI\ComfyUI\models\loras` | XDB 的 loras 映射路径（extra_model_paths.yaml 中配置） |
| `XDN_POWER_DID` / `XDN_PLUG_DID` / `XDN_POWER_DEVICE` / `XDN_POWER_HOME` | XDN 的米家设备 | **XDB 无米家开机卡——这 4 个变量对 XDB 无意义**（见 §2.8 决策点） |
| `LITELLM_API_KEY` | `sk-200418` | 不变（本机 litellm） |

> 代码读取侧（config.py）全部走 `os.environ.get`，无需改 config.py；**单套变量的单后端假设是全部规划的前提**（§5.0 决策点）。

---

## 2. 任务 1：跨平台风险点清点

按"坏的方式"分 8 组（A–H）。**A、B、H 三组是 Linux 后端下必坏/必语义错乱的；C–G 是硬编码与 Windows 依赖，其中不少只影响网关本机、不随后端切换而坏，但一并清点。**

### 2.1 A 组：SSH 远端执行 Windows 命令 —— Linux 后端下**必坏，必须改代码**

| 行号 | 代码片段 | 用途 | 在 Linux 后端下为什么会坏 | 建议改法 |
|---|---|---|---|---|
| server.py:2407 | `powershell -NoProfile -Command "Copy-Item {XDN_OUTPUT_SVC_DIR}\{img} {COMFY_INPUT_DIR}\{img} -Force; Test-Path …"` | `_handle_video` 里 `_prepare_image` 的兜底：本地 runs 找不到历史图时，从远端 output/Svc 拷到远端 input | XDB 没有 powershell，命令直接报错；路径 `\` 拼接在 POSIX 下错误；`Test-Path` 输出 `True/False` 的判定也不成立 | 换 `cp -f '<src>' '<dst>' && test -f '<dst>'`；路径改用 `/` 拼接；或干脆改用 SFTP get+put（与 `upload_to_xdn` 同通道，天然跨平台） |
| server.py:2486 | `powershell … Get-ChildItem {XDN_OUTPUT_SVC_DIR} -Filter *.png \| Sort-Object LastWriteTime …` | `POST /list_images`：列远端最近 30 张生成图 | 同上，无 powershell | `ls -t <dir>/*.png \| head -30 \| xargs -n1 basename` 或 `find <dir> -maxdepth 1 -name '*.png' -printf '%T@ %f\n' \| sort -rn \| head -30` |
| server.py:2506-2508 | `powershell … Get-ChildItem {XDN_LORAS_DIR} -Directory \| … *.safetensors` | `POST /list_loras`：按子目录分组列 lora | 同上 | `find <loras_dir> -mindepth 2 -name '*.safetensors' -printf '%h\|%f\n'` 后按目录分组（输出格式对齐现有 `dir\|file` 解析） |
| xdn_client.py:193-197 | `powershell … Get-CimInstance Win32_Processor / Win32_ComputerSystem / Win32_OperatingSystem / $env:COMPUTERNAME` | `_collect_hardware`：一次性采集远端 CPU/内存/OS/主机名 | 命令失败（不致命，state 里这些字段留 None，网页"硬件配置"卡片显示 `-`） | Linux 等价：`lscpu \| grep 'Model name'`、`free -g`、`. /etc/os-release && echo $PRETTY_NAME`、`hostname`、`awk '{print $1}' /proc/uptime` |
| xdn_client.py:214 | `powershell … LastBootUpTime …` | `refresh_boottime`：开机时长（网页"已开机 X 分钟"） | 同上，失败被 `except` 吞掉，开机时长回退为本地记录 | `awk '{print int($1)}' /proc/uptime` |
| xdn_client.py:236-240 | `powershell … Win32_PerfFormattedData_PerfOS_Processor … FreePhysicalMemory …` | `get_resources`：实时 CPU/内存占用（`GET /resources`） | 同上；**`/resources` 直接返回 ok=False** | `top -bn1 \| grep 'Cpu(s)'` 或读 `/proc/stat` 两次采样；内存用 `free \| awk '/Mem:/{printf "%.1f", $3/$2*100}'` |
| xdn_client.py:287 | `nssm restart comfyui` | `restart_comfyui`：`POST /restart_comfyui` | XDB 是 systemd，没有 nssm；命令失败返回 `{'ok': False, 'error': …}` | 改 `systemctl restart <XDB 的 unit 名>`（unit 名待确认，见 §4.5）；若 SSH 账号无 sudo 权限则需配 sudoers（§4.3） |

> 顺带：`nvidia-smi` 两处（xdn_client.py:160、:247）**跨平台没问题**，XDB 上同样可用，无需改。

### 2.2 B 组：工作流载荷里的反斜杠模型路径 —— Linux ComfyUI 上**必失效，必须改**

Linux 下 `\` 是文件名的普通字符而非分隔符，ComfyUI 按"文件名列表精确匹配"找模型，`MINIMAX-H3\model.safetensors` 匹配不到 `MINIMAX-H3/model.safetensors` → 提交 `/prompt` 即节点校验失败（400 / missing node input）。

| 行号 | 代码片段 | 用途 | 在 Linux 后端下为什么会坏 | 建议改法 |
|---|---|---|---|---|
| xdn_client.py:466 | `"unet_name": "MINIMAX-H3\\minimax_h3_fl2va_pruned_int8_convrot.safetensors"` | `gen_video`（`/video`、`/v1/videos`、Ark 兼容层都走它）手工组图的 H3 unet | 反斜杠子目录名匹配失败 | 改 `MINIMAX-H3/minimax_h3_fl2va_pruned_int8_convrot.safetensors`，且与 XDB 挂载里的实际子目录名核对 |
| xdn_client.py:521 | 同上（`gen_video_ref2v` 参考复刻） | 同上 | 同上 | 同上 |
| xdn_client.py:429 | `"unet_name": "z_image\\z_image_turbo_bf16.safetensors"` | `gen_image`（当前路由未调用，但属同一雷区） | 同上 | 同上；或确认 XDB 上模型平铺无子目录则去掉前缀 |
| xdn_client.py:471 | `"vae_name": "minimax_h3_video_vae_fp16.safetensors"` | `gen_video` 的视频 VAE | 与模板不一致（模板用的是 `minimax_h3_video_vae_int8_convrot.safetensors`）——XDB 两侧都得有，或统一成一份 | 与模板统一成一个文件名，减少 XDB 侧双份维护 |
| templates/ ×8 | `MINIMAX-H3\\minimax_h3_fl2va_pruned_int8_convrot.safetensors`（TE-H3-8step、minimax_h3 系列 5 个视频模板）<br>`z_image\\z_image_turbo_bf16.safetensors`（Z-IMAGE 文生图/反推 2 个） | 所有生图/生视频模板的 widgets_values | 同上，模板原样提交到 XDB 必失败 | 模板里 `\` 批量替换为 `/`（8 个文件、两类前缀，一次 sed 级小改）；**不要**在 XDB 上造带 `\` 的真实文件名来绕过 |
| templates/ 其余 | widgets_values 里其余模型名（qwen_image_2.1_int8_convrot、qwen3vl_32b_nvfp4、rife49、音乐模板 14 个模型等，完整清单见 §4.4） | 模型文件名本身不带 `\` | 名字若与 XDB 挂载不一致 → 找不到模型 | 逐一与 XDB `extra_model_paths.yaml` 映射出的文件名核对 |

### 2.3 C 组：硬编码 `127.0.0.1:8090`（拼进返回给前端的 URL）

| 行号 | 代码片段 | 用途 | 在 Linux 后端下为什么会坏 | 建议改法 |
|---|---|---|---|---|
| server.py:926 | `url = 'http://127.0.0.1:8090/output/' + quote(name)` | `GET /v1/videos/{f}` 回给 BeefTV 的下载地址 | **换 XDB 本身不坏**（8090 还在网关机上，BeefTV/CDTV 与它同机，注释 915-916 行明说）。真正的问题：客户端只要不在网关本机（比如未来跑在 XDB 或别的机器上）就取不到文件 | 收敛到一个 `PUBLIC_BASE_URL` 环境变量（默认 `http://127.0.0.1:8090`），三处一起换 |
| server.py:1714 | `'audio_url': 'http://127.0.0.1:8090/output/' + …` | voice_design 回给 CDTV 的试听地址 | 同上 | 同上 |
| server.py:2335 | `job['video_url'] = 'http://127.0.0.1:8090/output/' + …` | Ark 视频任务轮询回给 CDTV 的成片地址 | 同上 | 同上 |

> server.py:1014 的 `127.0.0.1:8090` 是注释（CDTV apiUrl 说明），无风险，仅记录。

### 2.4 D 组：含 `:8000` 的字符串（含死代码）

| 行号 | 代码片段 | 用途 | 在 Linux 后端下为什么会坏 | 建议改法 |
|---|---|---|---|---|
| server.py:1330 | `wf_dir = os.path.join(os.path.dirname(config.COMFY_URL.replace('http://','').split(':')[0].replace('/','')), '')` | `_handle_openai_audio` 里一段**死代码**：从 COMFY_URL 硬凑目录名，`wf_dir` 算完从未使用 | 不直接坏，但依赖 COMFY_URL 格式，且纯属遗留垃圾 | 删除（连同下行的注释误导） |
| server.py:1336 | `wf_url = config.COMFY_URL.replace(':8000', ':8000') + '/user/default/workflows/音乐/' + tpl` | 同函数内**no-op replace 死代码**（`:8000`→`:8000` 什么都没换），`wf_url` 也从未使用 | 不直接坏；但它是"曾想按端口改写 URL"的残迹，XDB 端口是 8188，谁要是"修好"这个 replace 就埋雷 | 删除 |
| server.py:1338 | `f'template not found: {tpl}. Use ComfyUI UI at 100.119.140.33:8000 for music generation.'` | 模板缺失时的 500 错误文案 | XDN IP+端口硬编码，接 XDB 后文案指错机器 | 改成动态 `config.COMFY_URL`（或干脆删 IP） |
| server.py:768 | `# …避免直连 :8000 等 30s…` | 注释 | 无风险，仅记录 | 顺手改注释即可 |

### 2.5 E 组：paramiko 远端操作与远端路径拼接

| 行号 | 代码片段 | 用途 | 在 Linux 后端下为什么会坏 | 建议改法 |
|---|---|---|---|---|
| server.py:432-442 `upload_to_xdn` | `remote_path = os.path.join(config.COMFY_INPUT_DIR, remote_name).replace('\\','/')` | SFTP 上传首帧/参考图（`/generate`、`/video`、`/v1/images/edits`、Ark 兼容层共用） | **不坏**——`.replace('\\','/')` 已经兜住了 Windows 端 `os.path.join` 产生的反斜杠；前提是 `COMFY_INPUT_DIR` 的值换成 POSIX 绝对路径（如 `/opt/ComfyUI/input`） | 无需改代码；只换环境变量值。测试时确认上传后 XDB 上文件落点正确 |
| server.py:437 | `c.connect(config.XDN_HOST, port=config.XDN_PORT, username=…, password=…)` | paramiko 密码认证 | **不坏**——Debian sshd 密码认证可用；需 XDB 侧开密码登录或后续改密钥（§4.3） | 无需改代码 |
| server.py:2407 | `f'…{config.XDN_OUTPUT_SVC_DIR}\\{img_name} {config.COMFY_INPUT_DIR}\\{img_name}…'` | （同 A 组第一行）内联 `\\` 拼接远端路径 | POSIX 下拼出 `D:\…\output\Svc\x.png` 式废路径 | 改 `/` 拼接或 f-string 内用变量统一 POSIX 化 |
| server.py:1854 | `cands.append(os.path.join(config.COMFY_INPUT_DIR, p))` | `/read_file`：把**远端** input 目录当**本机**路径探测 | 既有怪癖：XDN 模式下这条 fallback 在网关机上本来就几乎永远 miss；XDB 下 `/opt/ComfyUI/input/xxx` 在 Windows 网关上同样不存在 | 保留无害；若要真正支持"读后端 input 里的图"，应走 HTTP `/view?type=input` 而不是本地路径 |
| xdn_client.py:38-45 | `paramiko.SSHClient()` + `connect(config.XDN_HOST…)` + keepalive 30s | SSH 长连接（监视线程、资源采集、restart） | **不坏**——paramiko 本身跨平台 | 无需改代码 |

### 2.6 F 组：subprocess / 本地 Windows 命令（跑在网关本机，**不随后端切换而坏**，但硬编码要记录）

| 行号 | 代码片段 | 用途 | 说明 | 建议改法 |
|---|---|---|---|---|
| server.py:1539-1560 | `_sp.run([ff, '-y', '-i', _in, …])`（`shutil.which('ffmpeg')` 优先） | `/v1/audio/speech` 按客户端要求转码 mp3/wav | 跑在网关本机，XDB 后端不受影响 | 不必改 |
| server.py:1541 | `ff = _sh.which('ffmpeg') or r'C:\Users\oadan\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe'` | ffmpeg 兜底路径 | **C:\ 硬编码**；网关在 Windows 上跑就有效，但一旦网关迁移即失效 | 可下沉为环境变量 `FFMPEG_PATH`（低优先级，顺手改） |
| server.py:1696-1708 | 同上（voice_design 转 mp3） | CDTV 试听音频 hex 转码 | 同上 | 同上 |
| server.py:1699 | 同款 `C:\Users\oadan\…\ffmpeg.exe` 兜底 | 同上 | 同上 | 同上 |
| server.py:1156 | `'http://127.0.0.1:4000/v1/chat/completions'` | `/v1/chat/completions` 转发本机 litellm | 本机服务硬编码，与后端无关；litellm 挂了这条路由才坏 | 可环境变量化（顺手改，非必须） |
| server.py:1728 | `N5105 = 'http://100.110.110.12:8081/v1/images/generations'` | `/v1/images/generations` 的 agnes 分支转发另一台机器 | 与 XDN/XDB 无关的第三方上游硬编码；本报告仅记录（未来做多后端路由时的既有先例） | 记录在案，本次不动 |

### 2.7 G 组：Windows 特性依赖（网关本机）

| 行号 | 代码片段 | 用途 | 说明 | 建议改法 |
|---|---|---|---|---|
| server.py:4289-4315 | `ctypes.WinDLL('kernel32')` + `CreateMutexW('Global\\ComfyUISvc_Singleton')` | 单实例锁（防手动 py 双开顶爆 XDN sshd） | 网关继续跑 Windows 则**不影响**；且代码有异常降级（抛异常→无锁运行），即便将来网关上 Linux 也不会卡死启动 | 不必改；若将来网关迁 Linux 再加 `fcntl`/文件锁分支 |
| power.py:6,10 | `MIOT_MCP_DIR = r'C:\D\opt\miot-mcp'`、`MIOT_VENV_SP = r'C:\D\opt\miot-mcp\venv\Lib\site-packages'` | 米家 adapter 的本地路径 | 网关本机路径，与后端无关 | 不必改 |
| server.py:1887/1931 | `if p.startswith('\\\\')`（拒绝 UNC 路径） | `/list_files`、`/file_info` 的入参校验 | Windows 盘符/UNC 语义；Toonflow 在 Windows 上用，正常 | 不必改（若 XDB 上也有 Toonflow 类客户端打过来，POSIX 绝对路径以 `/` 开头，能过 `os.path.isabs` 校验，基本兼容） |
| 编码 | 全文 JSON 读写均显式 `encoding='utf-8'`；远端输出 `decode('utf-8', errors='replace')` | — | **无 gbk/cp936 依赖**，比预想干净；XDB 上 utf-8 是默认，无编码雷 | 无需改 |
| 文件锁 | 无 `msvcrt`/`filelock` 依赖；并发控制用 `threading.Lock` | — | 无 Windows 文件锁依赖 | 无需改 |

### 2.8 H 组：语义耦合"XDN 这台机器"——最隐蔽的一组，**必须改代码或做决策**

命令本身跨平台没用，这些逻辑把"后端"等同于"XDN 的米家开机卡"：

| 行号 | 代码片段 | 用途 | 换 XDB 后错在哪 | 建议改法 |
|---|---|---|---|---|
| server.py:326-354 `xdn_is_offline()` | SSH 通→在线；SSH 不通→查**米家**（XDN 开机卡）区分"关机/网络问题" | `/queue` `/resources` `/interrupt` `/restart_comfyui` `/list_images` `/list_loras` 的快速 offline 门控 | 探测的是 XDB 的 SSH（对），但 SSH 挂了会去查 **XDN 的**米家卡：XDN 恰好关机 → 误判"后端离线"，实际 XDB 好好的 | 按后端类型分支：XDB 模式下 SSH 不通就报 network error，不碰米家 |
| server.py:357-388 `ensure_xdn_ready()` | ComfyUI 通→直接 OK（**主路径不碰米家**）；不通→查米家→触发**XDN 开机**→轮询 300s | `/generate` `/video` `/v1/videos` Ark、voice_design 的就绪保障 | 常见路径（XDB 在线）没问题；但 XDB 的 ComfyUI 一旦没起来，会去**开 XDN 的机**并白等 300 秒，报错误导 | 同上：XDB 模式跳过米家，直接轮询 ComfyUI 就绪 + 返回明确错误 |
| server.py:775-810 `/mijia`、811-825 `/power_stats`、1030-1039 `/power_on` `/power_off` | power.py 全套（XDN 开机卡/插座 DID 硬语义） | 网页"智能插座/开机卡"卡片与电源按钮 | 这些永远只属于 XDN；接 XDB 后页面显示的是**另一台机器**的电源状态，按钮开关的也是 XDN 的电 | 决策点（§5.0-3）：a) 保持"XDN 电源面板"语义并在页面标注；b) XDB 模式下隐藏/返回 not_supported |
| xdn_client.py:117（注释）+ monitor 线程 | `XDNStatus` 状态机含 ssh/comfyui/gpu/cpu… | `GET /status` | 状态字段本身按 config 指向生效，能工作；仅 A 组的 powershell 采集失败导致字段空 | 状态框架不用动，补 A 组的 Linux 采集命令即可 |
| server.py:1049-1054 `/restart_comfyui` | `nssm restart comfyui`（见 A 组） | 网页"重启 ComfyUI"按钮 | nssm → systemd | A 组已列 |

---

## 3. 任务 2：8090 对外 API 清单与分类

分类口径（前提：nssm 环境变量按 §1.2 换成 XDB 值，XDB 侧 §4 清单就绪）：
- **A 直接可用** —— 什么都不用动
- **B 改配置即可** —— 只换 nssm `AppEnvironmentExtra`
- **C 必须改代码** —— 需改 server.py / xdn_client.py / templates（细分：C1 模板与模型路径、C2 SSH 命令替换、C3 XDN 语义解耦）

### 3.1 A 类：直接可用（21 条）

| Method+Path | 用途 | 依赖 ComfyUI | 依赖 SSH | 备注 |
|---|---|---|---|---|
| GET `/v1/models`、`/models` | OpenAI 风格模型列表（静态写死） | ✗ | ✗ | |
| GET `/`、`/index.html` | 控制台网页 | 仅外链 `__COMFY_URL__` | ✗ | 页面会指向 XDB 的 8188 UI，随配置走，无需改码 |
| GET `/templates` | 模板列表（本地扫描） | ✗ | ✗ | |
| GET `/local_images` | 本地 runs 全部图/视频 | ✗ | ✗ | |
| GET `/tasks` | 任务历史（本地持久化） | ✗ | ✗ | |
| GET `/prompt_hist` | 提示词历史 | ✗ | ✗ | |
| GET `/clip_list`、`/clip/{name}`、DELETE `/clip/{name}` | 剪贴板暂存 | ✗ | ✗ | |
| GET `/output/{name}`、DELETE `/output/{name}` | 产物读写（本地文件） | ✗ | ✗ | |
| GET `/favicon.ico` | 图标 | ✗ | ✗ | |
| GET `/file_info` | 本机磁盘单路径探测（Toonflow） | ✗ | ✗ | 探的是网关机磁盘，与后端无关 |
| POST `/read_file` | 本机图片读取（Toonflow） | ✗ | ✗ | 同上；1854 行的"远端 input 当本地路径"怪癖无害 |
| POST `/list_files` | 本机目录列表（Toonflow） | ✗ | ✗ | |
| POST `/v1/chat/completions` | LLM 代理 → 本机 litellm:4000 | ✗ | ✗ | 与后端无关 |
| POST `/reverse_prompt` | 图片反推 → 远程 agnes 视觉 | ✗ | ✗ | 与后端无关 |
| GET `/v1/videos/{file}` | 视频状态查询（本地文件） | ✗ | ✗ | 926 行 `127.0.0.1:8090` 硬编码见 §2.3 |
| GET `/api/v3/contents/generations/tasks/{id}` | Ark 任务轮询（本地内存表） | ✗ | ✗ | 提交端在 C 类 |
| POST `/tasks/delete`、`/clip_add`、`/prompt_hist` | 本地数据维护 | ✗ | ✗ | |
| OPTIONS `*` | CORS 预检 | ✗ | ✗ | |

### 3.2 B 类：改配置即可（8 条）

| Method+Path | 用途 | 依赖 ComfyUI | 依赖 SSH | 前提条件 |
|---|---|---|---|---|
| GET `/history*`、`/view*` | 透传后端 history/view（魔哈轮询取结果） | ✓ HTTP | ✗ | XDB 8188 可达 |
| POST `/prompt` | 工作流原样转发后端 | ✓ HTTP | ✗ | 客户端自带工作流，节点在 XDB 上得装齐 |
| POST `/free` | 释放显存/内存 | ✓ HTTP | ✗ | |
| POST `/interrupt` | 中断当前任务 | ✓ HTTP | ✗ 门控 | 主体是 HTTP；offline 门控的米家误判属 C3 边缘场景（§2.8），顺手改 |
| POST `/v1/audio/generations` | 音乐生成（yue2/ace/music3/sa3 模板） | ✓ HTTP | ✗ | 音乐模板为 API 格式、模型名无反斜杠（§4.4 清单）；XDB 有模型+音频节点即可 |
| POST `/v1/audio/speech` | 音乐同步版 + ffmpeg 转码 | ✓ HTTP | ✗ | 同上；ffmpeg 在网关本机 |
| POST `/v1/voice_design`、`/v1/m/{model}/voice_design` | CDTV 语音兼容层 | ✓ HTTP + ensure_ready | ✗ | 同上；1714 行 URL 硬编码见 §2.3；ensure_ready 主路径不碰米家 |
| GET `/status` | SSH/comfyui/gpu 状态 | ✓ HTTP | ✓ | SSH 连 XDB 正常；仅 cpu/memory/os/hostname 因 powershell 失败显示 `-`（想补齐属 C2） |

### 3.3 C 类：必须改代码（14 条）

| Method+Path | 用途 | 依赖 ComfyUI | 依赖 SSH | 改什么 |
|---|---|---|---|---|
| GET `/queue` | 队列+进度（网页+前端轮询） | ✓ HTTP+WS | ✓ 门控 | **C3**：`xdn_is_offline` 米家误判（§2.8）；HTTP/WS 主体 B |
| GET `/resources` | CPU/内存/GPU 实时 | ✗ | ✓ | **C2**：powershell → Linux 命令（§2.1） |
| POST `/list_images` | 列远端生成图 | ✗ | ✓ | **C2**：powershell → `ls -t`（§2.1） |
| POST `/list_loras` | 列远端 lora | ✗ | ✓ | **C2**：powershell → `find`（§2.1）；注意前端现已"LoRA 模板内置只读展示"，此路由属半退役，优先级低 |
| POST `/restart_comfyui` | 重启远端 ComfyUI | ✗ | ✓ | **C2**：`nssm` → `systemctl`（§2.1） |
| POST `/v1/images/generations`、`/v1/images/edits` | OpenAI 图像（文生图/编辑/反推重绘） | ✓ HTTP | ✓ SFTP(edits) | **C1**：模板 `z_image\…`、`Z-IMAGE…`、Krea2、QW 模板的模型名与 XDB 挂载核对 + 8 模板反斜杠替换；agnes 分支不受影响 |
| POST `/generate`（legacy + 网页生图/生视频主入口） | 模板生成全链路 | ✓ HTTP | ✓ SFTP+ensure | **C1** 同上（图/视频模板都从这里走）；**C3** ensure 米家解耦 |
| POST `/video` | 视频生成（首尾帧/参考复刻） | ✓ HTTP | ✓ SFTP+ensure | **C1**：`gen_video`/`gen_video_ref2v` 手工 payload 的 `MINIMAX-H3\…`（§2.2）+ 模板；**C2**：`_prepare_image` 兜底 powershell（§2.1）；**C3** ensure |
| POST `/v1/videos`（BeefTV 主入口） | `/video` 的别名归一层 | 同上 | 同上 | 同上（转调 `_handle_video`） |
| POST `/v1/videos/generations` | OpenAI 视频（fire-and-forget） | ✓ HTTP | ✗ | **C1**：minimax_h3 文生视频模板反斜杠/模型名 |
| POST `/api/v3/contents/generations/tasks` | CDTV Ark 视频提交（异步） | ✓ HTTP | ✓ SFTP+ensure | 同 `/video`（内部就是 gen_video / gen_video_ref2v） |
| GET `/mijia`、`/power_stats` | XDN 米家状态/用电 | ✗ | ✗（米家云） | **C3/决策**：XDB 无米家（§5.0-3） |
| POST `/power_on`、`/power_off` | XDN 开关机 | ✗ | ✗（米家云） | **C3/决策**：同上 |

**汇总：46 条路由 = A 21 + B 8 + C 14（其中 C 类的实质改动收敛在 §2.1/§2.2/§2.8 三张表里，约 20 个函数/文件级小改点）。**

---

## 4. 任务 3：XDB（Debian 13）侧准备清单

### 4.1 网络与 ComfyUI 本体

| 项 | 要求 | 验证命令（XDB 本机） |
|---|---|---|
| Tailscale 可达 | 网关能 ping 通 `100.121.146.75`；22、8188 端口开放 | 网关侧：`curl -m 5 http://100.121.146.75:8188/system_stats` |
| ComfyUI 监听 | `--listen 0.0.0.0`（默认 127.0.0.1 则 tailscale IP 访问不到） | `ss -tlnp \| grep 8188` |
| 防火墙 | 若启用 ufw/nftables，放行 tailscale0 入站 8188/22 | `ufw status` |

### 4.2 目录与权限

| 目录 | 用途 | 权限要求 |
|---|---|---|
| `/opt/ComfyUI/input` | SFTP 上传首帧/参考图（`upload_to_xdn` 写 `svc_*.png`） | **SSH 账号可写**（属主或组写权限） |
| `/opt/ComfyUI/output`（含 Svc 子目录） | 生成产物；网关走 HTTP `/view` 拉取，不直接读盘 | ComfyUI 进程可写即可；网关无需磁盘权限 |
| output/Svc 等价目录 | `XDN_OUTPUT_SVC_DIR` 指向它（`/list_images`、`_prepare_image` 兜底用，改代码后生效） | SSH 账号**可读**（ls/find） |
| models/loras（extra_model_paths.yaml 只读挂载） | `/list_loras` 列目录 | SSH 账号**可读**（find 遍历） |
| 模型挂载根 | extra_model_paths.yaml 各类别指向的只读路径 | 只读即可；**关键在挂载内的相对文件名要与模板一致**（§4.4） |

### 4.3 SSH 服务

| 项 | 要求 |
|---|---|
| openssh-server | 已安装运行（Debian 13 默认可装） |
| 认证方式 | 网关 paramiko 用**密码认证**（config.py 现状）：`PasswordAuthentication yes`；更稳妥的做法是后续改造网关支持私钥（本次勘察不改码，先密码跑通） |
| SSH 账号 | 建议专用账号（如 `svc`），只授必要目录权限；也可复用现有账号 |
| sudo（仅 `/restart_comfyui` 需要） | sudoers 加一条 `NOPASSWD: /usr/bin/systemctl restart <unit>`，最小授权；不给则该接口返回失败（可接受） |
| MaxStartups | 网关监视线程是单条长连接 + 偶发短连接，压力远小于当年双开事故，默认值够用 |

### 4.4 模型清单（XDB 挂载里必须找得到的文件，按模板/代码提取）

**带子目录的（模板里现写法是 `\`，改模板后按 `/` 匹配）：**

| 类别 | 文件（相对各 models 根目录） | 引用来源 |
|---|---|---|
| diffusion_models | `MINIMAX-H3/minimax_h3_fl2va_pruned_int8_convrot.safetensors` | 5 个 minimax_h3 视频模板 + TE-H3 + xdn_client:466/521 |
| diffusion_models | `z_image/z_image_turbo_bf16.safetensors` | Z-IMAGE 文生图/反推 2 模板 + xdn_client:429 |
| diffusion_models（QF 模板变体） | `minimax_h3_fl2va_4step_quantfunc_int4_r128.safetensors` | QF-H3-4step/8step 模板（若要用这两个模板） |
| loras | `minimax_h3_fl2v_lightx2v_turbo_4step_v0.1_comfy.safetensors` | H3 视频模板 + xdn_client |
| video_formats/其他 | `rife49`（FL_RIFE 插帧模型） | 参考复刻模板 + gen_video_ref2v |

**平铺文件名（无子目录，已核对无 `\`）：**

| 类别 | 文件 |
|---|---|
| diffusion_models | `qwen_image_2.1_int8_convrot.safetensors`、`yue2_3b_int8_convrot.safetensors`、`minimax_music3_dit_fp16.safetensors`、`acestep_v1.5_xl_turbo_bf16.safetensors`、`stable_audio_3_medium.safetensors` |
| text_encoders/clip | `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`、`qwen3vl_8b_int8_convrot.safetensors`、`qwen_3_4b.safetensors`、`minimax_music3_text_encoder_pruned_int8_convrot.safetensors`、`t5gemma_b_b_ul2.safetensors` |
| vae | `qwen_image_2.1_vae_bf16.safetensors`、`UltraFluxVAE.safetensors`、`minimax_h3_video_vae_int8_convrot.safetensors`（模板用）、`minimax_h3_video_vae_fp16.safetensors`（xdn_client:471 用，**两处不一致，建议统一**）、`minimax_h3_audio_vae_fp32.safetensors`、`ace_1.5_vae.safetensors` |
| audio 其他 | `minimax_music3_dav.safetensors` |

> ⚠️ 音乐/图像模板为 UI 格式，部分模型名藏在 `widgets_values` 数组里，上面清单由脚本 + 人工抽查得出；**实施阶段 2 前应在 XDB 上做一次全量核对**（提交一个最小工作流逐节点试，或用 `/object_info` 对比）。

### 4.5 自定义节点清单（XDB 的 `custom_nodes` 必须装齐，69 种 class_type 按来源分组）

| 来源包 | 节点 |
|---|---|
| **MiniMax H3 系**（最关键） | `MiniMaxH3ImageToVideo`、`TESpeedMiniMaxH3`、`PathchSageAttentionKJ`、`QuantFuncH3Loader`、`AD_MiniMax_Ref2V`、`CreateVideo`、`SaveVideo`、`MiniMaxMusic3TextEncode`、`EmptyMiniMaxMusic3LatentAudio` |
| **VideoHelperSuite (VHS)** | `VHS_VideoCombine`、`VHS_GetImageCount`、`VHS_LoadVideo` |
| **RIFE / 视频后处理** | `FL_RIFE`、`FastFilmGrain`、`RebatchImages`、`GetImageSize`（部分在核心/essentials） |
| **ComfyUI-Easy-Use** | `easy clearCacheAll`、`easy cleanGpuUsed`、`easy int` |
| **Comfyroll** | `CR Text`、`ResolutionSelector` |
| **音频系（音乐模板）** | `YuE2GenerateABC`、`YuE2GenerateMusic`、`EmptyYuE2LatentAudio`、`TextEncodeAceStepAudio1.5`、`EmptyAceStep1.5LatentAudio`、`SaveAudioAdvanced`、`VAEDecodeAudio(Tiled)`、`AudioEncoderLoader`、`SheetSage2AudioToABC`、`LoadAudio` |
| **Qwen-Image 系** | `TextEncodeQwenImage21`、`QwenImage21Cache`、`ModelSamplingAuraFlow` |
| **杂项/工具** | `ComfySwitchNode`、`SimpleMath+`、`SeedNode`、`SeedVarianceEnhancer`、`VRAMCleanup`、`Image Comparer (rgthree)`、`PreviewAny`、`PrimitiveFloat`、`PrimitiveStringMultiline`、`SaveImageAdvanced` |

> 同 §4.4：实施前用 XDB 的 `GET /object_info` 与上表比对，缺哪个装哪个。

### 4.6 systemd

| 项 | 要求 |
|---|---|
| ComfyUI 的 systemd unit 名 | 确认实际名字（假设 `comfyui.service`），供 `/restart_comfyui` 改造后使用 |
| 自动启动 | `systemctl enable`（对应 nssm 的 AUTO_START） |

---

## 5. 任务 4：分阶段实施步骤

### 5.0 阶段 0：开工前准备（不做任何后端切换）

| 步骤 | 内容 |
|---|---|
| 0.1 决策：单后端切换 or 双后端并存 | **建议先做"单后端切换"**（env 指向 XDB 验证全链路），双后端（按请求路由 XDN/XDB、`XDN_*` 变量成组化）作为二期——它需要引入后端抽象层，改动面大一个数量级。本文档后续按单后端切换写 |
| 0.2 决策：米家面板语义 | 接 XDB 后 `/mijia` `/power_on` `/power_off` `/power_stats` 只属于 XDN。建议：**保留但页面标注"XDN 电源"，XDB 模式下生图链路完全不依赖它**（§2.8 的两处门控改造即为此） |
| 0.3 git 基线 | **当前工作区有未提交改动**（server.py、xdn_client.py、template_engine.py、1 个模板）。先 `git add -A && git commit -m "baseline before XDB backend work"`，之后每阶段一个 commit |
| 0.4 配置备份 | `reg export "HKLM\SYSTEM\CurrentControlSet\Services\comfyui\Parameters" C:\D\opt\comfyui\docs\nssm-comfyui-parameters-backup.reg /y`（回退时 `reg import` 同文件 + `nssm restart comfyui`） |
| 0.5 XDB 清单落地 | 按 §4 逐项核对（网络/SSH/目录/模型/节点/systemd），全部 ✅ 才进入阶段 1 |

### 5.1 阶段 1：只读接口（观察 XDB，不动生成）

**目标**：网关能正确"看见" XDB——状态、队列、资源、模板列表、history 代理。

**改动文件**：
| 文件 | 位置 | 改法 |
|---|---|---|
| xdn_client.py | `_collect_hardware`（193-197）、`refresh_boottime`（214）、`get_resources`（236-240） | powershell → Linux 命令（§2.1 给了等价命令）。最小方案：按"命令是否含 powershell"做双栈，或直接加 `BACKEND_OS=linux` 开关环境变量 |
| server.py | `xdn_is_offline`（326-354） | XDB 模式：SSH 不通时直接报 network error，**不查米家**（删/绕过 `power.xdn_mijia_status()` 分支） |
| server.py | `/queue`（767-774） | 门控跟随上条自然修复，无需单独改 |

**配置**（nssm AppEnvironmentExtra）：`COMFY_URL=http://100.121.146.75:8188`、`XDN_HOST=100.121.146.75`、`XDN_USER/XDN_PASS/XDN_PORT` 换 XDB 值；其余变量本阶段不动也无碍（还没用到）。

**验证**（网关机执行，改配置+`nssm restart comfyui` 后）：
```bash
curl -s http://127.0.0.1:8090/status     | jq .status    # ssh=connected, comfyui=true, gpu=有值
curl -s http://127.0.0.1:8090/queue     | jq .          # queue 无 offline 标记
curl -s http://127.0.0.1:8090/resources | jq .resources # cpu/memory/gpu_* 全有数值
curl -s "http://127.0.0.1:8090/history" | head -c 200    # 透传 XDB history
curl -s http://127.0.0.1:8090/templates | jq '.templates | length'  # 模板列表 19
```

**回退**：`reg import` 0.4 的备份 → `nssm restart comfyui`；代码 `git checkout <阶段0基线>`。回到 XDN 全绿。

### 5.2 阶段 2：生成类接口（文生图/文生视频/音乐，不含远端拷贝兜底）

**目标**：纯 prompt 类生成全链路通（不触发 §2.1 的 `_prepare_image` powershell 兜底、`/list_images` 等远端命令）。

**改动文件**：
| 文件 | 位置 | 改法 |
|---|---|---|
| templates/*.json | 8 个含 `MINIMAX-H3\`、`z_image\` 的模板 | `\` → `/`（模型路径层面的一次性替换；建议同时与 §4.4 清单核对每个模型名） |
| xdn_client.py | `gen_video`（466/471）、`gen_video_ref2v`（521）、`gen_image`（429） | 模型名反斜杠修正 + 与 XDB 挂载核对；顺带统一 video VAE 的 fp16/int8 两处不一致 |
| server.py | `ensure_xdn_ready`（357-388） | XDB 模式跳过米家：ComfyUI 不通时直接轮询就绪并在超时后报"XDB ComfyUI 未就绪"，不触发 XDN 开机 |
| server.py | 1330、1336 行死代码删除；1338 错误文案去 XDN IP | 顺手清理（§2.4） |

**配置**：本阶段无需新增（阶段 1 已切）。

**验证**：
```bash
# 文生图（走 /generate → Krea2/QW/Z-IMAGE 模板）
curl -s -X POST http://127.0.0.1:8090/generate -H 'Content-Type: application/json' \
  -d '{"prompt":"一只橘猫在晒太阳"}' | jq .
# 文生视频（走 /v1/videos → gen_video 手工 payload）
curl -s -X POST http://127.0.0.1:8090/v1/videos -H 'Content-Type: application/json' \
  -d '{"prompt":"橘猫伸懒腰","duration":5,"aspect":"16:9"}' | jq .
# 音乐（走 /v1/audio/generations → 音乐模板）
curl -s -X POST http://127.0.0.1:8090/v1/audio/generations -H 'Content-Type: application/json' \
  -d '{"model":"yue2","prompt":"[轻快钢琴] 温暖的午后"}' | jq .
```
成功判据：返回 `ok:true` + `task_id`，且 `curl http://127.0.0.1:8090/output/<task_id>` 能拿到产物文件；失败时看网关日志里 XDB 返回的节点/模型错误并回 §4.4/§4.5 清单补齐。

**回退**：同阶段 1（reg import + git checkout + nssm restart）。

### 5.3 阶段 3：写入/上传类接口（SFTP 上传、远端拷贝、远端管理）

**目标**：图生图/首尾帧/参考复刻（需要把图送上 XDB）、历史图兜底、远端列表与重启全部可用。

**改动文件**：
| 文件 | 位置 | 改法 |
|---|---|---|
| server.py | `upload_to_xdn`（432-442） | **代码无需改**（§2.5 已论证跨平台）；只需 `COMFY_INPUT_DIR=/opt/ComfyUI/input`，验证 SFTP 落点 |
| server.py | `_prepare_image` 兜底（2401-2414） | powershell Copy-Item → `cp -f` + `test -f`（或改 SFTP get→put，彻底免 shell 差异）；路径 `/` 拼接 |
| server.py | `/list_images`（2486） | powershell → `ls -t …/output/Svc/*.png | head -30` |
| server.py | `/list_loras`（2506-2508） | powershell → `find …/loras -mindepth 2 -name '*.safetensors' -printf '%h|%f\n'` |
| xdn_client.py | `restart_comfyui`（287） | `nssm restart comfyui` → `sudo -n systemctl restart <unit>`（XDB 侧按 §4.3 配 sudoers） |
| server.py | `/mijia` `/power_on` `/power_off` `/power_stats` | 按 0.2 决策处理：保留为"XDN 电源面板"并页面标注，或 XDB 模式下返回 not_supported |

**配置**：补 `XDN_OUTPUT_SVC_DIR=/opt/ComfyUI/output/Svc`（或 XDB 实际等价目录）、`XDN_LORAS_DIR=<XDB loras 挂载路径>`。

**验证**：
```bash
# SFTP 上传链路：图生图（image 走 upload_to_xdn）
curl -s -X POST http://127.0.0.1:8090/v1/images/edits -H 'Content-Type: application/json' \
  -d '{"prompt":"把裙子改成红色","image":"<base64>"}' | jq .
# 首帧视频（first_image b64 → upload → gen_video）
curl -s -X POST http://127.0.0.1:8090/v1/videos -H 'Content-Type: application/json' \
  -d '{"prompt":"镜头缓缓拉近","first_image":"<base64>","duration":5}' | jq .
# 远端列表 / 重启
curl -s -X POST http://127.0.0.1:8090/list_images -d '{}' | jq '.images | length'
curl -s -X POST http://127.0.0.1:8090/list_loras  -d '{}' | jq '.groups | length'
curl -s -X POST http://127.0.0.1:8090/restart_comfyui -d '{}' | jq .ok
```
另在 XDB 上抽查 `ls /opt/ComfyUI/input/svc_*.png` 确认上传落点。

**回退**：同前两阶段（reg import + git checkout + nssm restart），三份回退手段完全一致且互相独立。

### 5.4 三阶段共性守则

1. **每阶段一个 git commit**，出问题 `git revert` 单阶段，不做大补丁。
2. nssm 配置改动一律先 `reg export` 备份（阶段 0.4 的备份是总兜底）。
3. 每阶段完成后跑一遍 XDN 回退演练（reg import + restart + 抽查 3 个 A 类路由），确认随时可退。
4. 若 0.1 决策升级为"双后端并存"，本报告 §2 的清单仍然全部有效，但需额外设计：环境变量按后端成组（`BACKENDS_JSON` 或 `XDB_*` 一套新变量）、`XDNStatus/ComfyUIGenerator` 实例化两份、路由层加后端选择参数——建议单后端跑稳后再立项。

---

## 附：勘察过程中的既有发现（与 XDB 无关，仅记录）

- server.py:1155 默认 `Bearer sk-200418` 硬编码（litellm key），与 LITELLM_API_KEY 环境变量并存，建议后续收敛。
- server.py:720-725 `log_message` 定义重复（类内定义了两次，第二次覆盖第一次），无功能影响。
- `gen_image`（xdn_client.py:423）当前无任何路由调用，属半退役代码，但其模型路径反斜杠同属 §2.2 雷区。
- 模板 `minimax_h3_video_vae` 存在 int8_convrot（模板）与 fp16（xdn_client）两个版本并存，见 §2.2。
- git 仓库最后一次提交 `ebf5949`（隐私脱敏），工作区尚有未提交改动——已列入 0.3 基线步骤。

---

## 阶段 1 改动复核（2026-10-25，第二次勘察 · 只读）

**复核对象**：双后端改造（config.py 动态 `COMFY_URL` + xdn_client.py 监视顺序 + server.py offline 快路径 + template_engine.py 路径分隔符归一化）。
**复核方式**：只读。未改任何 `.py`、未重启服务、未动 nssm。git HEAD 仍为 `ebf5949`，工作区改动含历史未提交部分，以下按**当前代码行为**复核，行号为当前工作区行号。
**总体判定**：设计方向正确（动态属性 + 探测缓存 + 优先上次后端 + 运行时分隔符归一化，比改 8 个模板文件的方案优雅）。**发现 1 个高危必改 bug（Q2）和 1 个需要确认的事实项（端口），其余 4 问均为低风险或无风险。**

### Q1：PEP 562 `__getattr__` 副作用 —— 风险：无

全项目 grep 结果：`hasattr(config`、`getattr(config`、`dir(config`、`vars(config`、`pickle`、`multiprocessing`、`from config import` **全部零命中**（覆盖 server.py / xdn_client.py / template_engine.py / power.py / config.py / check_tail_mode.py / gate_check.py / fix_handler*.py）。

- `dir(config)` 的返回值会少 `COMFY_URL`（`__getattr__` 不影响 `dir()`，除非补 `__dir__`）——无人调用，无实际影响。
- `from config import COMFY_URL` 会绑定快照导致动态失效——零调用点，安全。
- 现存 23 处 `config.COMFY_URL`（server.py 16 + xdn_client.py 6 + template_engine.py 1）全部是属性访问形式（函数内），动态生效。
- 错字属性仍会正确抛 `AttributeError`（config.py:139），不吞错。

结论：**无行为变化，无需处理。**

### Q2：模块级快照 `self.base` —— 风险：**高（必改）**

**xdn_client.py:303** `self.base = config.COMFY_URL`，而 server.py:24 在**模块加载时**就实例化 `generator = ComfyUIGenerator(status)` → `self.base` 固化为**进程启动那一刻**探测到的后端，此后永不更新。`_post`/`_get`（xdn_client.py:360/367）全部走 `self.base`，覆盖 `get_queue`、`wait_output`、`gen_image`、`gen_video`、`gen_video_ref2v`。

**坏法**（正是这次改造要支持的场景——双系统切换、8090 服务不重启）：
- 切到 Debian 后：`/generate`、`/v1/images/*` 提交走 `config.COMFY_URL`（动态 → XDB，server.py:2165），但 `generator.wait_output`（server.py:2190/1818）轮询 `self.base`（→ 死掉的 XDN）→ history 里永远没有 pid → **每个同步生成任务挂满 30 分钟超时**。
- `/queue` 的 `generator.get_queue()`（server.py:780）打向死 IP → 返回 `{running:-1, error:…}`，网页队列显示异常。
- `auto_free_loop`（server.py:4270）每 30s 报一次错，日志噪音。
- 精神分裂细节：`_ws_listen`（xdn_client.py:340）用的是动态 `config.COMFY_URL` → WS 进度条正常、HTTP 轮询全错，排查时会非常迷惑。

**最小改法**（3 行，删 1 行改 2 行）：

```diff
--- xdn_client.py
@@ ComfyUIGenerator.__init__
-        self.base = config.COMFY_URL
@@ _post
-        req = urllib.request.Request(f'{self.base}{path}',
+        req = urllib.request.Request(f'{config.COMFY_URL}{path}',
@@ _get
-        with urllib.request.urlopen(f'{self.base}{path}', timeout=30) as r:
+        with urllib.request.urlopen(f'{config.COMFY_URL}{path}', timeout=30) as r:
```

（不想动 `_post`/`_get` 的话，等价方案是把 `base` 改成 `@property` 返回 `config.COMFY_URL`；但直接删快照更不容易被后人再抄。）

### Q3：`_monitor_loop` 调换顺序 —— 风险：无（改进成立）

新顺序（xdn_client.py:150-186）：`_check_comfyui()` → 锁内写 `comfyui`+`last_check` → 锁外 `ssh.connect()`（最坏 15s）→ nvidia-smi/硬件采集 → 锁内写 `ssh`+`gpu`。

- **竞态**：读者 `get_state()` 本来就拿整 dict 快照，字段之间从来不同步；现在可能出现"新 comfyui + 旧 ssh"的中间态，与改造前等价，**无新增不一致**。
- **异常路径**：`ssh.connect()` 内部捕获不抛；nvidia-smi、`_collect_hardware` 各自有 try。外层 `except` 设 `ssh='error'` 时不再连带丢掉 comfyui 状态（旧顺序里 SSH 卡死/异常会跳过 comfyui 更新）——正是本次要修的点，已修复。
- **副作用**：Debian 运行时 SSH 连 Windows IP 每轮卡 15s（monitor 周期拉长到 ~25s），`ssh`/`gpu` 字段刷新变慢，但 `comfyui` 字段保持 10s 级刷新——符合预期，可接受。
- `_check_comfyui` 内部（config.COMFY_URL 探测 ≤2s + requests.get ≤5s）与 monitor 10s 周期匹配，无堆积。

结论：**无需处理。**

### Q4：`xdn_is_offline` 锁外探测 —— 风险：低（无死锁）

**死锁**：不存在。锁序分析——
- 快路径（server.py:336）在 `_XDN_OFFLINE_LOCK.acquire` **之前**执行 `has_live_backend()`；
- `current_comfy_url()` 的网络探测在 `_comfy_lock` **之外**（config.py:73-75），锁内（78-85）只写缓存，无 I/O；
- 慢路径锁内只做 `ssh.exec` / 米家查询，不碰 `_comfy_lock`。
三把锁无嵌套持有关系，无环，**无死锁可能**。

**堆积**：`_XDN_OFFLINE` 的 30s 缓存门住了 `has_live_backend()` 的调用频率（成功路径 server.py:337-339 回写 TS）。后端全挂的最坏情况：每次未命中缓存的调用做 ~6s 探测（current_comfy_url 探 2 个候选 ×2s + `has_live_backend` 的二次实时探测 2s），并发请求各自探测、无互斥 → ThreadingHTTPServer（daemon 线程、无限 spawns）瞬时多挂几个线程，每 30s 一波，**不会卡死服务**，自愈。

**一个记录在案的小瑕疵**（非 bug）：`has_live_backend()`（config.py:103）的 `and _probe_backend(current_comfy_url())` 绕过 10s 缓存做实时探测。当前唯一调用点被 30s 外层缓存门控，无影响；但**未来若有代码在请求热路径上直接调 `has_live_backend()`，每个请求会多 2s**。建议未来新调用点统一走 `current_comfy_url()` 判空。

结论：**Phase 1 可接受，无需处理。**

### Q5：`_normalize_path_sep` / `_PATH_INPUT_KEYS` —— 风险：低（当前模板够用，两个范围提醒）

**误改分析（先说结论：不会误改）**。触发条件是 `k in _PATH_INPUT_KEYS and ('\\' in v or '/' in v)`（template_engine.py:378）。实测扫描 19 个模板，当前带分隔符的值只有两类：
1. 10 处反斜杠模型名（`MINIMAX-H3\`×6、`z_image\`×2、`Krea2\`×2）——落在 `unet_name`/`lora_name`/`ckpt_name`，**全在集合内**，会被正确归一化；
2. `filename_prefix`（`audio/YuE2`、`video/Svc_Vid` 系）和 VHS `format`（`video/h264-mp4`）——**都不在集合内，这是正确的**。这两个键**千万不要加进集合**：`format` 在 nt 方向会被转成 `video\h264-mp4` 导致 VHS 格式查找失败；`filename_prefix` 在 posix 方向会变成字面反斜杠文件名落盘到 output 根目录。

**遗漏分析**（用户点名的三类）：
- SamsLoader：`sams_path` 已含 ✓（注意部分版本键名是 `model_name`，未含）；
- WanVideo：`ckpt_name`/`vae_name` 已含 ✓（WanVideoLoader 系的 `model_name` 未含）；
- AnimateDiff：`model_name` **不在集合** ✗。
- 当前 19 模板实际用到的其他未覆盖键：LoadImage `image`、VHS_LoadVideo `video`、LoadAudio `audio`、AudioEncoderLoader/QuantFuncH3Loader 的键（这两个是 UI 格式 widgets_values，本次未能可靠提取键名；QF 模板非默认路由模板）。**这些键的当前值全是裸文件名（无分隔符），守卫条件下不会触发——现在不会出问题。**
- 漏键的失败模式是显性 400（"Value not in list"），不是静默坏图——设计取舍可接受。
- 补 `model_name` 时注意一个理论冲突：个别节点的 `model_name` 是含 `/` 的 COMBO 枚举而非路径，会被误改；建议等真用到 AnimateDiff/WanVideo 模板时再按实际键名补。

**两个范围提醒（不是本次改动的 bug，但别误判覆盖面）**：
1. **音乐模板是 API 格式，不走 `ui_to_api`，不经过归一化**（server.py 的 API 格式分支直接提交）。当前音乐模板模型名全是裸名（无分隔符），无实际影响；将来若音乐模板引用子目录模型会漏。
2. **xdn_client.py 手工组图的 payload 不经过归一化，反斜杠原样还在**（`z_image\` :434、`MINIMAX-H3\` :471/:526）→ `/v1/videos`、`/video`、`/api/v3` Ark 路线在 Debian 后端下**依然必坏**。这是 §5.2（阶段 2）的未完成项——本次阶段 1 只覆盖了模板路线的分隔符问题。

结论：**当前实现安全且够用；`image`/`video`/`audio`/`model_name` 等键留作阶段 2 按需补。**

### Q6：`current_comfy_url` 并发覆盖 —— 风险：低

- **稳态**（单后端活着）：N 线程缓存过期时并发探测，结果必然相同（探测顺序还把上次成功的排第一），只是重复探测的浪费，最后写入者与先行者一致——无翻转。
- **切换窗口**（XDN 掉电、XDB 起来的几十秒）：确实可能出现线程 A 选 XDN（回光返照）、线程 B 选 XDB，`_comfy_cache` 最后写者胜，短暂来回翻转（≤10s TTL 自愈）。Phase 1 只读路由（/history /view /queue /status）在窗口内可能打到不同后端，返回空或错误，**自愈、无数据损坏**。
- 真正怕"一次请求内前后端漂移"的是生成链路（提交与轮询间后端切换）——但该风险当前被 Q2 的 `self.base` 快照问题完全掩盖（Q2 修复后，稳态下同后端，漂移仅存在于系统切换窗口，概率极低）。阶段 2 顺手加固即可：生成 handler 开头 `base = config.COMFY_URL` 存局部变量贯穿整个流程使用。
- `current_comfy_url` 全挂时返回"上次或首选"非空值（config.py:80）是有意设计，`has_live_backend` 的二次探测兜住了语义，正确。

结论：**Phase 1 无需处理；阶段 2 生成链路建议做请求内 URL 钉扎。**

### 复核中撞见的范围外发现

| # | 发现 | 等级 | 说明 |
|---|---|---|---|
| X1 | **XDB 端口疑问**：config.py:33 写死 `http://100.121.146.75:8000`，但本报告前期背景中 XDB ComfyUI 为 **:8188** | **待确认（若错则高）** | 若 XDB 实际监听 8188，则 Debian 运行时两个候选探测全失败，`current_comfy_url` 永远回退 XDN → Debian 上整套服务不可用。**请确认 XDB 的 ComfyUI 是否已改为 8000 端口监听**（双系统同端口是合理设计，但必须是事实） |
| X2 | SSH/SFTP 通道仍是单后端：`XDN_HOST` 固定指向 Windows IP（100.119.140.33）。Debian 运行时 `upload_to_xdn`、`get_resources`、`restart_comfyui`、`/list_images`、`/list_loras`、`_prepare_image` 兜底全部打向死 IP | 已知限制（阶段 3 范围） | 不是本次改动引入的 bug，但**阶段 2 一开测图生图/首尾帧（`upload_to_xdn`）就会撞上**——验证阶段 2 时先用纯文生图/文生视频（不传图） |
| X3 | nssm 仍注入旧 `COMFY_URL=http://100.119.140.33:8000`，config.py 已不读它（改读 `COMFY_BACKENDS`） | 无 | 无害残留；config.py:30 注释已说明 nssm 环境变量改动不生效的坑，绕法正确 |

### 必改项清单（只列真正会出问题的）

1. **【高】xdn_client.py:303 `self.base` 快照** —— 双系统切换后（不重启 8090）所有生成类接口 30 分钟超时、/queue 报错、自动清显存循环刷错。3 行最小改法见 Q2。
2. **【待确认】config.py:33 XDB 端口 :8000** —— 与前期背景（:8188）不一致；若 XDB 实际监听 8188，本次改造在 Debian 上整体失效。确认后要么改这一行，要么在 XDB 上把 ComfyUI 监听改成 8000。

其余（Q1 无 / Q3 无 / Q4 低 / Q5 低 / Q6 低 / X2 阶段 3 已知）均不构成必改项。
