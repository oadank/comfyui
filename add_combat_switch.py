# -*- coding: utf-8 -*-
"""给「minimax_h3（文戏）」插一个 combat 开关节点（默认强度 0 = 关）
- 位置：196(turbo) 与 181(Sage) 之间
- 打开方式：请求体传 lora_combat=0.4（走 template_engine.LORA_KNOBS 注入）
- 关闭：传 lora_combat=0 或不传（模板默认 0）
"""
import json

P = 'C:/D/opt/comfyui/templates/minimax_h3（文戏）.json'
d = json.load(open(P, encoding='utf-8'))
idx = {n['id']: n for n in d['nodes']}

NID = 705
if NID in idx:
    raise SystemExit('节点 705 已存在，可能已打过补丁，先检查')

node = {
    "id": NID, "type": "LoraLoaderModelOnly",
    "pos": [-806.6, 4760.0], "size": [468.6, 101.3],
    "flags": {}, "order": 13, "mode": 0,
    "title": "combat 开关（0=关 0.4=开）",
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
    "widgets_values": ["MiniMax-H3/H3_Combat_V2.safetensors", 0.0],
}
d['nodes'].append(node)
idx = {n['id']: n for n in d['nodes']}

# 原链：196 --334--> 181。改成 196 -> 705 -> 181
NEXT = 970
d['links'] = [L for L in d['links'] if L[0] != 334]

for a, b in [(196, 705), (705, 181)]:
    lid = NEXT; NEXT += 1
    d['links'].append([lid, a, 0, b, 0, 'MODEL'])
    for ot in idx[a].get('outputs', []):
        if ot.get('name') == 'MODEL':
            ot['links'] = [lid]
    for it in idx[b].get('inputs', []):
        if it.get('name') == 'model':
            it['link'] = lid

d['last_node_id'] = max(n['id'] for n in d['nodes'])
d['last_link_id'] = NEXT - 1

json.dump(d, open(P, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print('PATCHED', P)
print('nodes', len(d['nodes']), 'links', len(d['links']))
