# -*- coding: utf-8 -*-
"""从文戏模板派生武戏模板（追加 wushu / spatial / motion 三个 LoRA）

链路：UNET → 196(pika) → 705(combat) → [706 wushu] → [707 spatial] → [708 motion] → 181(Sage) → 128(Guider)

用法：
  python make_wuxi_templates.py
生成的武戏模板与原文戏模板唯一区别＝多 3 个 LoRA 节点，其余（后处理/时长公式/采样器/sigmas）完全一致。
"""
import json
import os
import copy

BASE = os.path.dirname(os.path.abspath(__file__))
TPLD = os.path.join(BASE, 'templates')

# 要追加的 LoRA：(节点 id, 文件名, 强度, 标题)
EXTRA = [
    (706, 'MiniMax-H3/wushu_action_h3_lora_v5_3000_fl2va_no-adaln.safetensors', 0.9, 'wushu 招式'),
    (707, 'MiniMax-H3/wushu_spatial_physics_clean_3000_pruned.safetensors', 0.3, 'spatial 打击感'),
    (708, 'MiniMax-H3/Motion_Repair_V2.safetensors', 0.7, 'motion 修断裂'),
]

# (源模板, 目标模板)
PAIRS = [
    ('minimax_h3（文戏）.json', 'minimax_h3（武戏）.json'),
    ('minimax_h3（首帧文生视频）.json', 'minimax_h3（武戏首帧）.json'),
    ('minimax_h3（尾帧文生视频）.json', 'minimax_h3（武戏尾帧）.json'),
    ('minimax_h3（首尾帧文生视频）.json', 'minimax_h3（武戏首尾帧）.json'),
]


def lora_node(nid, name, strength, title, pos):
    return {
        "id": nid,
        "type": "LoraLoaderModelOnly",
        "pos": pos,
        "size": [468.6, 101.3],
        "flags": {},
        "order": 20,
        "mode": 0,
        "title": title,
        "inputs": [
            {"label": "模型", "localized_name": "模型", "name": "model", "type": "MODEL", "link": None},
            {"label": "LoRA名称", "localized_name": "LoRA名称", "name": "lora_name",
             "type": "COMBO", "widget": {"name": "lora_name"}, "link": None},
            {"label": "模型强度", "localized_name": "模型强度", "name": "strength_model",
             "type": "FLOAT", "widget": {"name": "strength_model"}, "link": None},
        ],
        "outputs": [{"label": "模型", "localized_name": "模型", "name": "MODEL",
                     "type": "MODEL", "links": [], "slot_index": 0}],
        "properties": {"cnr_id": "comfy-core", "ver": "0.3.59",
                       "Node name for S&R": "LoraLoaderModelOnly",
                       "ue_properties": {"version": "7.0.1", "widget_ue_connectable": {}}},
        "widgets_values": [name, strength],
    }


def build(src_name, dst_name):
    p = os.path.join(TPLD, src_name)
    d = json.load(open(p, encoding='utf-8'))
    idx = {n['id']: n for n in d['nodes']}

    # 找 combat 节点（强度 0.4 的那个 LoraLoaderModelOnly，且在 181 之前）
    combat_id = None
    for n in d['nodes']:
        if n['type'] == 'LoraLoaderModelOnly':
            w = n.get('widgets_values') or []
            if len(w) >= 2 and 'Combat' in str(w[0]):
                combat_id = n['id']
                break
    assert combat_id is not None, f'{src_name}: 找不到 combat 节点'
    assert 181 in idx, f'{src_name}: 找不到 Sage(181)'

    # 先把 combat -> 181 断开
    d['links'] = [l for l in d['links'] if not (l[1] == combat_id and l[3] == 181)]
    for it in idx[181]['inputs']:
        if it.get('name') == 'model':
            it['link'] = None
    for ot in idx[combat_id]['outputs']:
        if ot.get('name') == 'MODEL':
            ot['links'] = []

    # 追加三个 LoRA 节点
    nxt_link = max([l[0] for l in d['links']] + [d.get('last_link_id', 0)]) + 1
    prev = combat_id
    base_pos = idx[combat_id]['pos']
    for i, (nid, name, strength, title) in enumerate(EXTRA):
        assert nid not in idx, f'{src_name}: id {nid} 已被占用'
        pos = [base_pos[0] + 40 * (i + 1), base_pos[1] + 130 * (i + 1)]
        d['nodes'].append(lora_node(nid, name, strength, title, pos))
        idx[nid] = d['nodes'][-1]
        # prev -> nid
        d['links'].append([nxt_link, prev, 0, nid, 0, 'MODEL'])
        for ot in idx[prev]['outputs']:
            if ot.get('name') == 'MODEL':
                ot['links'] = [nxt_link]
        for it in idx[nid]['inputs']:
            if it.get('name') == 'model':
                it['link'] = nxt_link
        nxt_link += 1
        prev = nid
    # 最后一个 -> 181
    d['links'].append([nxt_link, prev, 0, 181, 0, 'MODEL'])
    for ot in idx[prev]['outputs']:
        if ot.get('name') == 'MODEL':
            ot['links'] = [nxt_link]
    for it in idx[181]['inputs']:
        if it.get('name') == 'model':
            it['link'] = nxt_link

    d['last_node_id'] = max(n['id'] for n in d['nodes'])
    d['last_link_id'] = nxt_link
    out = os.path.join(TPLD, dst_name)
    json.dump(d, open(out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print(f'OK {src_name}  ->  {dst_name}')


if __name__ == '__main__':
    for s, t in PAIRS:
        build(s, t)
