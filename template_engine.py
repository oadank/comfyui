# template_engine.py - ComfyUI 工作流模板引擎
# 职责：扫描 templates/*.json（ComfyUI UI 格式）→ 转 API 格式 → 注入参数 → 提交
# 设计目标：用户直接丢 ComfyUI 前端导出的工作流 JSON 进 templates/ 即可用（网页端 + API 端）
import json
import os
import random
import threading
import time
import urllib.request
import config

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates')
_OBJECT_INFO_CACHE = None
_OBJECT_INFO_TS = 0
_OBJECT_INFO_TTL = 3600  # 1 小时刷新一次节点定义
_OBJECT_INFO_LOCK = threading.Lock()

# ComfyUI 前端 INT widget 的 control_after_generate 标记值（转换时要跳过）
_CONTROL_VALUES = {'fixed', 'randomize', 'increment', 'decrement'}

# 需要注入"提示词"的节点类型（text 输入）
_PROMPT_NODE_TYPES = ('CLIPTextEncode', 'CLIPTextEncodeFlux', 'CLIPTextEncodeSDXL',
                      'TextEncodeQwenImage21', 'TextEncodeQwenImageEdit', 'TextEncodeQwenImageEditPlus',
                      'MiniMaxH3ImageToVideo',
                      # [2026-10-27] Krea2 图像编辑链：缺这条时网关传的 prompt 被静默丢弃，
                      # 「角色设定四视图」只能永远跑模板存的那句四视图指令。
                      'Krea2EditGroundedEncode')
# [2026-09-22] 提示词输入名不是 text 的节点类型 -> 真实 widget 名
_PROMPT_INPUT_NAME = {'TextEncodeQwenImage21': 'prompt',
                      'TextEncodeQwenImageEdit': 'prompt',
                      'TextEncodeQwenImageEditPlus': 'prompt',
                      'MiniMaxH3ImageToVideo': 'prompt',
                      'Krea2EditGroundedEncode': 'prompt'}
# 尺寸注入节点
_LATENT_NODE_TYPES = ('EmptyLatentImage', 'EmptySD3LatentImage', 'EmptyFluxLatentImage')
# 图生图：图片输入节点
_IMAGE_INPUT_NODES = ('LoadImage',)
# 输出节点（决定生成产物类型）
_IMAGE_OUTPUT_NODES = ('SaveImage', 'PreviewImage', 'SaveImageAdvanced')
_VIDEO_OUTPUT_NODES = ('SaveVideo', 'VHS_VideoCombine')
# 反推节点（说明模板是"反推+生成"流程，前端走两步）
_CAPTION_NODES = ('ImageCaptionNode', 'Caption', 'WD14Tagger', 'JoyCaption')


def get_object_info():
    """拉取 XDN ComfyUI 节点定义（缓存 1h）。失败时返回 None（转换退化为启发式）"""
    global _OBJECT_INFO_CACHE, _OBJECT_INFO_TS
    now = time.time()
    if _OBJECT_INFO_CACHE is not None and now - _OBJECT_INFO_TS < _OBJECT_INFO_TTL:
        return _OBJECT_INFO_CACHE
    with _OBJECT_INFO_LOCK:
        if _OBJECT_INFO_CACHE is not None and time.time() - _OBJECT_INFO_TS < _OBJECT_INFO_TTL:
            return _OBJECT_INFO_CACHE
        try:
            with urllib.request.urlopen(f'{config.COMFY_URL}/object_info', timeout=30) as r:
                _OBJECT_INFO_CACHE = json.loads(r.read().decode('utf-8'))
                _OBJECT_INFO_TS = time.time()
        except Exception as e:
            print(f'[tpl] object_info 拉取失败: {e}', flush=True)
            _OBJECT_INFO_CACHE = None
            _OBJECT_INFO_TS = now
        return _OBJECT_INFO_CACHE


def _node_def(oi, class_type):
    """返回节点定义或 None"""
    if not oi:
        return None
    nd = oi.get(class_type)
    return nd.get('input', {}) if nd else None


def _dynamic_combo_subs(oi, class_type, input_name, chosen):
    """[2026-10-27] COMFY_DYNAMICCOMBO_V3（如 SaveImageAdvanced.format）子输入名列表。

    动态 combo 选定主值后会动态展开子输入（如 format=png → bit_depth / input_color_space）。
    ComfyUI 0.42 的 API 要求用点号名传（'format.bit_depth'），平铺会被判 missing required input。
    实测证据：远端 /prompt 只认 'format.bit_depth' 与完整对象两种写法，平铺和只有 format 都 400。
    返回按 options 里 required 顺序的子输入名；找不到定义时返回空列表。
    """
    nd = _node_def(oi, class_type)
    if not nd:
        return []
    for sec in ('required', 'optional'):
        vdef = nd.get(sec, {}).get(input_name)
        if isinstance(vdef, list) and len(vdef) > 1 and isinstance(vdef[1], dict):
            for opt in (vdef[1].get('options') or []):
                if isinstance(opt, dict) and opt.get('key') == chosen:
                    subs = (opt.get('inputs') or {}).get('required') or {}
                    return list(subs.keys())
            return []
    return []


def _input_type(oi, class_type, input_name):
    """查询某节点某输入的类型（INT/FLOAT/STRING/BOOLEAN/COMBO列表/MODEL等）"""
    nd = _node_def(oi, class_type)
    if not nd:
        return None
    for section in ('required', 'optional'):
        v = nd.get(section, {}).get(input_name)
        if v is None:
            continue
        return v[0] if isinstance(v, (list, tuple)) else v
    return None


def _is_combo(typ):
    return isinstance(typ, (list, tuple)) and typ and not isinstance(typ[0], dict)


# [2026-10-02] QuantFunc loader 的 widgets_values 序列化特例（实测官方工作流反推）：
# hidden 的 model_config 占第 2 位，且 sol_tau/step_cache/block_cache 在默认值时不出现在
# widgets_values 里。两种实测布局：
#   5 值（Krea2/Qwen）: [transformer, model_config, attention_backend, quality_enhance, pinned_memory]
#   9 值（H3）        : [transformer, model_config, attention_backend, sol_tau, step_cache,
#                       block_cache, quality_enhance, audio_enhance, pinned_memory]
_QUANTFUNC_LOADERS = ('QuantFuncKrea2Loader', 'QuantFuncQwenImage21Loader', 'QuantFuncH3Loader',
                      'QuantFuncLTXLoader')


def _apply_quantfunc_loader(api, nid, node, wv):
    ct = node['type']
    inputs = api[nid]['inputs']
    if not wv:
        return
    inputs['transformer'] = wv[0]
    if len(wv) >= 3:
        inputs['attention_backend'] = wv[2]
    if len(wv) >= 9:  # H3/LTX 完整布局
        inputs['model_config'] = wv[1]
        inputs['sol_tau'] = wv[3]
        inputs['step_cache'] = wv[4]
        if len(wv) > 5:
            inputs['block_cache'] = wv[5]
        inputs['quality_enhance'] = wv[6]
        if ct in ('QuantFuncH3Loader', 'QuantFuncLTXLoader'):
            inputs['audio_enhance'] = wv[7]
        inputs['pinned_memory'] = wv[8]
    elif len(wv) >= 5:  # Krea2/Qwen 精简布局
        inputs['model_config'] = wv[1]
        inputs['quality_enhance'] = wv[3]
        inputs['pinned_memory'] = wv[4]


