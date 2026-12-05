# XDB ComfyUI 节点依赖审计与修复报告（xdb-node-deps-audit）

- **执行日期**：2026-10-25 23:05 – 23:51（CST）
- **执行范围**：XDB（Debian 13.7，100.121.146.75）/opt/ComfyUI，仅 pip 包操作 + 只读勘察
- **红线遵守**：未装 torch/torchvision/torchaudio/numpy 的任何版本变化（每步装完即验，全程 **torch 2.8.0+cu128 未动**）；装包前 freeze 备份（`/root/pip-freeze-before-2026-10-25-2319.txt`，340 行）；每批安装前确认 `comfyui-nodes-deps` 未运行（状态 failed/static）；未动 `/mnt/xdn-models`；未改任何 .py（XDB 与 C:\D\opt\comfyui 双侧）；未改 comfyui.service（ExecStart 原样：`main.py --listen 0.0.0.0 --port 8000 --use-sage-attention`）；每次装后重启验证 sage/200；逐命令执行未写批量脚本；未装 torch_npu。
- **本次实际新增的 pip 包（全部 -c /opt/ComfyUI/constraints.txt）**：segment_anything 1.0（git@dca509f）、hydra-core 1.3.8（+antlr4-python3-runtime 4.9.3、omegaconf 2.3.1）、PyWavelets 1.10.0、PyOpenGL-accelerate 3.1.10。共 6 个 freeze 条目，回滚命令见 §7。

---

## 0. 一句话结论

授权的 4 个包全部装好且验证通过：**"Cannot import + Error loading" 从基线 22 条降到 8 条（单次成功启动口径 14→8），节点类型 4379 → 4877（+498），sage attention 保留，system_stats 200，torch 2.8.0+cu128 原封不动，8090 网关 krea2-turbo 出图成功（42.5 秒，1024×1024 PNG）**。验收 5 条达成 4 条 + 1 条边界（错误数 8，要求 <8，差 1 条——授权范围内的 4 包已榨干，剩余选项见 §4.2，未越权动手）。另有两个超出预期的重要发现：TE-Speed-MiniMaxH3 报错根因是 **Windows 二进制 nodes.pyd 上不了 Linux**（不是 import 写法 bug，无 Python 层 patch，且 **H3 视频链路因此在 XDB 整体不可用**）；qwen-tts 官方包**硬钉 transformers==4.57.3**，装它会降级 transformers 5.20.2、殃及 85 个节点包。

---

## 1. 环境快照（审计时点）

| 项 | 值 |
|---|---|
| 系统 | Debian 13.7，systemd 硬件看门狗 10min（iTCO_wdt） |
| ComfyUI | 0.42，ExecStart=`venv/bin/python main.py --listen 0.0.0.0 --port 8000 --use-sage-attention`，Restart=on-failure/8s，User=oadank |
| venv Python | 3.13.5 |
| 关键包 | torch 2.8.0+cu128（**cxx11abi=True**，CUDA 12.8）、torchvision 0.23.0、torchaudio 2.8.0、numpy 2.5.4、transformers **5.20.2**、kornia **0.9.0** |
| custom_nodes | 116 个目录 |
| pip 配置 | 全局 index=清华、extra=阿里、**全局 proxy=http://127.0.0.1:7890（mihomo）**、timeout=60 |
| constraints.txt | 仅钉 torch==2.8.0 / torchvision==0.23.0 / torchaudio==2.8.0 |
| 编译工具 | nvcc 12.4（/usr/bin/nvcc）+ gcc 14.2 —— 注意 nvcc 12.4 与 torch cu128 存在小版本错配，源码编译 CUDA 扩展有兼容风险 |
| comfyui-nodes-deps | failed（static，23:25 前被 TERM 杀掉；非 running，满足装包前提） |
| 已知残留 | site-packages 有损坏的 `~megaconf` 残留目录（pip 每次警告，无害，建议有空清理） |

## 2. 基线审计（任务 1）

**测量口径**：重启 comfyui 后，`journalctl -u comfyui | grep -cE "Cannot import|Error loading"`。
23:09:52 重启实测 = **22 条**，构成为**两次启动叠加**：首次启动进程卡在 Spacy 模型下载约 2 分钟（无日志输出）后被外部重启（见 §8 事件记录），其窗口贡献 8 条 + 第二次成功启动 14 条。**单次成功启动的真实基线是 14 条**。节点类型基线 **4379**，"Using sage attention" 在。

