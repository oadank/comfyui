# template_engine.py - ComfyUI 工作流模板引擎
# 职责：扫描 templates/*.json（ComfyUI UI 格式）→ 转 API 格式 → 注入参数 → 提交
# 设计目标：用户直接丢 ComfyUI 前端导出的工作流 JSON 进 templates/ 即可用（网页端 + API 端）
import json
import os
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
_PROMPT_NODE_TYPES = ('CLIPTextEncode', 'CLIPTextEncodeFlux', 'CLIPTextEncodeSDXL')
# 尺寸注入节点
_LATENT_NODE_TYPES = ('EmptyLatentImage', 'EmptySD3LatentImage', 'EmptyFluxLatentImage')
# 图生图：图片输入节点
_IMAGE_INPUT_NODES = ('LoadImage',)
# 输出节点（决定生成产物类型）
_IMAGE_OUTPUT_NODES = ('SaveImage', 'PreviewImage')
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


def ui_to_api(ui_data, params=None, object_info=None, save_prefix='tpl/out'):
    """ComfyUI UI 格式 → API 格式。
    params: 可选注入参数 {prompt, width, height, seed, steps, image(远程文件名), prompt2}
    ​返回 (api_payload, meta) 或抛异常"""
    params = params or {}
    oi = object_info if object_info is not None else get_object_info()
    nodes = ui_data.get('nodes') or []
    links = {l[0]: l for l in (ui_data.get('links') or [])}
    # link: [link_id, from_node, from_slot, to_node, to_slot, type]

    by_id = {n['id']: n for n in nodes}
    # 反推模板：ImageCaptionNode/ShowText/Image Comparer 是"反推 + 对比展示"节点，
    # 反推由服务端 /reverse_prompt 完成，这里剔除，CLIPTextEncode.text 由 _apply_params 注入
    _SKIP_CLASS = _CAPTION_NODES + ('ShowText|pysssss', 'Image Comparer (rgthree)', 'PreviewImage')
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
        wv = list(node.get('widgets_values') or [])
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

        # 先填 link 输入（连接关系与 widget 消费顺序独立）
        # 注意：ComfyUI UI 的 inputs 数组顺序 = widget 渲染顺序（含 link 输入占位），
        # 但 widgets_values 只含 widget 值。所以先解析 inputs，widget 输入按序消费 wv。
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
                    inputs[name] = [src_id, l[2]]
            elif is_widget_inp:
                # widget 输入：从 wv 消费
                if wi < len(wv):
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

    # 输出归一化：PreviewImage 不保存文件（网页/API 拿不到产物），替换为 SaveImage。
    # SaveVideo 保留（视频必须 SaveVideo）。若已是 SaveImage/SaveVideo 则跳过。
    if meta['output'] == 'image':
        _ensure_save_image(api, meta, save_prefix)

    return api, meta


def _ensure_save_image(api, meta, save_prefix='tpl/out'):
    """确保图片类模板有 SaveImage 输出节点：把 PreviewImage（不落盘）替换为 SaveImage。
    若已有 SaveImage 则不动。返回 filename_prefix 用模板名（由调用方设置）"""
    has_save = any(nd['class_type'] == 'SaveImage' for nd in api.values())
    if has_save:
        return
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
    links = links or {}

    # 收集节点信息
    prompt_nodes = []   # (nid, input_name)
    latent_nodes = []
    sampler_nodes = []
    loadimg_nodes = []
    for nid, nd in api.items():
        ct = nd['class_type']
        if ct in _PROMPT_NODE_TYPES:
            prompt_nodes.append((nid, 'text'))
        if ct in _LATENT_NODE_TYPES:
            latent_nodes.append(nid)
        if ct == 'KSampler':
            sampler_nodes.append(nid)
        if ct in _IMAGE_INPUT_NODES:
            loadimg_nodes.append(nid)

    # 提示词注入：优先注入「KSampler positive 链路」指向的 CLIPTextEncode（真正的正面节点），
    # 其次 text 链路来自 caption 节点（反推流正面）；否则取第一个提示词节点。
    # 反推模板的正面 CLIPTextEncode 的 text 原本来自被剔除的 ImageCaptionNode 链路，
    # 注入后即为反推结果/用户 prompt；负面是静态文本节点。
    if prompt is not None and prompt_nodes:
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
                    positive_target = str(src[1])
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
            api[positive_target]['inputs']['text'] = prompt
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

    # 图片注入 LoadImage
    if image and loadimg_nodes:
        for nid in loadimg_nodes:
            api[nid]['inputs']['image'] = image


def classify_template(ui_data):
    """识别模板类型：文生图/图生图/反推+图生图/视频，返回 {kind, need_image, need_caption, output}"""
    meta = {'kind': 'unknown', 'need_image': False, 'need_caption': False, 'output': 'image'}
    cts = [n.get('type') for n in (ui_data.get('nodes') or [])]
    has_latent = any(t in _LATENT_NODE_TYPES for t in cts)
    has_loadimg = any(t in _IMAGE_INPUT_NODES for t in cts)
    has_caption = any(t in _CAPTION_NODES for t in cts)
    has_video = any(t in _VIDEO_OUTPUT_NODES for t in cts)
    has_img2img = has_loadimg and any(
        n.get('type') == 'VAEEncode' for n in (ui_data.get('nodes') or []))

    if has_video:
        meta['kind'] = 'video'
        meta['output'] = 'video'
        meta['need_image'] = has_loadimg
    elif has_caption:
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


def load_template(name):
    """按文件名加载模板（支持 .json 后缀或裸名），返回 (ui_data, path)"""
    if not name.lower().endswith('.json'):
        name += '.json'
    path = os.path.join(TEMPLATES_DIR, name)
    if not os.path.exists(path):
        return None, None
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f), path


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
            meta = classify_template(data)
            nodes = data.get('nodes') or []
            out.append({
                'name': fn[:-5] if fn.endswith('.json') else fn[:-6],
                'file': fn,
                'kind': meta['kind'],
                'output': meta['output'],
                'need_image': meta['need_image'],
                'need_caption': meta['need_caption'],
                'node_count': len(nodes),
            })
        except Exception as e:
            out.append({'name': fn, 'file': fn, 'kind': 'error', 'error': str(e)})
    return out