# 动态节点 widgets_values 序列化顺序特例（实测反推）：
# NunchakuQwenImageLoraStackV3 前端重排 widgets 后序列化，顺序 = 
# [control(🔢显示), lora_count, toggle_all, cpu_offload, save_precompiled,
#  (name_1, ?, strength_1, name_2, ?, strength_2, ...)]（每 slot 中间值忽略，
#  enabled 保持默认 True）。实测 2509/2511/2512 一致。
_DYNAMIC_WIDGET_ORDER = {
    'NunchakuQwenImageLoraStackV3': ['lora_count', 'toggle_all', 'cpu_offload',
                                     'save_precompiled_lora'],
    'NunchakuZImageTurboLoraStackV4': ['lora_count', 'toggle_all', 'cpu_offload',
                                       'save_precompiled_lora'],
}
# 动态节点每 slot 序列化：位置 i 对应 widgets_values 索引偏移
# 头部固定占 5 个值 [control, lora_count, toggle_all, cpu_offload, save_precompiled]
# 之后每 slot 3 个值：[name, <跳过>, strength]


def _apply_dynamic_lora(api, nid, node, wv):
    """Nunchaku LoRA Stack 动态节点专用：按实测序列化顺序解析 widgets_values。
    V3: [control, lora_count, toggle_all, cpu_offload, save_precompiled, (name, ?, strength)...]
    V4: [control, lora_count, toggle_all, ?, (name, strength, enabled)...] 已实测 name/strength 位置
    """
    inputs = api[nid]['inputs']
    ct = node['type']
    # 头部 5 值（索引 0-4）：control 显示值忽略；1=lora_count, 2=toggle_all, 3=cpu_offload, 4=save_precompiled
    if len(wv) >= 5:
        inputs['lora_count'] = wv[1]
        inputs['toggle_all'] = wv[2]
        if ct == 'NunchakuQwenImageLoraStackV3':
            inputs['cpu_offload'] = wv[3]
            inputs['save_precompiled_lora'] = wv[4]
        else:
            # V4 无 cpu_offload：头部 [control, lora_count, toggle_all, ?, ...] 第 4 位是 save_precompiled
            inputs['save_precompiled_lora'] = wv[3]
    # 每 slot 解析：从索引 5 开始，按 [name, <skip>, strength]（V3）或 [name, strength, <skip>]（V4）
    count = int(wv[1]) if len(wv) >= 2 and str(wv[1]).lstrip('-').isdigit() else 2
    idx = 5
    if ct == 'NunchakuQwenImageLoraStackV3':
        for i in range(1, count + 1):
            base = 5 + (i - 1) * 3
            if base + 2 < len(wv):
                inputs[f'lora_name_{i}'] = wv[base]
                inputs[f'lora_strength_{i}'] = wv[base + 2]
    else:
        # V4：从 idx=5 起，[name, strength, enabled] 交替，enabled 是 bool 值
        slot = 1
        while idx < len(wv) and slot <= count:
            if isinstance(wv[idx], str):
                inputs[f'lora_name_{slot}'] = wv[idx]
                if idx + 1 < len(wv):
                    inputs[f'lora_strength_{slot}'] = wv[idx + 1]
                slot += 1
                idx += 2
            else:
                idx += 1
    return inputs


def _inject_duration(ui_data, seconds):
    """[2026-08-20] 把前端时长（秒）写入视频模板里标题为「秒」的 PrimitiveFloat 节点
    （默认 id=135）。该节点下游接了 SimpleMath+ 计算器，会自动换算帧数。
    找不到匹配节点则跳过（不影响生图等其它模板）。"""
    for node in (ui_data.get('nodes') or []):
        if node.get('type') == 'PrimitiveFloat' and (node.get('title') == '秒' or node.get('id') == 135):
            wv = list(node.get('widgets_values') or [])
            if wv:
                wv[0] = seconds
                node['widgets_values'] = wv
            return


_RS_ASPECTS = [
    ("1:1 (Square)", 1.0),
    ("2:3 (Portrait Photo)", 2 / 3),
    ("3:2 (Photo)", 3 / 2),
    ("3:4 (Portrait Standard)", 3 / 4),
    ("4:3 (Standard)", 4 / 3),
    ("9:16 (Portrait Widescreen)", 9 / 16),
    ("16:9 (Widescreen)", 16 / 9),
    ("21:9 (Ultrawide)", 21 / 9),
]