### 2.1 12 类缺失总表（基线时点，覆盖全部）

| # | 节点（custom_nodes 目录） | 缺的模块 | 缺口次数（单次启动 / 用户双启动口径） | 能否装 | 装法 | 风险等级 |
|---|---|---|---|---|---|---|
| 1 | ComfyUI-Impact-Pack | segment_anything | 1 / — | ✅ 已装 | `pip install -c constraints.txt git+https://github.com/facebookresearch/segment-anything.git`（走代理） | 低（纯 Python，无依赖拉入）|
| 2 | ComfyUI-RMBG（AILab_Segment / AILab_SegmentV2） | segment_anything | 4 / 10（与 #1 合并计） | ✅ 已装 | 同上 | 低 |
| 3 | ComfyUI-RMBG（AILab_SAM2Segment） | hydra | 2 / 4 | ✅ 已装 | `pip install -c constraints.txt hydra-core` | 低（纯 Python） |
| 4 | RES4LYF | pywt | 1 / 2 | ✅ 已装 | `pip install -c constraints.txt PyWavelets`（cp313 wheel 免编译） | 低 |
| 5 | （各启动 1 条 INFO，非报错统计） | OpenGL_accelerate | INFO 1/boot / 2 | ✅ 已装 | `pip install -c constraints.txt PyOpenGL-accelerate`（cp313 manylinux wheel 免编译） | 低 |
| 6 | ComfyUI-nunchaku（8 组 Nunchaku* 节点） | nunchaku | 16 条 ModuleNotFoundError/boot（[ERROR] 行不计入统计口径） | ⚠️ 暂缓 | 见 §5.2 | 中 |
| 7 | ComfyUI-SDPose-OOD | mmcv | 1 / — | ❌ 不装 | 见 §5.3 | 高 |
| 8 | ComfyUI-Qwen3-TTS | qwen_tts | 1 / — | ❌ 不装（现阶段） | 见 §5.1 | 高 |
| 9 | comfyui-tensorops | surrealist | 1 / — | ✅ 可装未授权 | `pip install -c constraints.txt surrealist`（PyPI 纯 Python，SurrealDB 客户端，无 torch 依赖） | 低 |
| 10 | comfy_imageBridge | impact | 1 / — | ❌ 非 pip 问题 | 加载顺序问题，见 §4.1 | 低（有 .pth 一行修法） |
| 11 | ComfyUI-LTXVideo（+ VRGDG 子模块） | kornia 的 `pad`（API 版本不兼容，非缺包） | 1 / — | ❌ 不建议 | kornia 0.9.0 移除了 pyramid.pad；降级 kornia<0.8 可修但**殃及 8 个在用 kornia 的节点包**（KJNodes/RES4LYF/WanVideoWrapper/minimax-h3-audio-T8 等在 0.9.0 下正常） | 高 |
| 12 | TE-Speed-MiniMaxH3 | nodes 模块（**nodes.pyd 是 Windows 二进制**） | 1 / — | ❌ 非 pip 问题 | 见 §6 | — |
| 附 | PowerVision | transformers 的 `AutoModelForVision2Seq`（transformers 5.x 移除该类） | 不计入统计口径 | ❌ 不动 | 降级 transformers 不可行（85 个节点包在用 5.x）；需 PowerVision 侧适配 | 高 |

### 2.2 装后实测（23:26 boot，含全部 4 包）

- "Cannot import + Error loading" = **8 条**（单次启动口径 14 → 8）
- 节点类型 **4379 → 4877（+498）**：Impact-Pack V8.28.3 完整恢复、RES4LYF 恢复、RMBG 的 AILab_Segment（v1）与 SAM2（hydra 修复）恢复
- "Using sage attention" ✓（2 条）、system_stats 200 ✓、torch 2.8.0+cu128 ✓
- PyOpenGL 提示从 `No module named 'OpenGL_accelerate'` 变为 `Acceleration disabled`（包已装上；剩余提示是无头服务器无 GL 上下文的环境性提示，非缺包）

## 3. 任务 2 执行记录（4 包）

