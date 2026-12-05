# -*- coding: utf-8 -*-
"""[2026-11-05] UI 工作流 → API，按 object_info 输入顺序对齐 widgets_values。
template_engine.ui_to_api 对 H3 T8 这类自定义节点（51 个 widget）不适用，只写出连线输入。
"""
import json
import urllib.request

WIDGET_TYPES = {'INT', 'FLOAT', 'STRING', 'BOOLEAN'}
# 纯连线类型（不作为 widget 吃值）
LINK_ONLY = {'MODEL', 'CLIP', 'VAE', 'IMAGE', 'LATENT', 'CONDITIONING', 'AUDIO', 'VIDEO',
             'MASK', 'CLIP_VISION', 'SIGMAS', 'NOISE', 'GUIDER', 'SAMPLER', 'UPSCALE_MODEL',
             'CONTROL_NET', 'STYLE_MODEL', 'VAE_AUDIO', 'CLIP_VISION_OUTPUT'}


def classify(spec):
    """返回 'widget' / 'link' / None"""
    if not isinstance(spec, (list, tuple)) or not spec:
        return None
    t = spec[0]
    if isinstance(t, list):
        return 'widget'          # 旧版 COMBO：[[选项...], {...}]
    if isinstance(t, str):
        if t == 'COMBO':
            return 'widget'      # 新版 COMBO：["COMBO", {"options": [...]}]
        if t in WIDGET_TYPES:
            return 'widget'
        if t in LINK_ONLY or t.isupper():
            return 'link'
        return 'link'
    return None


def default_of(spec):
    """从 object_info 输入定义里取默认值（COMBO 取首项）"""
    if not isinstance(spec, (list, tuple)) or not spec:
        return None
    t = spec[0]
    opt = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    if isinstance(t, list):
        return opt.get('default', t[0] if t else None)
    if t == 'COMBO':
        opts = opt.get('options') or []
        return opt.get('default', opts[0] if opts else None)
    return opt.get('default')


def build_io(oi, cls):
    """按 object_info 顺序返回 [(name, kind, default)]"""
    out = []
    v = oi.get(cls) or {}
    inp = v.get('input') or {}
    for grp in ('required', 'optional'):
        for name, spec in (inp.get(grp) or {}).items():
            k = classify(spec)
            if k:
                out.append((name, k, default_of(spec)))
    return out


def convert(d, oi):
    nodes = {n['id']: n for n in d['nodes']}
    # 已连线占用的 (节点id, 输入名)
    used = set()
    for l in d.get('links') or []:
        # 新格式 [id, src, srcSlot, dst, dstSlot, type]；旧格式 dict
        if isinstance(l, dict):
            dst, dst_slot = l.get('target_id'), l.get('target_slot')
        else:
            dst, dst_slot = l[3], l[4]
        n = nodes.get(dst)
        if not n:
            continue
        ins = n.get('inputs') or []
        if isinstance(ins, list) and dst_slot is not None and dst_slot < len(ins):
            nm = ins[dst_slot].get('name')
            if nm:
                used.add((dst, nm))

    api = {}
    warn = []
    for n in d['nodes']:
        cls = n.get('type')
        if cls in ('MarkdownNote', 'Note'):
            continue
        if cls not in oi:
            continue
        io = build_io(oi, cls)
        wv = n.get('widgets_values')
        if isinstance(wv, dict):
            wv = list(wv.values())
        wv = wv or []
        inputs = {}
        wi = 0
        for name, kind, dv in io:
            if (n['id'], name) in used:
                ins = n.get('inputs') or []
                slot = next(i for i, x in enumerate(ins) if x.get('name') == name)
                inputs[name] = None  # 稍后补 link
                continue
            if kind == 'widget':
                if wi < len(wv):
                    inputs[name] = wv[wi]
                    wi += 1
                elif dv is not None:
                    inputs[name] = dv
                    warn.append('%s(%s).%s 用默认值 %r' % (n['id'], cls, name, dv))
                else:
                    warn.append('%s(%s).%s 无值' % (n['id'], cls, name))
            # link 类型且未连线 → 不写
        if wi < len(wv):
            warn.append('%s(%s) 多出 %d 个 widget 值' % (n['id'], cls, len(wv) - wi))
        api[str(n['id'])] = {'class_type': cls, 'inputs': inputs, '_meta': {'title': n.get('title') or cls}}

    # 回填连线
    for l in d.get('links') or []:
        if isinstance(l, dict):
            lid, src, ss, dst, ds = l.get('id'), l.get('origin_id'), l.get('origin_slot'), l.get('target_id'), l.get('target_slot')
        else:
            lid, src, ss, dst, ds = l[0], l[1], l[2], l[3], l[4]
        tgt = api.get(str(dst))
        snode = nodes.get(src)
        if not tgt or not snode:
            continue
        ins = nodes[dst].get('inputs') or []
        nm = ins[ds].get('name') if isinstance(ins, list) and ds < len(ins) else None
        if nm:
            tgt['inputs'][nm] = [str(src), ss]
    return api, warn


def get_oi(url):
    with urllib.request.urlopen(url + '/object_info', timeout=120) as r:
        return json.loads(r.read().decode('utf-8'))


if __name__ == '__main__':
    import sys
    d = json.load(open(sys.argv[1], encoding='utf-8'))
    oi = get_oi(sys.argv[2] if len(sys.argv) > 2 else 'http://100.121.146.75:8000')
    api, warn = convert(d, oi)
    print('节点', len(api))
    for w in warn[:12]:
        print('  !', w)
    json.dump(api, open(sys.argv[1] + '.api.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('已写出', sys.argv[1] + '.api.json')