def _inject_resolution(ui_data, width, height):
    """[2026-11-06 老大令] 让 width/height 真的生效（原来只改 aspect_ratio，
    总像素永远锁在 ResolutionSelector 的 0.5MP → 960×544，再被 ImageScaleBy 2× 硬拉到
    1920×1088，出来的 1920 是假的）。

    做法：
      1) ResolutionSelector：aspect 取最接近请求比例的预设，megapixels = 请求总像素，
         multiple 收到 8（减小对齐误差）；
      2) ImageScaleBy：把倍数改成「目标宽 ÷ 实际生成宽」，不再无脑 2×。
    模板里没有这两个节点的（编辑/反推类）自动跳过。"""
    try:
        w, h = float(width), float(height)
    except (TypeError, ValueError):
        return
    if w <= 0 or h <= 0:
        return
    nodes = ui_data.get('nodes') or []
    rs = [n for n in nodes if n.get('type') == 'ResolutionSelector']
    if not rs:
        return
    want = w / h
    best = min(_RS_ASPECTS, key=lambda x: abs(x[1] - want))
    label, ar = best[0], best[1]
    mp = max(0.1, min(16.0, round(w * h / 1e6, 1)))
    for n in rs:
        n['widgets_values'] = [label, mp, 8]
    # ResolutionSelector 的实际算法：按总像素与比例开方，再对 multiple 向下对齐
    gw = (mp * 1e6 * ar) ** 0.5
    gh = gw / ar
    gw = max(64.0, gw // 8 * 8)
    gh = max(64.0, gh // 8 * 8)
    scale = round(w / gw, 4) if gw else 1.0
    touched = 0
    for n in nodes:
        if n.get('type') != 'ImageScaleBy':
            continue
        wv = list(n.get('widgets_values') or [])
        if len(wv) < 2:
            continue
        try:
            cur = float(wv[1])
        except (TypeError, ValueError):
            continue
        if cur <= 1.001:          # 本来就不放大的不动
            continue
        wv[1] = scale
        n['widgets_values'] = wv
        touched += 1
    print('[resolution] 请求 %dx%d -> %s %.1fMP，生成约 %dx%d，放大 x%.3f（%d 个节点）'
          % (w, h, label, mp, gw, gh, scale, touched), flush=True)


def _inject_video_prompt(ui_data, prompt):
    """[2026-08-20] 视频模板提示词注入：MiniMaxH3 的 prompt 输入来自 CR Text（Comfyroll）
    等文本节点，原 _apply_params 只处理 CLIPTextEncode（图片用），CR Text 的 text widget
    从未被覆盖 → 视频一直用模板残留的演示提示词（COMFYUI 片头/导演署名水印）。
    这里沿 H3.prompt 输入链路找到文本源节点，把用户 prompt 写入其 text widget。
    仅当该文本节点的 text 输入无人连线（widget 值）才覆盖，避免误伤外部输入。"""
    if not prompt:
        return
    nodes = ui_data.get('nodes') or []
    by_id = {n['id']: n for n in nodes}
    links = {l[0]: l for l in (ui_data.get('links') or [])}
    for n in nodes:
        if 'MiniMaxH3' not in (n.get('type') or ''):
            continue
        for inp in n.get('inputs') or []:
            if inp.get('name') != 'prompt':
                continue
            lk = inp.get('link')
            if lk is None or lk not in links:
                continue
            src = by_id.get(links[lk][1])
            if not src:
                continue
            st = src.get('type') or ''
            # 直接文本源：CR Text 等，text 输入无人连线 → widget 在 widgets_values[0]
            if 'Text' in st and not _has_link_input(src, 'text', links):
                wv = src.get('widgets_values')
                if isinstance(wv, list) and wv:
                    wv[0] = prompt
                    return
            # text 输入有连线 → 沿链上溯一层（如 Primitive 中转 → CR Text）
            for sinp in src.get('inputs') or []:
                if sinp.get('name') != 'text':
                    continue
                slk = sinp.get('link')
                if slk is not None and slk in links:
                    src2 = by_id.get(links[slk][1])
                    if src2 and 'Text' in (src2.get('type') or '') and not _has_link_input(src2, 'text', links):
                        wv2 = src2.get('widgets_values')
                        if isinstance(wv2, list) and wv2:
                            wv2[0] = prompt
                            return


def _has_link_input(node, name, links):
    """判断节点的某输入槽是否被连线（被连线则不覆盖 widget 值）"""
    for inp in node.get('inputs') or []:
        if inp.get('name') == name and inp.get('link') is not None:
            return True
    return False


def _inject_ratio(ui_data, ratio):
    """把比例写入 ResolutionSelector 的 aspect_ratio widget（widgets_values[0]）。
    [2026-09-29] 支持短名: "16:9" / "横版" / "landscape" → "16:9 (Widescreen)"。
    模板里 Krea2/QW_image2.1 文生图默认写死 9:16 竖版，不注入就永远竖图。"""
    if not ratio:
        return
    r = str(ratio).strip()
    # 短名 → ComfyUI combo 全名
    aliases = {
        '16:9': '16:9 (Widescreen)', '16/9': '16:9 (Widescreen)',
        '横版': '16:9 (Widescreen)', '横屏': '16:9 (Widescreen)',
        'landscape': '16:9 (Widescreen)', 'widescreen': '16:9 (Widescreen)',
        '9:16': '9:16 (Portrait Widescreen)', '9/16': '9:16 (Portrait Widescreen)',
        '竖版': '9:16 (Portrait Widescreen)', '竖屏': '9:16 (Portrait Widescreen)',
        'portrait': '9:16 (Portrait Widescreen)',
        '1:1': '1:1 (Square)', 'square': '1:1 (Square)', '方图': '1:1 (Square)',
        '3:4': '3:4 (Portrait Standard)', '4:3': '4:3 (Landscape Standard)',
    }
    rl = r.lower()
    if rl in aliases:
        r = aliases[rl]
    for node in (ui_data.get('nodes') or []):
        if node.get('type') == 'ResolutionSelector':
            wv = list(node.get('widgets_values') or [])
            if wv:
                wv[0] = r
                node['widgets_values'] = wv
            return
        # 兜底：任意潜空间节点都要改（有的模板不走 ResolutionSelector）
        # [2026-10-27] 原来硬写 EmptyLatentImage，EmptySD3LatentImage / EmptyFluxLatentImage
        # 一律收不到 ratio → 「角色设定四视图」传 9:16/3:4 全被无视，永远 1536×1024。
        if node.get('type') in _LATENT_NODE_TYPES:
            wv = list(node.get('widgets_values') or [])
            if len(wv) >= 2:
                wh = _ratio_to_wh(r)
                if wh:
                    wv[0], wv[1] = wh
                    node['widgets_values'] = wv


def _ratio_to_wh(ratio_name):
    """combo 全名 → (width, height)"""
    m = {
        '16:9 (Widescreen)': (1536, 864), '9:16 (Portrait Widescreen)': (864, 1536),
        '1:1 (Square)': (1024, 1024), '3:4 (Portrait Standard)': (768, 1024),
        '4:3 (Landscape Standard)': (1024, 768), '21:9 (Ultrawide)': (1680, 720),
    }
    return m.get(ratio_name)

def _ratio_from_wh(w, h):
    """width/height → ResolutionSelector combo 全名。决定横竖版的关键。"""
    try:
        w = float(w); h = float(h)
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None
    if h > w * 1.2:
        return '9:16 (Portrait Widescreen)'
    if h > w * 1.05:
        return '3:4 (Portrait Standard)'
    if w > h * 1.2:
        return '16:9 (Widescreen)'
    return '1:1 (Square)'


def _collapse_uuid_passthroughs(ui_data):
    """[2026-08-20] 处理工作流里的 UUID 型透传节点（如显存/内存清理类，type=36位UUID、
    inputs=['anything']、outputs=['output']）。这类节点 XDN 未注册（/prompt 400 missing_node_type），
    且是纯透传（不改数据），故在转换前【内联】：
    - 输出有连接 → 下游 link 直接改指上游来源（数据直通）
    - 输出无连接（死胡同）→ 直接删除
    有 widgets 的真实节点（如 Interpolate #546，inputs[0]='images'）不匹配签名，不受影响。"""
    import re
    nodes = ui_data.get('nodes') or []
    links = ui_data.get('links') or []
    if not nodes or not links:
        return
    uuid_re = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
    by_link = {l[0]: l for l in links}
    passthru = {}
    for n in nodes:
        t = n.get('type') or ''
        if not uuid_re.match(t):
            continue
        inps = n.get('inputs') or []
        outs = n.get('outputs') or []
        if not inps or not outs:
            continue
        if inps[0].get('name') != 'anything' or outs[0].get('name') != 'output':
            continue  # 非透传签名（如 Interpolate #546），保留
        in_link = inps[0].get('link')
        if in_link is None:
            continue
        passthru[n['id']] = (in_link, outs[0].get('link'))
    if not passthru:
        return
    # 内联：从透传节点出发的 link 改指上游来源（数据直通）
    for pid, (in_link, _out_link) in passthru.items():
        src = by_link.get(in_link)
        if not src:
            continue
        up_node, up_slot = src[1], src[2]
        for l in links:
            if l[1] == pid:
                l[1] = up_node
                l[2] = up_slot
    # 删除透传节点及其剩余 links
    ui_data['nodes'] = [n for n in nodes if n['id'] not in passthru]
    ui_data['links'] = [l for l in links if l[1] not in passthru and l[3] not in passthru]


_PATH_INPUT_KEYS = {
    'unet_name', 'ckpt_name', 'lora_name', 'vae_name',
    'clip_name', 'clip_name1', 'clip_name2', 'clip_name3', 'clip_name4',
    'control_net_name', 'style_model_name', 'upscale_model', 'gligen_name',
    'sams_path', 'audio_file', 'video_file', 'pose_file', 'prompt_file',
}


def _normalize_path_sep(api):
    """把工作流里模型/LoRA 等文件的路径分隔符校正成【当前后端系统】的格式。

    同一套模板在 XDN(Windows) 与 XDB(Debian) 之间共用：
      - Windows 后端：ComfyUI 的 get_filename_list 返回 'Krea2\\foo.safetensors'
      - Linux  后端：返回 'Krea2/foo.safetensors'
    分隔符不匹配会被 ComfyUI 判成 "Value not in list" → 整个 prompt 400。
    """
    try:
        osname = config.backend_os_name()
    except Exception:
        osname = ''
    if not osname:
        return
    sep = '\\' if osname == 'nt' else '/'

    def walk(obj):
        if isinstance(obj, dict):
            for k, v in list(obj.items()):
                if isinstance(v, str) and k in _PATH_INPUT_KEYS and ('\\' in v or '/' in v):
                    obj[k] = v.replace('/', sep).replace('\\', sep)
                elif isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(api)


# [2026-10-28] Z-Image 三旋钮：请求参数名 → LoRA 文件名特征串
# 语义与最佳值见 skills/comfyui-ops/references/zimage.md
# [2026-11-01] 加 lora_combat：H3 通用表演增强（文戏/武戏都吃），0=关、0.4=开
LORA_KNOBS = (
    ('lora_fqwz', 'Cc-FQWZ'),   # 细节量 / 真实质感，甜点 0.65
    ('lora_nipp', '_nipp'),     # 五官立体 / 媚感，甜点 0.5
    ('lora_baipi', '白皮'),      # 漂白，默认 0，上限 0.3
    ('lora_combat', 'H3_Combat_V2'),  # H3 Combat Base V2：镜内动作量/受击累积，甜点 0.4
)


def _inject_loras(ui_data, knob_params):
    """按文件名特征串匹配 LoraLoaderModelOnly/LoraLoader，覆盖强度。
    未命中的旋钮保持模板原值；返回实际生效的 [(node_id, 特征串, 强度)]。"""
    hit = []
    for node in (ui_data.get('nodes') or []):
        ntype = node.get('type')
        if ntype not in ('LoraLoaderModelOnly', 'LoraLoader'):
            continue
        wv = node.get('widgets_values')
        if not isinstance(wv, list) or not wv or not isinstance(wv[0], str):
            continue
        name = wv[0].replace('\\', '/')
        for key, pat in LORA_KNOBS:
            if key not in knob_params or pat not in name:
                continue
            val = knob_params[key]
            if ntype == 'LoraLoader' and len(wv) > 2:
                wv[2] = val       # LoraLoader: [name, strength_model, strength_clip]
            elif len(wv) > 1:
                wv[1] = val
            hit.append((node.get('id'), pat, val))
            break
    return hit


def ui_to_api(ui_data, params=None, object_info=None, save_prefix='tpl/out'):
    """ComfyUI UI 格式 → API 格式。
    params: 可选注入参数 {prompt, width, height, seed, steps, image(远程文件名), prompt2}
    ​返回 (api_payload, meta) 或抛异常"""
    params = params or {}
    oi = object_info if object_info is not None else get_object_info()
    # [2026-08-20] UUID 透传节点（显存/内存清理类）内联：XDN 未注册，折叠为直连避免 400。
    # 必须在捕获 nodes/links 之前调用（它原地改写 ui_data）
    _collapse_uuid_passthroughs(ui_data)
    nodes = ui_data.get('nodes') or []
    links = {l[0]: l for l in (ui_data.get('links') or [])}
    # link: [link_id, from_node, from_slot, to_node, to_slot, type]

    by_id = {n['id']: n for n in nodes}
    # [2026-08-19] 用户明确要求「不要剥离节点，怕出问题」：所有节点原样发往 XDN 执行，
    # 包括 PreviewImage / MarkdownNote / Label / ShowText / ImageCaptionNode / Image Comparer 等。
    # 因此这里不再剔除任何节点（_SKIP_CLASS 置空）。
    # 说明：
    #  - 反推模板在【部署副本】里已经把 caption 链（ImageCaptionNode→ShowText→...）剥掉、
    #    正面 CLIPTextEncode 的 text 置空，由 /reverse_prompt（本机 Ollama）填提示词；
    #    所以这里即便不剔除，部署副本里也已无 caption 节点。
    #  - 图片类模板若只有 PreviewImage 没有 SaveImage，由下方 _ensure_save_image 仅【追加】
    #    SaveImage（保留 PreviewImage），保证网页能下载产物。
    # [2026-10-02] 纯注释节点（MarkdownNote/Note/Label）XDN 未注册，原样发必 400
    #  （QuantFunc 官方工作流实测），剥离它们不影响任何功能节点，故加入跳过清单。
    _SKIP_CLASS = ('MarkdownNote', 'Note', 'Label')

    # [2026-08-20] 时长注入：前端下拉选秒数 → 写入「秒」PrimitiveFloat(#135)，
    # 下游 SimpleMath+ 计算器自动算帧数（仅视频模板存在该节点）
    if params and params.get('duration') is not None:
        _inject_duration(ui_data, params['duration'])
    # [2026-08-20] 视频提示词注入：H3 的 prompt 输入来自 CR Text（Comfyroll），引擎原注入
    # 逻辑只处理 CLIPTextEncode（图片用），CR Text 从未被覆盖 → 视频一直用模板残留的
    # 演示提示词（COMFYUI 片头/导演署名水印）。这里沿 H3.prompt 链路写用户提示词。
    if params and params.get('prompt') is not None:
        _inject_video_prompt(ui_data, params['prompt'])
    # [2026-08-20] 文生视频宽高比注入：前端比例下拉 → ResolutionSelector 的 aspect_ratio
    # widget（0.5K 总像素下决定横竖/比例）。首尾帧等模板无此节点，自动跳过。
    # [2026-09-29] 文生图同样认 width/height → 推导比例；否则 Krea2/QW 模板永远竖版
    if params and params.get('ratio'):
        _inject_ratio(ui_data, params['ratio'])
    elif params and params.get('width') and params.get('height'):
        _derived = _ratio_from_wh(params['width'], params['height'])
        if _derived:
            _inject_ratio(ui_data, _derived)
    # [2026-11-06] 显式宽高优先级最高：同时定 ResolutionSelector 的总像素 + 放大倍数，
    # 否则分辨率永远被锁在模板的 0.5MP，1920 是 2× 放大出来的假高清。
    if params and params.get('width') and params.get('height'):
        _inject_resolution(ui_data, params['width'], params['height'])
    # [2026-10-28] Z-Image 三旋钮强度覆盖（lora_fqwz / lora_nipp / lora_baipi）
    if params and any(k in params for k, _ in LORA_KNOBS):
        _hit = _inject_loras(ui_data, {k: float(params[k]) for k, _ in LORA_KNOBS
                                      if params.get(k) is not None})
        if _hit:
            print('[lora-knob] 覆盖 %s' % (_hit,), flush=True)

    api = {}
    meta = {'class_type': {}, 'output': None, 'has_caption': False, 'img2img': False}

    # 第一遍：记录每个节点是否有 link 输入（用于判断 widget 是否已被链接覆盖）
    for node in nodes:
        if node.get('mode') == 4:  # bypass 节点跳过
            continue
        nid = str(node['id'])
        ct = node['type']
        if ct in _SKIP_CLASS:
            meta['has_caption'] = meta['has_caption'] or ct in _CAPTION_NODES
            continue
        meta['class_type'][nid] = ct
        if ct in _IMAGE_INPUT_NODES and any(i.get('link') for i in node.get('inputs', [])):
            pass
        api[nid] = {'class_type': ct, 'inputs': {}}

    # 第二遍：填充 inputs（widget 值 + link）
    widget_seed_map = {}  # node_id -> seed widget 名称
    for node in nodes:
        if node.get('mode') == 4:
            continue
        nid = str(node['id'])
        ct = node['type']
        if nid not in api:  # 已被剔除（反推/预览节点）
            continue
        inputs = api[nid]['inputs']
        # [2026-08-20] VHS_VideoCombine 等节点的 widgets_values 是【单个 dict】（非列表），
        # 按输入名取值；其余节点是列表按序消费
        wv_raw = node.get('widgets_values')
        wv_is_dict = isinstance(wv_raw, dict)
        wv = wv_raw if wv_is_dict else list(wv_raw or [])
        wi = 0

        # 动态节点（Nunchaku LoRA Stack）：widgets_values 序列化顺序与 inputs 不同，
        # 走专用解析（实测反推的映射）
        if ct in _DYNAMIC_WIDGET_ORDER:
            _apply_dynamic_lora(api, nid, node, wv)
            for inp in node.get('inputs') or []:
                link_id = inp.get('link')
                if link_id is not None and link_id in links:
                    l = links[link_id]
                    src_id = str(l[1])
                    if src_id in api:
                        inputs[inp['name']] = [src_id, l[2]]
            continue

        # [2026-10-02] QuantFunc loader：widgets_values 序列化含 hidden model_config 且
        # 省略默认值 widget，通用按序消费会错位（实测 attention_backend 吃到 model_config
        # 的值），走专用解析
        if ct in _QUANTFUNC_LOADERS and not wv_is_dict:
            _apply_quantfunc_loader(api, nid, node, wv)
            for inp in node.get('inputs') or []:
                link_id = inp.get('link')
                if link_id is not None and link_id in links:
                    l = links[link_id]
                    src_id = str(l[1])
                    if src_id in api:
                        inputs[inp['name']] = [src_id, l[2]]
            continue

        # 先填 link 输入（连接关系与 widget 消费顺序独立）
        # 注意：ComfyUI UI 的 inputs 数组顺序 = widget 渲染顺序（含 link 输入占位），
        # 但 widgets_values 只含 widget 值。所以先解析 inputs，widget 输入按序消费 wv。
        _aggr = {}  # autogrow 槽位（'images.image_1'）聚合：base 名 -> [(槽位号, ref)]
        for inp in node.get('inputs') or []:
            name = inp.get('name')
            link_id = inp.get('link')
            is_widget_inp = 'widget' in inp
            if link_id is not None and link_id in links:
                l = links[link_id]
                src_id = str(l[1])
                if is_widget_inp:
                    # widget 输入被 link 覆盖：用 link 值，但 widgets_values 位置照常推进
                    if src_id in api:
                        inputs[name] = [src_id, l[2]]
                    if wi < len(wv):
                        wi += 1
                elif src_id in api:  # 纯 link 输入（非 widget），不消费 wv
                    # [2026-10-26] autogrow 可变槽位：ComfyUI 0.42 前端序列化成
                    # 'images.image_1' 点名（如 TextEncodeQwenImage21 的参考图槽），
                    # API 层实为单个列表输入 'images'——聚合到 base 名、按槽位号排序
                    if '.' in name:
                        base, _, slot = name.rpartition('.')
                        if slot.isdigit():
                            _aggr.setdefault(base, []).append((int(slot), [src_id, l[2]]))
                        else:
                            inputs[name] = [src_id, l[2]]
                    else:
                        inputs[name] = [src_id, l[2]]
            elif is_widget_inp:
                # widget 输入：从 wv 消费
                if wv_is_dict:
                    # dict 型 widgets_values（VHS 等）：按输入名直接取值
                    val = wv.get(name)
                    if val is not None:
                        inputs[name] = val
                elif wi < len(wv):
                    val = wv[wi]
                    wi += 1
                    # control_after_generate 处理：INT 类 widget 在 ComfyUI 前端
                    # 会存成 [value, "fixed"/"randomize"] 两个值。判断依据：
                    # 该输入类型是 INT 且 object_info 元数据带 control_after_generate，
                    # 或启发式：当前值是数字、下一个值是 control 字符串
                    typ = _input_type(oi, ct, name)
                    is_int = typ == 'INT'
                    nd_def = _node_def(oi, ct)
                    has_cag = False
                    if nd_def:
                        for sec in ('required', 'optional'):
                            vdef = nd_def.get(sec, {}).get(name)
                            if isinstance(vdef, list) and len(vdef) > 1 and isinstance(vdef[1], dict):
                                if vdef[1].get('control_after_generate'):
                                    has_cag = True
                                break
                    next_is_control = (wi < len(wv) and isinstance(wv[wi], str)
                                       and wv[wi] in _CONTROL_VALUES)
                    if (is_int and (has_cag or next_is_control)) and wi < len(wv) and isinstance(wv[wi], str) and wv[wi] in _CONTROL_VALUES:
                        wi += 1  # 跳过 control 标记
                    # hidden/未定义 widget（如 LoadImage.upload）不注入，避免多余字段
                    hidden = True  # 默认：查不到定义就当 hidden（安全跳过）
                    if nd_def:
                        for sec in ('required', 'optional'):
                            vdef = nd_def.get(sec, {}).get(name)
                            if isinstance(vdef, list) and len(vdef) > 1 and isinstance(vdef[1], dict):
                                hidden = bool(vdef[1].get('hidden'))
                                break
                            elif vdef is not None:
                                hidden = False
                                break
                    if not hidden:
                        inputs[name] = val
                        # [2026-10-27] 动态 combo 子输入：主值选定后继续消费后续 wv 值，
                        # 用点号名输出（如 format=png → format.bit_depth / format.input_color_space）。
                        # 不处理会导致子值被当"多余"丢弃 → 远端 400 missing required input。
                        if typ == 'COMFY_DYNAMICCOMBO_V3':
                            for _sub in _dynamic_combo_subs(oi, ct, name, val):
                                if wi < len(wv):
                                    inputs['%s.%s' % (name, _sub)] = wv[wi]
                                    wi += 1

        # autogrow 聚合落盘：'images.image_N' 槽位合并成单个列表输入（按槽位号排序）
        for _base, _lst in _aggr.items():
            _lst.sort(key=lambda x: x[0])
            inputs[_base] = [ref for _, ref in _lst]

        # 检查 seed 类 widget：KSampler 的 seed 输入可能没有 link（随机种子在 widgets_values）
        # 由注入参数覆盖，见 _apply_params

    # 第三遍：参数注入（prompt/尺寸/seed/图片）
    _apply_params(api, by_id, params, oi, links)

    # 清理空输入（无值且无 link 的 widget 输入删掉，让 ComfyUI 用 default；
    # 但空字符串 '' 是合法 widget 值（如负面提示词留空），保留）
    for nid, nd in api.items():
        nd['inputs'] = {k: v for k, v in nd['inputs'].items() if v is not None}

    # 判断输出类型
    for nid, nd in api.items():
        ct = nd['class_type']
        if ct in _IMAGE_OUTPUT_NODES:
            meta['output'] = 'image'
        if ct in _VIDEO_OUTPUT_NODES:
            meta['output'] = 'video'
    if not meta['output']:
        meta['output'] = 'image'  # 默认按图片处理

    # 输出归一化：图片类模板若只有 PreviewImage（不落盘，网页拿不到产物），
    # 则【追加】一个 SaveImage（PreviewImage 保留）；视频类保留 VHS_VideoCombine。
    if meta['output'] == 'image':
        _ensure_save_image(api, meta, save_prefix)

    # 产物命名统一：模板自带的 filename_prefix（如 Interpolated-Upscaled / audio/ACE_Step）
    # 一律被 save_prefix 覆盖，让 ComfyUI 后端 output 目录里能直接看出模型与任务。
    _unify_save_prefix(api, save_prefix)

    _normalize_path_sep(api)
    return api, meta


# ---------------------------------------------------------------- 产物命名
# 统一格式：<模型短名>_<任务>_<月日-时分>_<ComfyUI 序号>.<ext>
#   例：krea2muse_t2i_1027-2218_00012_.png、h3_t2v_1027-2231_00003.mp4
_SAVE_NAME_MAP = {
    # 图像
    'Krea2 Turbo-文生图': ('krea2muse', 't2i'),
    'Krea2 Turbo-反推文生图': ('krea2muse', 'regen'),
    'Krea2 int8-文生图': ('krea2int8', 't2i'),
    'Krea2 int8-反推文生图': ('krea2int8', 'regen'),
    'Krea2 int8-角色设定四视图': ('krea2edit', 'edit'),
    'Krea2 int8-角色设定集': ('krea2sheet', 'sheet'),
    'QW_image2.1-文生图': ('qw', 't2i'),
    'QW_image2.1-图像编辑': ('qw', 'edit'),
    'Z-IMAGE文生图': ('zimage', 't2i'),
    'Z-IMAGE-反推文生图': ('zimage', 'regen'),
    # [2026-10-28 老大令] 三个 Ztest 测试模板已归档，改绑正式名（白皮2.8D@0.6 + 风情万种@0.65）
    'Z-IMAGE-Cc\u53ccLoRA': ('zimage', 'cc'),
    # 视频
    # [2026-11-01 老大定] 只留 3 份：文生 / 首尾帧 / 参考锁人物，全部武术四件套常开、后处理常开
    'minimax_h3-文生视频': ('h3', 't2v'),
    'minimax_h3-首尾帧生视频': ('h3', 'fl2v'),
    'minimax_h3-参考生视频': ('h3', 'ref2v'),
    # 音频
    'YuE2-music': ('yue2', 'music'),
    'YuE2-cover': ('yue2', 'cover'),
    'ACE-Step': ('acestep', 'music'),
    'StableAudio3': ('sa3', 'music'),
}


def now_tag():
    """文件名里的时间戳段，分钟级：1027-2218"""
    return time.strftime('%m%d-%H%M')


# 任务 -> ComfyUI output 下的子目录（img / video / audio 各归一类，便于后端翻看）
_SUBDIR_BY_TASK = {
    't2i': 'img', 'regen': 'img', 'edit': 'img', 'sheet': 'img', 'test': 'img', 'cc': 'img',
    't2v': 'video', 'i2v': 'video', 'l2v': 'video', 'fl2v': 'video', 'ref2v': 'video',
    'music': 'audio', 'cover': 'audio', 'speech': 'audio',
}


def auto_save_prefix(tpl_name, task=None, subdir=None):
    """模板名 -> '<img|video|audio>/<模型>_<任务>_<月日-时分>'。
    未登记的模板退化成 ASCII 短名 + t2i（落 img/）。"""
    if not tpl_name:
        return 'img/tpl_out_%s' % now_tag()
    # 只去 .json 后缀：模板名里本来就带 .1 / 0.65，用 splitext 会误切
    name = os.path.basename(str(tpl_name))
    if name.lower().endswith('.json'):
        name = name[:-5]
    model, tk = _SAVE_NAME_MAP.get(name, (None, None))
    if not model:
        raw = ''.join(ch.lower() if (ch.isascii() and ch.isalnum()) else '_' for ch in name)
        model = '_'.join(p for p in raw.split('_') if p)[:24] or 'tpl'
        tk = 't2i'
    tk = task or tk
    sd = subdir or _SUBDIR_BY_TASK.get(tk, 'img')
    return '%s/%s_%s_%s' % (sd, model, tk, now_tag())


def _unify_save_prefix(api, prefix):
    """把 payload 里所有带 filename_prefix 的节点统一改写成 prefix，返回改写个数。"""
    if not prefix:
        return 0
    n = 0
    for nd in api.values():
        ins = nd.get('inputs') if isinstance(nd, dict) else None
        if isinstance(ins, dict) and 'filename_prefix' in ins:
            ins['filename_prefix'] = prefix
            n += 1
    return n


def _ensure_save_image(api, meta, save_prefix='tpl/out'):
    """确保图片类模板有落盘输出：
    - 已有 SaveImage / SaveImageAdvanced → 不动（prefix 由 _unify_save_prefix 统一改写）
    - 只有 PreviewImage（或什么都没有）→ **追加**一个 SaveImage，PreviewImage 保留
      （PreviewImage 只写 temp 目录，ComfyUI 后端 output 里看不到，无法按模型名归档）"""
    cts = [nd['class_type'] for nd in api.values()]
    if 'SaveImage' in cts or 'SaveImageAdvanced' in cts:
        return 0
    # 找输出 IMAGE 的节点：VAEDecode 类节点的输出 0 就是 IMAGE（LATENT→IMAGE 解码）
    src_ref = None
    src_nid = None
    for nid, nd in api.items():
        if nd['class_type'] in ('VAEDecode', 'VAEDecodeTiled', 'VAEUtils_VAEDecodeTiled'):
            src_ref = [nid, 0]
            src_nid = nid
            break
    if src_ref:
        max_id = max(int(x) for x in api.keys())
        sv = str(max_id + 1)
        api[sv] = {'class_type': 'SaveImage',
                   'inputs': {'images': list(src_ref), 'filename_prefix': save_prefix}}


def _apply_params(api, by_id, params, oi, links=None):
    """把用户参数注入 API payload：
    - prompt → 提示词节点（CLIPTextEncode text / PrimitiveStringMultiline 输出）
    - prompt2 → 第二个提示词节点（负面等）
    - width/height → EmptyLatentImage 类
    - seed → KSampler
    - steps → KSampler
    - image → LoadImage（远程已上传文件名）
    - negative → 负面提示词节点（无则跳过）
    links: {link_id: [link_id, from_node, from_slot, to_node, to_slot, type]}，可选，用于反推流识别
    """
    prompt = params.get('prompt')
    prompt2 = params.get('prompt2')
    image = params.get('image')
    images = params.get('images')  # [首帧, 尾帧, ...] 按 LoadImage 节点顺序注入（视频首尾帧模板）
    links = links or {}

    # 收集节点信息
    prompt_nodes = []   # (nid, input_name)
    latent_nodes = []
    sampler_nodes = []
    noise_nodes = []   # RandomNoise（SamplerCustomAdvanced 链，蒸馏/turbo 模板）
    loadimg_nodes = []
    for nid, nd in api.items():
        ct = nd['class_type']
        if ct in _PROMPT_NODE_TYPES:
            prompt_nodes.append((nid, _PROMPT_INPUT_NAME.get(ct, 'text')))
        if ct in _LATENT_NODE_TYPES:
            latent_nodes.append(nid)
        if ct == 'KSampler':
            sampler_nodes.append(nid)
        if ct == 'RandomNoise':  # [2026-10-26] 蒸馏/turbo 模板无 KSampler，seed 走 noise_seed
            noise_nodes.append(nid)
        if ct in _IMAGE_INPUT_NODES:
            loadimg_nodes.append(nid)

    # 提示词注入：优先注入「KSampler positive 链路」指向的 CLIPTextEncode（真正的正面节点），
    # 其次 text 链路来自 caption 节点（反推流正面）；否则取第一个提示词节点。
    # 反推模板的正面 CLIPTextEncode 的 text 原本来自被剔除的 ImageCaptionNode 链路，
    # 注入后即为反推结果/用户 prompt；负面是静态文本节点。
    # [2026-10-27] 空 prompt 一律不覆盖：模板自带的提示词就是它的默认行为
    # （Krea2 编辑模板不填 prompt 时跑「四视图」原句，填了按填的编辑）。
    if prompt is not None and str(prompt).strip() and prompt_nodes:
        def _reaches_caption(node, seen):
            if not node or node.get('id') in seen:
                return False
            seen.add(node.get('id'))
            if node.get('type') in _CAPTION_NODES:
                return True
            # 中间节点（ShowText/Image Comparer 等）→ 沿其 link 输入继续上溯
            for inp in node.get('inputs') or []:
                lk = inp.get('link')
                if lk is None or lk not in links:
                    continue
                src = links[lk]
                if _reaches_caption(by_id.get(src[1]), seen):
                    return True
            return False
        # 1) KSampler positive 链路 → 正面节点
        positive_target = None
        for node in by_id.values():
            if node.get('type') != 'KSampler':
                continue
            for inp in node.get('inputs') or []:
                if inp.get('name') != 'positive':
                    continue
                lk = inp.get('link')
                if lk is None or lk not in links:
                    continue
                src = links[lk]
                sn = by_id.get(src[1])
                if sn and sn.get('type') in _PROMPT_NODE_TYPES:
                    positive_target = (str(src[1]), _PROMPT_INPUT_NAME.get(sn.get('type'), 'text'))
                    break
            if positive_target:
                break
        # 2) caption 链路目标（反推流正面：ImageCaptionNode → ShowText → CLIPTextEncode）
        caption_target = None
        if not positive_target:
            for nid, key in prompt_nodes:
                node = by_id.get(int(nid))
                if not node:
                    continue
                for inp in node.get('inputs') or []:
                    if inp.get('name') != key:
                        continue
                    lk = inp.get('link')
                    if lk is None or lk not in links:
                        continue
                    src = links[lk]
                    if _reaches_caption(by_id.get(src[1]), set()):
                        caption_target = nid
                        break
                if caption_target:
                    break
        if positive_target:
            api[positive_target[0]]['inputs'][positive_target[1]] = prompt
        elif caption_target:
            api[caption_target]['inputs']['text'] = prompt
        else:
            nid, key = prompt_nodes[0]
            api[nid]['inputs'][key] = prompt
    if prompt2 is not None and len(prompt_nodes) > 1:
        nid, key = prompt_nodes[1]
        api[nid]['inputs'][key] = prompt2

    # 尺寸注入（所有 latent 节点统一）
    if 'width' in params and latent_nodes:
        for nid in latent_nodes:
            api[nid]['inputs']['width'] = int(params['width'])
    if 'height' in params and latent_nodes:
        for nid in latent_nodes:
            api[nid]['inputs']['height'] = int(params['height'])

    # [2026-10-26] 没给 seed 就随机：网页 /generate 等调用方不传 seed 时，以前直接用模板里焊死的
    # seed（H3 模板 RandomNoise 是 596388582892513，模板导出的 control_after_generate=randomize
    # 这个标记在 UI→API 转换时被当控件值剥掉了），导致同 prompt 同参数重复提交命中 ComfyUI
    # 缓存拿回旧产物。这里补一句默认随机，显式传 seed 的调用方行为不变（仍可复现）。
    if params.get('seed') is None:
        params['seed'] = random.randint(1, 2 ** 31 - 1)

    # seed / steps 注入所有 KSampler
    if sampler_nodes:
        for nid in sampler_nodes:
            if 'seed' in params:
                api[nid]['inputs']['seed'] = int(params['seed'])
            if 'steps' in params:
                api[nid]['inputs']['steps'] = int(params['steps'])
            if 'cfg' in params:
                api[nid]['inputs']['cfg'] = float(params['cfg'])
            if 'denoise' in params:
                api[nid]['inputs']['denoise'] = float(params['denoise'])

    # [2026-10-26] RandomNoise（SamplerCustomAdvanced 链）seed 注入——turbo 蒸馏模板无 KSampler，
    # 不注入则每个请求都拿模板里焊死的 seed，同 prompt 永远出同一张图
    if noise_nodes and 'seed' in params:
        for nid in noise_nodes:
            api[nid]['inputs']['noise_seed'] = int(params['seed'])

    # 图片注入 LoadImage：images（按节点顺序，首帧→第1个 LoadImage、尾帧→第2个）优先，
    # 否则单 image 注入所有 LoadImage（图生图/反推模板）
    if images and loadimg_nodes:
        for idx, nid in enumerate(loadimg_nodes):
            if idx < len(images) and images[idx]:
                api[nid]['inputs']['image'] = images[idx]
        # [2026-11-01] 图比 LoadImage 节点多时的动态补口：追加 LoadImage 节点，挂到参考图
        # autogrow 槽位 `images.image_N`（TextEncodeQwenImage21 那套），顺序严格保持。
        # 🔴 不要改写成单个 `images` 列表输入：这台引擎序列化出来的就是点号槽位名，实测可跑通。
        _extra = [x for x in images[len(loadimg_nodes):] if x]
        if _extra:
            _host = None
            for _nid, _nd in api.items():
                _inp = _nd.get('inputs') or {}
                if any(k.startswith('images.image_') for k in _inp):
                    _host = _inp
                    break
            if _host is None:
                print('[warn] images 多于 LoadImage 槽且模板无 images.image_N 槽，多余 %d 张被丢弃'
                      % len(_extra), flush=True)
            else:
                _used = set()
                for _k in _host:
                    if _k.startswith('images.image_'):
                        try:
                            _used.add(int(_k.rsplit('_', 1)[1]))
                        except ValueError:
                            pass
                _next = 1
                for _fn in _extra:
                    while _next in _used:
                        _next += 1
                    if _next > 12:
                        print('[warn] 参考图槽位超过 12，%s 被丢弃' % _fn, flush=True)
                        break
                    _newid = str(9000 + _next)
                    while _newid in api:
                        _newid = str(int(_newid) + 1)
                    api[_newid] = {'class_type': 'LoadImage', 'inputs': {'image': _fn}}
                    _host['images.image_%d' % _next] = [_newid, 0]
                    _used.add(_next)
                    _next += 1
    elif image and loadimg_nodes:
        for nid in loadimg_nodes:
            api[nid]['inputs']['image'] = image


def classify_template(ui_data, name=''):
    """识别模板类型：文生图/图生图/反推+图生图/视频，返回 {kind, need_image, need_caption, output}
    name: 模板文件名。反推模板的部署副本已剥离 ImageCaptionNode 等节点（has_caption 失效），
    故按"文件名含『反推』且为 img2img 结构"补充判定，保证 need_caption/kind 正确。"""
    meta = {'kind': 'unknown', 'need_image': False, 'need_caption': False, 'output': 'image'}
    cts = [n.get('type') for n in (ui_data.get('nodes') or [])]
    has_latent = any(t in _LATENT_NODE_TYPES for t in cts)
    has_loadimg = any(t in _IMAGE_INPUT_NODES for t in cts)
    has_caption = any(t in _CAPTION_NODES for t in cts)
    has_video = any(t in _VIDEO_OUTPUT_NODES for t in cts)
    # [2026-09-22] Qwen-Edit 架构无 VAEEncode，参考图直接进文本编码节点
    _QWEN_EDIT_TE = ('TextEncodeQwenImageEdit', 'TextEncodeQwenImageEditPlus',
                     'TextEncodeQwenImageEditPlus_lrzjason', 'TextEncodeQwenImage21')
    has_img2img = has_loadimg and any(
        (n.get('type') == 'VAEEncode' or n.get('type') in _QWEN_EDIT_TE)
        for n in (ui_data.get('nodes') or []))
    is_reverse = has_caption or ('反推' in (name or '') and has_img2img)

    if has_video:
        meta['kind'] = 'video'
        meta['output'] = 'video'
        meta['need_image'] = has_loadimg
    elif is_reverse:
        meta['kind'] = 'caption_img2img'
        meta['need_image'] = True
        meta['need_caption'] = True
        meta['output'] = 'image'
    elif has_img2img:
        meta['kind'] = 'img2img'
        meta['need_image'] = True
        meta['output'] = 'image'
    elif has_latent:
        meta['kind'] = 'text2img'
        meta['output'] = 'image'
    return meta


def template_default_prompt(ui_data):
    """模板自带的提示词（KSampler positive 链路指向的那个提示词节点）。
    用于「不传 prompt 也能跑」的模板，如 Krea2 编辑模板存着四视图原句。
    [2026-10-27] 先沿 positive 链路找：原来只取「第一个非空提示词节点」，
    Krea2 角色设定集模板的负面（imperfect text...）排在前面，会被误当成默认句。
    拿不到就返回空串。"""
    nodes = ui_data.get('nodes') or []
    by_id = {n.get('id'): n for n in nodes}
    links = {l[0]: l for l in (ui_data.get('links') or [])}

    def _val(n):
        wv = n.get('widgets_values')
        if isinstance(wv, list) and wv and isinstance(wv[0], str) and wv[0].strip():
            return wv[0]
        if isinstance(wv, str) and wv.strip():
            return wv
        return ''

    for n in nodes:
        if n.get('type') != 'KSampler':
            continue
        for inp in n.get('inputs') or []:
            if inp.get('name') != 'positive':
                continue
            src = links.get(inp.get('link'))
            if not src:
                continue
            sn = by_id.get(src[1])
            if sn and sn.get('type') in _PROMPT_NODE_TYPES:
                v = _val(sn)
                if v:
                    return v
    for n in nodes:
        if n.get('type') not in _PROMPT_NODE_TYPES:
            continue
        v = _val(n)
        if v:
            return v
    return ''


def load_template(name):
    """按文件名加载模板（支持 .json 后缀或裸名），返回 (ui_data, path)"""
    if not name.lower().endswith('.json'):
        name += '.json'
    path = os.path.join(TEMPLATES_DIR, name)
    if not os.path.exists(path):
        return None, None
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f), path


_LORA_SIMPLE_NODES = ('LoraLoader', 'LoraLoaderModelOnly', 'LoraLoaderModelOnlyMulti')
_LORA_STACK_NODES = ('NunchakuQwenImageLoraStackV3', 'NunchakuZImageTurboLoraStackV4')


def _extract_template_lora(nodes):
    """提取模板内置的 lora 信息（名称+强度），供前端只读展示。
    支持：LoraLoader/LoraLoaderModelOnly 简单节点；Nunchaku LoRA Stack 动态节点。
    返回 [{'name': str, 'strength': float|None}]；模板无 lora 返回 []"""
    out = []
    for n in nodes or []:
        if n.get('mode') == 4:  # bypass 节点跳过
            continue
        ct = n.get('type') or ''
        wv = list(n.get('widgets_values') or [])
        if ct in _LORA_SIMPLE_NODES:
            # widgets_values = [lora_name, strength]（部分节点还有 clip 强度位）
            if len(wv) >= 1 and isinstance(wv[0], str) and wv[0]:
                try:
                    st = float(wv[1]) if len(wv) >= 2 else None
                except (TypeError, ValueError):
                    st = None
                out.append({'name': wv[0], 'strength': st})
        elif ct in _LORA_STACK_NODES:
            # 头部 [control, lora_count, toggle_all, ...]（V3 5 位 / V4 4 位），之后每 slot [name, ..., strength]（V3）或 [name, strength, ...]（V4）
            try:
                count = int(wv[1]) if len(wv) >= 2 and str(wv[1]).lstrip('-').isdigit() else 0
            except (TypeError, ValueError):
                count = 0
            if ct == 'NunchakuQwenImageLoraStackV3':
                base = 5
                for i in range(count):
                    idx = base + i * 3
                    if idx + 2 < len(wv) and isinstance(wv[idx], str) and wv[idx]:
                        try:
                            st = float(wv[idx + 2])
                        except (TypeError, ValueError):
                            st = None
                        out.append({'name': wv[idx], 'strength': st})
            else:  # V4
                idx = 5
                slot = 0
                while idx < len(wv) and slot < count:
                    if isinstance(wv[idx], str):
                        try:
                            st = float(wv[idx + 1]) if idx + 1 < len(wv) else None
                        except (TypeError, ValueError):
                            st = None
                        out.append({'name': wv[idx], 'strength': st})
                        slot += 1
                        idx += 2
                    else:
                        idx += 1
    return out


def list_templates():
    """扫描 templates/ 目录，返回每个模板的描述信息（供网页/API 列表）"""
    out = []
    if not os.path.isdir(TEMPLATES_DIR):
        return out
    for fn in sorted(os.listdir(TEMPLATES_DIR)):
        if not fn.lower().endswith('.json'):
            continue
        path = os.path.join(TEMPLATES_DIR, fn)
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            meta = classify_template(data, fn)
            nodes = data.get('nodes') or []
            out.append({
                'name': fn[:-5] if fn.endswith('.json') else fn[:-6],
                'file': fn,
                'kind': meta['kind'],
                'output': meta['output'],
                'need_image': meta['need_image'],
                'need_caption': meta['need_caption'],
                'node_count': len(nodes),
                'lora': _extract_template_lora(nodes),
            })
        except Exception as e:
            out.append({'name': fn, 'file': fn, 'kind': 'error', 'error': str(e)})
    return out