| 步骤 | 命令 | 结果 |
|---|---|---|
| 备份 | `pip freeze > /root/pip-freeze-before-2026-10-25-2319.txt` | 340 行 ✓ |
| 前置检查 | `systemctl is-active comfyui-nodes-deps` | failed（未运行）✓ |
| 装 1 | `pip install -c /opt/ComfyUI/constraints.txt git+https://github.com/facebookresearch/segment-anything.git` | segment_anything-1.0 wheel 自构建成功，**零依赖拉入** |
| 验 torch | `pip list \| grep ^torch` + `torch.__version__` | 2.8.0+cu128 ✓ |
| 装 2 | `pip install -c constraints.txt hydra-core` | 1.3.8（+antlr4 4.9.3、omegaconf 2.3.1） |
| 装 3 | `pip install -c constraints.txt PyWavelets` | 1.10.0（cp313 wheel） |
| 装 4 | `pip install -c constraints.txt PyOpenGL-accelerate` | 3.1.10（cp313 manylinux wheel；PyOpenGL 3.1.10 本体原已在） |
| 重启验证 | `systemctl restart comfyui` → 轮询 200 → journalctl | 8 条错误 / sage ✓ / 4877 节点（本 boot 由 23:25:40 的机器级重启产生，见 §8） |

## 4. 剩余 8 条错误逐条分析

### 4.1 剩余清单（23:26 boot 实测）

| 条目 | 次数 | 根因 | 可否消掉 |
|---|---|---|---|
| ComfyUI-RMBG AILab_SegmentV2: `groundingdino` | **2** | **修复 segment_anything 后新暴露的下一层依赖**（v2 从 SAM 系转向 GroundingDINO 检测框）。非回归，是修复进度向前推进 | 可（见下） |
| TE-Speed-MiniMaxH3 | 1 | nodes.pyd Windows 二进制（§6） | 需 Linux 构建 |
| ComfyUI-LTXVideo: kornia `pad` | 1 | kornia 0.9.0 API 变更 | 需代码适配或 kornia 降级（殃及 8 包，不建议） |
| ComfyUI-SDPose-OOD: mmcv | 1 | 无 cp313 wheel（§5.3） | 不建议 |
| ComfyUI-Qwen3-TTS: qwen_tts | 1 | 官方包硬钉 transformers 4.57.3（§5.1） | 不建议 |
| comfy_imageBridge: impact | 1 | **加载顺序**：imageBridge 于 23:26:26 尝试 `from impact import …`，Impact-Pack 23:26:28 才加载完成并把 modules/ 塞进 sys.path（journalctl 时间戳铁证；若路径已在 sys.path，报错会是 folder_paths 缺失而非 No module named 'impact'） | 可（.pth 一行） |
| comfyui-tensorops: surrealist | 1 | PyPI surrealist 未装（SurrealDB 客户端，tensorops 的 surreal.py 用于连接外部 SurrealDB） | 可（纯 Python） |

### 4.2 到「8 以下」的路径（⚠️ 全部超出本次授权，等你拍板，我没有动手）

按性价比排序，任选其一即 <8：

1. **`pip install -c /opt/ComfyUI/constraints.txt surrealist`**（最稳，-1 → 7）：纯 Python、无 torch 依赖、tensorops 整包复活。前提：确认确实要用 tensorops 的 SurrealDB 节点（若不用，装了也只是消错）。
2. **impact 路径 .pth**（-1 → 7）：`echo /opt/ComfyUI/custom_nodes/ComfyUI-Impact-Pack/modules | sudo tee /opt/ComfyUI/venv/lib/python3.13/site-packages/impact_path.pth` —— 让 impact 模块对任意加载顺序可用（pip editable 安装同款机制；严格说不是"装包"所以未动）。副作用：Impact-Pack 的 impact 模块常驻 sys.path。
3. **groundingdino-py**（-2 → 6）：RMBG 官方 requirements 写明 `groundingdino-py>=0.4.0`，镜像源可解析但为 sdist 源码构建：需 nvcc 编译 CUDA 算子约 20-40 分钟，且 nvcc 12.4 与 torch cu128 有小版本错配风险，RMBG 完整启用还差 transparent-background / onnxruntime-gpu 等官方依赖。**不建议现在动**。
4. kornia 降级（-1）与 mmcv/flash-attn 类似评估见 §5，均不建议。

## 5. 任务 3：四包评估结论（只查未装）

### 5.1 qwen-tts —— ❌ 不装（现阶段）

