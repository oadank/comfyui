# -*- coding: utf-8 -*-
"""H3 收尾：5 份武戏模板精简为 3 份（文生 / 首尾帧 / 参考锁人物），并给参考版补上武术四件套。"""
import json, os

T = 'templates'
EXTRA = [
    (709, 'MiniMax-H3/wushu_action_h3_lora_v5_3000_fl2va_no-adaln.safetensors', 0.9, 'wushu 招式'),
    (711, 'MiniMax-H3/wushu_spatial_physics_clean_3000_pruned.safetensors', 0.3, 'spatial 打击感'),
    (712, 'MiniMax-H3/Motion_Repair_V2.safetensors', 0.7, 'motion 修断裂'),
]

def lora_node(nid, name, strength, title, pos):
    return {"id": nid, "type": "LoraLoaderModelOnly", "pos": pos, "size": [468.6, 101.3],
            "flags": {}, "order": 22, "mode": 0, "title": title,
            "inputs": [
                {"label": "模型", "localized_name": "模型", "name": "model", "type": "MODEL", "link": None},
                {"label": "LoRA名称", "localized_name": "LoRA名称", "name": "lora_name", "type": "COMBO",
                 "widget": {"name": "lora_name"}, "link": None},
                {"label": "模型强度", "localized_name": "模型强度", "name": "strength_model", "type": "FLOAT",
                 "widget": {"name": "strength_model"}, "link": None}],
            "outputs": [{"label": "模型", "localized_name": "模型", "name": "MODEL", "type": "MODEL",
                         "links": [], "slot_index": 0}],
            "properties": {"cnr_id": "comfy-core", "ver": "0.3.59", "Node name for S&R": "LoraLoaderModelOnly",
                           "ue_properties": {"version": "7.0.1", "widget_ue_connectable": {}}},
            "widgets_values": [name, strength]}

def add_wushu_to_ref():
    src = os.path.join(T, 'minimax_h3（参考复刻文生视频）.json')
    d = json.load(open(src, encoding='utf-8'))
    idx = {n['id']: n for n in d['nodes']}
    combat = idx.get(720)
    assert combat and combat['type'] == 'LoraLoaderModelOnly', '参考模板 720 不是 combat 节点'
    # combat 强度 0.0 → 0.4（实测锁人物下武术无负作用）
    w = list(combat['widgets_values']); w[1] = 0.4; combat['widgets_values'] = w
    assert 181 in idx, '缺 181 Sage'
    # 断开 combat -> 181
    d['links'] = [l for l in d['links'] if not (l[1] == 720 and l[3] == 181)]
    for it in idx[181]['inputs']:
        if it.get('name') == 'model':
            it['link'] = None
    for ot in idx[720]['outputs']:
        if ot.get('name') == 'MODEL':
            ot['links'] = []
    nxt = max([l[0] for l in d['links']] + [d.get('last_link_id', 0)]) + 1
    prev = 720
    base = idx[720]['pos']
    for i, (nid, name, strength, title) in enumerate(EXTRA):
        d['nodes'].append(lora_node(nid, name, strength, title,
                                    [base[0] + 40 * (i + 1), base[1] + 130 * (i + 1)]))
        idx[nid] = d['nodes'][-1]
        d['links'].append([nxt, prev, 0, nid, 0, 'MODEL'])
        for ot in idx[prev]['outputs']:
            if ot.get('name') == 'MODEL':
                ot['links'] = [nxt]
        for it in idx[nid]['inputs']:
            if it.get('name') == 'model':
                it['link'] = nxt
        nxt += 1
        prev = nid
    d['links'].append([nxt, prev, 0, 181, 0, 'MODEL'])
    for ot in idx[prev]['outputs']:
        if ot.get('name') == 'MODEL':
            ot['links'] = [nxt]
    for it in idx[181]['inputs']:
        if it.get('name') == 'model':
            it['link'] = nxt
    d['last_node_id'] = max(n['id'] for n in d['nodes'])
    d['last_link_id'] = nxt
    out = os.path.join(T, 'minimax_h3-参考生视频.json')
    json.dump(d, open(out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('OK 参考生视频（已补 combat 0.4 + wushu/spatial/motion）')

if __name__ == '__main__':
    add_wushu_to_ref()
