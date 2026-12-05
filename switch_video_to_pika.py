# -*- coding: utf-8 -*-
"""把视频模板换成 Pika 6 步（通用函数），可选插入 combat 开关
适用于：首帧 / 尾帧 / 首尾帧 / 参考复刻
"""
import json, sys

SIGMAS = "1.0, 0.972973, 0.923077, 0.8, 0.571429, 0.333333, 0.0"
PIKA = 'MiniMax-H3/pika_h3_flex_fl2va_comfy_bf16.safetensors'


def switch(path, insert_combat=True, combat_id=705):
    d = json.load(open(path, encoding='utf-8'))
    idx = {n['id']: n for n in d['nodes']}
    NEXT = max([l[0] for l in d['links']] + [d.get('last_link_id', 0)]) + 10

    # 1) 196 换 Pika
    if 196 not in idx:
        raise SystemExit('缺少节点 196')
    idx[196]['widgets_values'] = [PIKA, 1.0]

    # 2) 插 combat 节点（在 196 与 181 之间）
    # 先删掉原有的 196->181 直连，避免重复出边
    d['links'] = [l for l in d['links'] if not (l[1] == 196 and l[3] == 181)]
    for it in idx[181].get('inputs', []):
        if it.get('name') == 'model':
            it['link'] = None
    for ot in idx[196].get('outputs', []):
        if ot.get('name') == 'MODEL':
            ot['links'] = []
    prev = 196
    if insert_combat and combat_id not in idx:
        d['nodes'].append({
            "id": combat_id, "type": "LoraLoaderModelOnly",
            "pos": [-806.6, 4860.0], "size": [468.6, 101.3],
            "flags": {}, "order": 13, "mode": 0,
            "title": "combat 开关（0=关 0.4=开）",
            "inputs": [
                {"label": "模型", "localized_name": "模型", "name": "model", "type": "MODEL", "link": NEXT},
                {"label": "LoRA名称", "localized_name": "LoRA名称", "name": "lora_name", "type": "COMBO",
                 "widget": {"name": "lora_name"}, "link": None},
                {"label": "模型强度", "localized_name": "模型强度", "name": "strength_model", "type": "FLOAT",
                 "widget": {"name": "strength_model"}, "link": None},
            ],
            "outputs": [{"label": "模型", "localized_name": "模型", "name": "MODEL", "type": "MODEL",
                         "links": [], "slot_index": 0}],
            "properties": {"cnr_id": "comfy-core", "ver": "0.3.59",
                           "Node name for S&R": "LoraLoaderModelOnly",
                           "ue_properties": {"version": "7.0.1", "widget_ue_connectable": {}}},
            "widgets_values": [PIKA.replace('pika_h3_flex_fl2va_comfy_bf16', 'H3_Combat_V2'), 0.4],
        })
        idx = {n['id']: n for n in d['nodes']}
        # 196 -> 705
        lid = NEXT; NEXT += 1
        d['links'].append([lid, 196, 0, combat_id, 0, 'MODEL'])
        for ot in idx[196].get('outputs', []):
            if ot.get('name') == 'MODEL':
                ot['links'] = [lid]
        for it in idx[combat_id].get('inputs', []):
            if it.get('name') == 'model':
                it['link'] = lid
        prev = combat_id

    # 3) ManualSigmas
    if 900 not in idx:
        d['nodes'].append({
            "id": 900, "type": "ManualSigmas",
            "pos": [300, 4940], "size": [420, 90],
            "flags": {}, "order": 20, "mode": 0,
            "title": "Pika 6步 sigmas（官方值·勿改）",
            "inputs": [{"localized_name": "sigmas", "name": "sigmas", "type": "STRING",
                        "widget": {"name": "sigmas"}, "link": None}],
            "outputs": [{"localized_name": "SIGMAS", "name": "SIGMAS", "type": "SIGMAS",
                         "links": [], "slot_index": 0}],
            "properties": {"Node name for S&R": "ManualSigmas"},
            "widgets_values": [SIGMAS],
        })
        idx = {n['id']: n for n in d['nodes']}

    # 127.sigmas -> 900
    for it in idx[127].get('inputs', []):
        if it.get('name') == 'sigmas':
            it['link'] = NEXT
    lid = NEXT; NEXT += 1
    for ot in idx[900].get('outputs', []):
        if ot.get('name') == 'SIGMAS':
            ot['links'] = [lid]
    d['links'].append([lid, 900, 0, 127, 3, 'SIGMAS'])

    # 4) 删 126 / 136，128.model -> prev（combat 或 196 经 181）
    d['nodes'] = [n for n in d['nodes'] if n['id'] not in (126, 136)]
    alive = {n['id'] for n in d['nodes']}
    d['links'] = [l for l in d['links'] if l[1] in alive and l[3] in alive]
    idx = {n['id']: n for n in d['nodes']}

    # 181.model -> prev
    for it in idx[181].get('inputs', []):
        if it.get('name') == 'model':
            it['link'] = NEXT
    lid = NEXT; NEXT += 1
    for ot in idx[prev].get('outputs', []):
        if ot.get('name') == 'MODEL':
            ot['links'] = [lid]
    d['links'].append([lid, prev, 0, 181, 0, 'MODEL'])

    # 128.model -> 181
    for it in idx[128].get('inputs', []):
        if it.get('name') == 'model':
            it['link'] = NEXT
    lid = NEXT; NEXT += 1
    for ot in idx[181].get('outputs', []):
        if ot.get('name') == 'MODEL':
            ot['links'] = [lid]
    d['links'].append([lid, 181, 0, 128, 0, 'MODEL'])

    # 5) 采样器 lcm
    idx[125]['widgets_values'] = ['lcm']

    d['last_node_id'] = max(n['id'] for n in d['nodes'])
    d['last_link_id'] = NEXT - 1
    json.dump(d, open(path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('SWITCHED', path, '| nodes', len(d['nodes']))


if __name__ == '__main__':
    switch('C:/D/opt/comfyui/templates/minimax_h3（首帧文生视频）.json')
    switch('C:/D/opt/comfyui/templates/minimax_h3（参考复刻文生视频）.json', combat_id=706)