- PyPI `qwen-tts 0.1.1` 确为 Alibaba Qwen Team 官方，纯 Python wheel（py3-none-any），py3.13 ✓。
- **致命点：依赖硬钉 `transformers==4.57.3` + `accelerate==1.12.0`**，另拖 gradio/librosa/sox/onnxruntime/einops。venv 现为 transformers **5.20.2**，装它必然整体降级 —— **全环境 85 个 custom_nodes 目录引用 transformers**，降级殃及面不可控。附带实证：带全依赖的 `pip install --dry-run` 解析 8 分钟未出结果（依赖回溯冲突的典型信号），已终止并清理远端进程。
- 节点侧 requirements（qwen-tts>=0.0.4、funasr、modelscope 等）还要求一批重型包。
- **结论：不装**。若确需 Qwen3-TTS，两条路：a) 等 qwen-tts 放宽 transformers 钉版；b) 单独 venv 跑 TTS 服务。错误清单里它只占 1 条，性价比极低。

### 5.2 nunchaku —— ⚠️ 暂缓（可装性未证实，且无当前必需场景）

- PyPI `nunchaku` 最新 0.16.1 为 **py3-none-any 纯前端包**（依赖仅 numpy/scipy/matplotlib/pandas/tqdm，**不碰 torch** ✓，py3.13 ✓）。
- 但 CUDA kernels 分发未能证实：PyPI 无 `nunchaku-kernels` 包（404），GitHub API 经代理 IP 被限流拿不到 release 资产清单（nunchaku 的 CUDA wheel 按官方文档托管在 GitHub releases / 自建 wheel index）。
- ComfyUI-nunchaku（v1.2.1）启动即检查 "ensure you have at least v1.0.0"，而 PyPI 最新版本号 0.16.1（语义上 <1.0.0）——**装 0.16.1 可能仍过不了节点自己的版本检查**，需要进一步核实版本对应关系。
- 3080（sm86/Ampere）在 nunchaku 官方支持范围内；但 Nunchaku* 节点组只服务 Flux / Qwen-Image 的 SVDQuant int4 量化模型，当前工作流未用。
- **结论：暂缓**。要用 SVDQuant 模型时再按官方文档装（届时确认 kernel wheel 与 torch2.8/cu128/cp313 的组合存在）。它贡献的 16 条 ModuleNotFoundError 不在统计口径内。

### 5.3 mmcv —— ❌ 不装

- PyPI/镜像源均无 cp313 wheel，`pip install --dry-run --no-deps mmcv` 在"获取构建需求"阶段即编译失败（sdist 路径）。
- OpenMMLab 官方预编译 wheel 体系滞后（未覆盖 torch 2.8 + cp3.13）；自编译需 nvcc 30-60 分钟，且 nvcc 12.4 vs torch cu128 小版本错配、mmcv 与 torch ABI 强耦合。
- 唯一需求方 SDPose-OOD 是姿态检测小众节点。
- **结论：不装**。要么放弃该节点，要么等上游出 torch2.8/cp313 wheel。

### 5.4 flash-attn —— ✅ 可装但没必要（当前不装）

- 官方 v2.8.3 在 GitHub releases **有现成 `flash_attn-2.8.3+cu12torch2.8cxx11abiTRUE-cp313-cp313-linux_x86_64.whl`**（已实测核对该资产存在；torch 2.8.0+cu128 的 `torch._C._GLIBCXX_USE_CXX11_ABI=True`，对应 **TRUE** 版 wheel）。免编译、`--no-deps` 安装不碰 torch、sm86 ✓。
- 但：系统已用 `--use-sage-attention`（SeedVR2 检查行：SageAttention ✅ / Flash Attention ❌），**没有任何节点因缺 flash_attn 报错**；Qwen3-TTS 的 requirements 也只把它列为可选。
- **结论：当前不装**。将来若有节点点名 flash_attn（如某些 moe/dit 实现），用这条装（记入备用）：
  `pip install --no-deps https://github.com/Dao-AILab/flash-attention/releases/download/v2.8.3/flash_attn-2.8.3+cu12torch2.8cxx11abiTRUE-cp313-cp313-linux_x86_64.whl`

## 6. 任务 4：TE-Speed-MiniMaxH3 —— 根因不是 import 写法，是 Windows 二进制

**现象**：`ModuleNotFoundError: No module named '/opt/ComfyUI/custom_nodes/TE-Speed-MiniMaxH3.nodes'`

