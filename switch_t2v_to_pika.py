# -*- coding: utf-8 -*-
"""把 T2V 模板换成 Pika 6 步：lora pika 1.0 + lcm + 官方 sigmas + 去 TESpeed
保留：后处理链（RIFE 2x + 放大 2x + 颗粒）、combat 开关(705)、秒数(135)->帧数(234)链路
"""
import json

P = 'C:/D/opt/comfyui/templates/minimax_h3（文戏）.json'
d = json.load(open(P, encoding='utf-8'))
idx = {n['id']: n for n in d['nodes']}
NEXT_LINK = max([l[0] for l in d['links']] + [d.get('last_link_id', 0)]) + 10

# ---------- 1. 196 换 Pika ----------
idx[196]['widgets_values'] = ['MiniMax-H3/pika_h3_flex_fl2va_comfy_bf16.safetensors', 1.0]
print('196 ->', idx[196]['widgets_values'])

# ---------- 2. 新增 ManualSigmas ----------
SIGMAS = "1.0, 0.972973, 0.923077, 0.8, 0.571429, 0.333333, 0.0"
if 900 not in idx:
    d['nodes'].append({
        "id": 900, "type": "ManualSigmas",
        "pos": [300, 4700], "size": [420, 90],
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
    print('新增节点 900 ManualSigmas')

# ---------- 3. 127 的 sigmas 改接 900 ----------
old_sig_link = None
for it in idx[127].get('inputs', []):
    if it.get('name') == 'sigmas':
        old_sig_link = it.get('link')
        it['link'] = NEXT_LINK
lid_sig = NEXT_LINK; NEXT_LINK += 1
for ot in idx[900].get('outputs', []):
    if ot.get('name') == 'SIGMAS':
        ot['links'] = [lid_sig]
d['links'].append([lid_sig, 900, 0, 127, 3, 'SIGMAS'])
print('127.sigmas -> 900')

# ---------- 4. 删 126 BasicScheduler 与 136 TESpeed，181 直连 128 ----------
DROP = {126, 136}
d['nodes'] = [n for n in d['nodes'] if n['id'] not in DROP]
alive = {n['id'] for n in d['nodes']}
d['links'] = [l for l in d['links'] if l[1] in alive and l[3] in alive]
idx = {n['id']: n for n in d['nodes']}

# 128 BasicGuider 的 model 改吃 181
for it in idx[128].get('inputs', []):
    if it.get('name') == 'model':
        it['link'] = NEXT_LINK
lid = NEXT_LINK; NEXT_LINK += 1
for ot in idx[181].get('outputs', []):
    if ot.get('name') == 'MODEL':
        ot['links'] = [lid]
d['links'].append([lid, 181, 0, 128, 0, 'MODEL'])
print('128.model -> 181（已删 TESpeed）')

# ---------- 5. 采样器换 lcm ----------
idx[125]['widgets_values'] = ['lcm']
print('125 sampler -> lcm')

# ---------- 6. 收尾 ----------
d['last_node_id'] = max(n['id'] for n in d['nodes'])
d['last_link_id'] = NEXT_LINK - 1

json.dump(d, open(P, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print('WROTE', P)
print('nodes', len(d['nodes']), 'links', len(d['links']))