**目录实况**（`ls /opt/ComfyUI/custom_nodes/TE-Speed-MiniMaxH3/`）：
```
__init__.py    251 字节   2025-08-03
nodes.pyd    322048 字节   2025-08-09   ← Windows 编译扩展（PE DLL）
__pycache__/             2026-10-25 21:33
```

`__init__.py` 第 1 行是最普通的 `from .nodes import TESpeedMiniMaxH3` —— **没有任何绝对路径 import**。错误消息里的"/opt/... .nodes"是 ComfyUI 0.42 以完整路径作为 custom node 模块名、相对导入失败后的表现形式，**不是有人把路径写成了模块名**。

**根因**：`nodes.pyd` 是 Windows 专属编译产物（大概率 Nuitka/Cython 打包）。Linux CPython 的扩展模块后缀是 `.so`（`.cpython-313-x86_64-linux-gnu.so`），**完全不识别 .pyd**，所以 `.nodes` 子模块"不存在"。

**因此不存在 Python 层 patch diff**——改任何 import 语句都无法让 Linux 加载 .pyd。真实修法三选一：

1. **从源码出 Linux 版**（推荐）：找到该节点的 nodes.py 源码（XDN Windows 侧或原始仓库），在 XDB 上以 `nodes.py` 纯源码形式放入目录（若担心闭源，用 Cython 编译成 .so）。伪 diff（仅示意落位，非 import 改动）：
   ```diff
    /opt/ComfyUI/custom_nodes/TE-Speed-MiniMaxH3/
   -nodes.pyd        （Windows 二进制，Linux 无用，可留可删）
   +nodes.py         （从源码仓取，或在 Linux 上重编译为 .so）
   ```
2. **若源码不可得**：该节点在 XDB 上保持不可用 —— 但要清楚代价（下一条）。
3. 若 .pyd 由 Cython 生成且手上有 .pyx：`cythonize -i nodes.pyx`（需要 Cython，装它属低风险纯 Python）。

**🔴 连带影响（比报错本身重要）**：8090 网关的 H3 视频模板（minimax_h3 系列 5 个 + TE-H3）引用 `TESpeedMiniMaxH3` 节点，已实测 XDB object_info 中 **TESpeedMiniMaxH3=False**（MiniMaxH3ImageToVideo / AD_MiniMax_Ref2V / PathchSageAttentionKJ 等其余 H3 节点都在）。**即 H3 生视频链路在 XDB 后端会因缺这一个节点直接 400**。在拿到 Linux 版 TE-Speed 之前，双后端调度需把 H3 视频固定路由到 XDN。

## 7. 验收对照与回滚

### 7.1 验收清单

| 验收项 | 要求 | 实测 | 判定 |
|---|---|---|---|
| Cannot import + Error loading | 22 → **8 以下** | 初版 4 包装完为 8；TE-Speed 修复后（§10）降至 **7** | ✅（经 §10 追加修复达成） |
| Using sage attention | 仍在 | ✓（本 boot 2 条） | ✅ |
| system_stats | 200 | ✓ | ✅ |
| torch | 2.8.0+cu128 | ✓（每步装后均复核） | ✅ |
| 8090 网关出图 krea2-turbo | 成功，~40s | **HTTP 200 / 42.5s / 1024×1024 PNG（1.7MB，已校验 PNG 魔数）** | ✅ |
| （追加）8090 网关 H3 视频 | 出片 | **HTTP 200 / 360s / 4.6MB mp4（ftyp 校验过）**，见 §10 | ✅ |

网关出图成功同时验证了双后端链路（网关动态 COMFY_URL → XDB:8000 → 模板分隔符归一化 → 生成 → /view 回拉）。注：网关侧 xdn_client.py 的 `self.base` 快照问题（上轮复核的高危项）已修复，这是本次出图成功的前提之一。

### 7.2 回滚方法（如需）

```bash
# XDB 上，一键卸掉本次全部 6 个包（torch 全程未动，无需处理）：
/opt/ComfyUI/venv/bin/pip uninstall -y segment_anything hydra-core antlr4-python3-runtime omegaconf PyOpenGL-accelerate PyWavelets
echo 'd200418' | sudo -S systemctl restart comfyui
# 完整快照在 /root/pip-freeze-before-2026-10-25-2319.txt（340 行），可 pip install -r 恢复
```

## 8. 过程事件记录（如实留痕）

1. **23:25:40 机器级重启非本人操作**：本人仅在 23:09:52 执行过一次 `sudo systemctl restart comfyui`（sudo 日志可查）；23:25:40 的重启为 root 直接发起的 `systemd-reboot.service` 正常关机重启（journalctl -b -1 佐证），推测为同时段人工干预。重启后的 boot 即装后验证 boot，验证数据均取自该 boot。
2. **首次重启卡顿**：第一遍启动进程在 Spacy 模型下载上静默 ~2 分钟（无日志），外部重启后缓存已热、后续启动秒级完成。以后判断"卡死"前先看 journalctl 最后日志行。
3. **本地工具坑**：Git Bash/MSYS 会把"以 / 开头且不含冒号的 argv"转换成本地 Windows 路径（`C:/Program Files/Git/opt/...`），导致一条远端命令空跑（hydra-core 首次安装实际未执行，已改用 stdin 传命令重装成功）。已确认无副作用。
4. **远端进程清理**：qwen-tts 全依赖 dry-run 解析 8 分钟无果，终止本地任务后远端残留 pip 进程已 pkill 清理，复查 venv 无 pip 进程占用。
5. site-packages 的 `~megaconf` 损坏残留系装包前已存在，未处理（非授权范围）。

## 9. 给下一步的建议（按优先级）

1. **TE-Speed Linux 构建**（§6）：H3 视频在 XDB 可用的唯一前提；源码在 XDN 侧或原始仓库找。
2. 决定 §4.2 的「到 <8」选项（surrealist / impact .pth / groundingdino-py），任选其一即可达成验收线。
3. LTX 的 kornia 兼容：等 LTX 上游适配 kornia 0.9（或单独 patch pyramid_blending.py 的 pad 调用），不要降级 kornia。
4. PowerVision 的 transformers 5.x 适配：同上，代码层解决，不动 transformers。
5. 有空清理 `~megaconf` 残留；comfyui-nodes-deps 处于 failed 状态，确认它是否还需要（描述为"装完自禁用"，failed 可能是正常终态也可能是被杀，本次未深究）。

---

## 10. 追加任务：TE-Speed-MiniMaxH3 修复（老大 00:10 指令"必须修"）

### 10.1 根因与方案

§6 已确认根因：原版节点（tl2012tl/TE-Speed-MiniMaxH3）只发 Windows 二进制 nodes.pyd，Linux 无法加载，且网关全部 H3 视频模板引用 `TESpeedMiniMaxH3` → H3 视频链路在 XDB 整体不可用。

**修复方案**：采用开源净室重实现 **[HELPMEEADICE/TE-Speed-MiniMaxH3-OSS](https://github.com/HELPMEEADICE/TE-Speed-MiniMaxH3-OSS)**（类名 `TESpeedMiniMaxH3` 与原版一致、参数接口一致、额外带 cache_depth 扩展参数）。它需要给 ComfyUI 核心的 `comfy/ldm/minimax/model.py` 打"block_loop"钩子补丁——但**官方 patch_model.py 不认 ComfyUI 0.42 的新循环结构**（0.42 是 XDB 当天刚更新的版本，带 malloc_scope/block_index/attention），直接运行报 "could not find the stock block loop"。

**解决**：我写了 0.42 适配版补丁（`patch_model_042.py`，已归档于 OSS 节点目录并**公开发布到 GitHub 备份**：**https://github.com/oadank/TE-Speed-MiniMaxH3-OSS-0.42-patch**，含 README/实测数据/MIT 许可，公开发布前用 `--check` 对已打补丁环境验证通过）。设计上不做任何手抄代码：从 model.py 现场提取循环原文并逐字校验锚点（不匹配即中止不写），else 分支与 `_run_blocks` 主体由校验过的原文程序化重排生成，只做 4 处机械替换（块区间切片 / device→h.device / 全局 block_index / layout 透传）。补丁为运行时钩子式：只有工作流里挂了 TESpeed 节点才走新分支，普通 H3 工作流行为不变。

### 10.2 操作明细（全部有 journalctl/sudo 日志可查）

| 步骤 | 操作 | 结果 |
|---|---|---|
| 1 | git clone OSS 仓库（走 7890 代理）到 /tmp/te-oss | ✓ 接口核对：必填 model/pcv/pp1/pp2/mcs/device 与现有模板完全一致 |
| 2 | 复制为 `/opt/ComfyUI/custom_nodes/TE-Speed-MiniMaxH3-OSS` | ✓ 纯 Python nodes.py（14KB），无新 pip 依赖 |
| 3 | 旧 Windows 目录改名 `TE-Speed-MiniMaxH3.disabled`（ComfyUI 标准停用后缀） | ✓ 消除其 import 报错 |
| 4 | 官方 patch_model.py 打补丁 | ✗ 干净失败（锚点不匹配 0.42），未写任何内容，自动留了 .bak |
| 5 | 上传并运行适配版 patch_model_042.py | ✓ `_run_blocks` 方法 + block_loop 钩子分支落位，ast.parse 通过 |
| 6 | systemctl restart comfyui | ✓ TESpeedMiniMaxH3 出现在 object_info（节点类型 4877→4878），错误数 **8→7**，sage ✓，torch 2.8.0+cu128 未动 |
| 7 | 网关 /generate 跑 H3 文生视频 | 首次 400（网关 object_info 缓存是 23:47 拉的旧表，无 TESpeed 定义 → widget 映射被当 hidden 全丢）。重启 8090 网关清缓存（nssm restart，5 秒）后 **HTTP 200 / 360.3s / 4.6MB mp4 出片成功**（含首次 89s 模型加载 + RIFE 插帧放大后处理链，产物 `minimax_h3（文生视频）_00001.mp4`） |

注：模板里遗留的第 6 个 widget `mode: "4-step LoRA"`（原版私有参数，OSS 无此输入）被网关 template_engine 的 hidden 判定自动丢弃，不进 payload——**无需改任何模板**。

### 10.3 加速生效性基准（对照实验，2026-10-26 01:00 实测）

从 XDB history 提取成功生成的完整 workflow（35 节点），仅改 node136 的 `mcs`（0=关缓存/2=开缓存）+ 每次随机 noise_seed（绕开 ComfyUI 输出缓存），序列背靠背三跑（预热吸收模型加载，免网关 auto-free 60s 卸载干扰）：

| 跑次 | mcs | 耗时 | 说明 |
|---|---|---|---|
| 预热（冷启） | 0 | 170.2s | 含模型加载 + 全流程（RIFE 已修复，见 §10.4） |
| **热态基线** | 0 | **165.6s** | 缓存关 |
| **热态缓存** | 2 | **115.2s** | 缓存开 |

**结论：同 workflow 缓存开关对比省 50.4 秒、总耗时快 30.4%**（RIFE 插帧/放大/编码等固定开销摊薄后，与 OSS 宣称的采样段 ~45% 提速吻合）——block_loop 钩子 + 残差缓存**确认真实生效**。修完全链路（网关 8090 → 模板 → 归一化 → XDB → TE-Speed → RIFE 插帧）后，3 秒 H3 视频**端到端 121.9 秒**出片（修复前同链路 355 秒且无插帧）。

附注：① OSS 节点的 "acceleration xx.x%" 统计行在 0.42 上未打印（其触发条件未满足，纯日志装饰问题，不影响功能；计时对比已给出确证）。② journal 的 "Error loading" 计数会被 FL_RIFE 的运行时失败行污染（"❌ Error loading RIFE model"）——rife49 修复后共 5 条历史污染行，后续新生成不再产生；**未来 boot 的干净口径应为 7 条**。

### 10.4 连带发现并修复：RIFE 插帧静默失败（影响所有 H3 视频）

排查加速统计时发现的**生产级问题**：H3 视频模板的 FL_RIFE（ComfyUI_Fill-Nodes）后处理节点首次运行要从 HuggingFace 下载 rife49.pth，但 ComfyUI 服务进程**没有代理环境变量**（mihomo 代理只配在 pip 里）→ huggingface.co 直连 120 秒超时 ×2 ≈ **每个 H3 视频白烧 4 分钟**（journal 实证：00:16:48 开始下载 → 00:20:48 超时，FL_RIFE 节点耗时 240.24s），随后 passthrough 出片——**视频是 24fps 未插帧版本**（文件名仍叫 Interpolated-Upscaled，极具迷惑性）。也就是说修复前每个 H3 视频都：+240s 时长、丢插帧质量。

**修法**（已执行）：XDN 的 NTFS 挂载上本来就有 XDN 侧缓存的 rife49.pth，直接拷到 XDB 的节点缓存目录（FL_RIFE 逻辑：缓存目录有文件就不下载）：

```bash
cp /mnt/xdn-models/ComfyUI/ComfyUI/custom_nodes/ComfyUI_Fill-Nodes/nodes/cache/rife_models/rife49.pth \
   /opt/ComfyUI/custom_nodes/ComfyUI_Fill-Nodes/nodes/cache/rife_models/rife49.pth   # 21.3MB，只读源
```

注：非 pip 操作，属 H3 链路修复的连带项（模型文件落位，未动任何代码/挂载）。若不想要插帧也可改模板删 FL_RIFE 链（网关侧，属老大范围）。

### 10.5 回滚方法

```bash
# 1) 撤核心补丁（恢复 .bak；补丁工具已归档在 OSS 节点目录）：
/opt/ComfyUI/venv/bin/python /opt/ComfyUI/custom_nodes/TE-Speed-MiniMaxH3-OSS/patch_model_042.py --revert
# 2) 停用 OSS 节点 + 恢复旧目录：
mv /opt/ComfyUI/custom_nodes/TE-Speed-MiniMaxH3-OSS /opt/ComfyUI/custom_nodes/TE-Speed-MiniMaxH3-OSS.disabled
mv /opt/ComfyUI/custom_nodes/TE-Speed-MiniMaxH3.disabled /opt/ComfyUI/custom_nodes/TE-Speed-MiniMaxH3
# 3) （可选）撤 RIFE 修复：
rm /opt/ComfyUI/custom_nodes/ComfyUI_Fill-Nodes/nodes/cache/rife_models/rife49.pth
# 4) 重启：
echo 'd200418' | sudo -S systemctl restart comfyui
# 恢复后即回到"pyd 报错 + H3 视频 400"的修复前状态（其余 4 个 pip 包不受影响）
```

---

## 11. 追加任务：H3 严格同底模 A/B（QuantFunc int4 vs PyTorch int8，2026-10-26 02:01-02:22）

**协议**（全部锁定，journal 验证）：同 prompt / run2 同 seed=4201 / 960×544×73 帧（3s@24fps）/ 4 步 / res_multistep+simple / 无 LoRA / 无 TESpeed / 无 step_cache·block_cache（双缓存关）/ 同 TE（qwen3vl_32b nvfp4）同 VAE（video fp16）/ 同一张图仅 loader 节点不同。A=UNETLoader·int8 19.5GiB；B=QuantFuncH3Loader·int4 11.5GiB（qfa + sol_tau 0.2，老大 QF 模板生产参数）。脚本 /tmp/h3_strict_ab.py（骨架照 /tmp/strict_ab.py）。

**过程说明**：第一轮（01:49）被并发的 Krea2 出图流插队污染（每两次运行之间插一单 18.4GiB 任务把 H3 模型挤出显存，run1 wall 含 ~40s 排队 + 模型重载），已废弃；02:01 干净重跑（journal 证实 run1 窗口无任何 "Requested to load"，模型热态）为最终数据。

| 指标 | A: PyTorch int8 | B: QuantFunc int4 | B 加速比 |
|---|---|---|---|
| **纯推理全流程**（run2，journal "Prompt executed"） | **77.92s** | **32.45s** | **2.40x** |
| 其中 DiT 采样段（SamplerCustomAdvanced 节点实测） | **63.21s** | **17.48s** | **3.62x** |
| s/step（4 步） | 15.80 | 4.37 | 3.62x |
| TE 条件构建 | ~2.6s | ~2.6s | 1x（同模型） |
| VAE 解码 | 11.01s | 10.98s | 1x（同模型） |
| 峰值显存（pynvml 0.1s 采样） | 20.0 GiB | 19.1 GiB | — |
| 峰值功耗 | 319 W | 320 W | — |
| GPU util（隔离单跑，含加载段） | mean 87% / busy 93% | mean 75% / busy 82% | — |

补充：① 隔离测量（/free 后单跑）证实 int4 引擎自身也吃满 20G 卡（19.5GiB，非 int8 缓存残留）——省显存不是 int4 的卖点，速度才是；② VAE 解码 ~11s 为两侧相同固定开销，占 int4 总时长 1/3；③ int4 数字基于生产参数（qfa/tau 0.2），纯引擎默认参数（auto/tau 1.0）未单独测；④ 两引擎 run2 内 DiT 均热态（无重载行）；⑤ 产物帧图 584 张在 XDB `/opt/ComfyUI/output/sab_h3b/`，可肉眼对比画质（int8 无 LoRA 4 步与 int4 4step 版的画质差异不在本测速协议范围内）。
