# -*- coding: utf-8 -*-
"""[已弃用 2026-11-01] 旧版武打模板生成器，被 make_wuxi_templates.py 取代。
不要跑（会覆盖 minimax_h3（武戏）.json 为无后处理的 turbo 版）。
原说明：生成「MiniMax H3-武打（wushu+combat）」工作流模板
设计原则：
- 链结构写死：UNET -> turbo -> combat -> wushu -> spatial -> motion -> Sage -> TESpeed
- 前端可控项全部保留：提示词(CR Text)、比例(ResolutionSelector)、时长秒数(PrimitiveFloat)
- 时长换算改按 48fps：秒数 × 48 → 自动对齐成 17n+5 帧
- 删掉后处理链（RIFE 插帧 / 2倍放大 / 颗粒），直出原始帧
"""
import json, os

SRC = 'C:/D/opt/comfyui/templates/minimax_h3（文戏）.json'
DST = 'C:/D/opt/comfyui/templates/minimax_h3（武戏）.json'

d = json.load(open(SRC, encoding='utf-8'))
nodes = d['nodes']
idx = {n['id']: n for n in nodes}

# ---------- 1. 只删后处理链，保留比例/时长控制节点 ----------
DROP = {552, 553, 554, 555, 556, 558, 559, 560, 561, 564, 565, 566, 567, 568, 569}
d['nodes'] = [n for n in nodes if n['id'] not in DROP]
alive = {n['id'] for n in d['nodes']}
d['links'] = [L for L in d['links'] if L[1] in alive and L[3] in alive]

# ---------- 2. 插 4 个 LoRA 节点 ----------
NEXT_LINK = 960
LORAS = [
    (701, 'MiniMax-H3/H3_Combat_V2.safetensors', 0.4),
    (702, 'MiniMax-H3/wushu_action_h3_lora_v5_3000_fl2va_no-adaln.safetensors', 0.9),
    (703, 'MiniMax-H3/wushu_spatial_physics_clean_3000_pruned.safetensors', 0.3),
    (704, 'MiniMax-H3/Motion_Repair_V2.safetensors', 0.7),
]

def make_lora(nid, name, strength, pos):
    return {
        "id": nid, "type": "LoraLoaderModelOnly",
        "pos": pos, "size": [468.6, 101.3],
        "flags": {}, "order": 12 + (nid - 700), "mode": 0,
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

for i, (nid, name, strength) in enumerate(LORAS):
    d['nodes'].append(make_lora(nid, name, strength, [-806.6, 5200 + i * 130]))
idx = {n['id']: n for n in d['nodes']}

# ---------- 3. 重建模型链 129 -> 196 -> 701..704 -> 181 -> 136 ----------
chain = [129, 196, 701, 702, 703, 704, 181, 136]
for nid in chain:
    n = idx[nid]
    for it in n.get('inputs', []):
        if it.get('name') == 'model':
            it['link'] = None
# 只清"下游仍在本链内"的节点的 MODEL 输出（最末的 136 输出还要喂给 guider/scheduler，不能动）
for nid in chain[:-1]:
    for ot in idx[nid].get('outputs', []):
        if ot.get('name') == 'MODEL':
            ot['links'] = []

links = [L for L in d['links'] if not (L[1] in chain and L[3] in chain)]
for a, b in zip(chain, chain[1:]):
    lid = NEXT_LINK; NEXT_LINK += 1
    links.append([lid, a, 0, b, 0, 'MODEL'])
    for ot in idx[a].get('outputs', []):
        if ot.get('name') == 'MODEL':
            ot['links'] = [lid]
    for it in idx[b].get('inputs', []):
        if it.get('name') == 'model':
            it['link'] = lid

# ---------- 4. VAEDecode 直连视频合成 ----------
links = [L for L in links if not (L[3] == 547 and L[5] == 'IMAGE')]
lid = NEXT_LINK; NEXT_LINK += 1
links.append([lid, 124, 0, 547, 0, 'IMAGE'])
idx[547]['inputs'][0]['link'] = lid
for ot in idx[124].get('outputs', []):
    if ot.get('name') == 'IMAGE':
        ot['links'] = [lid]
d['links'] = links

# ---------- 5. 时长换算改按 48fps ----------
idx[234]['widgets_values'] = ['max(5, round(a * 48)) + (5 - (max(5, round(a * 48)) % 17)) % 17']
idx[135]['widgets_values'] = [5]     # 5 秒 -> 243 帧 -> 按 48fps 播放 5.06 秒

# ---------- 6. 采样与输出 ----------
idx[126]['widgets_values'] = ['simple', 10, 1]   # 10 步（可改）
idx[125]['widgets_values'] = ['res_multistep']   # 作者推荐 A（可改）
vp = dict(idx[547]['widgets_values'])
vp['frame_rate'] = 48
vp['filename_prefix'] = 'wushu/H3_wushu'
vp.pop('videopreview', None)
idx[547]['widgets_values'] = vp

# ---------- 7. 默认提示词写进 CR Text（前端注入的就是这个节点） ----------
PROMPT = """wushu_action, 电影级硬核写实格斗，写实武侠。废弃工厂管道车间，金属冷光，尘土弥漫。

角色设定：
角色A（先攻）：男性，光头蓄须，黑色紧身背心与工装裤，体格壮硕魁梧，赤手重拳手
角色B（先守）：男性，黑发束马尾，深灰色紧身武服，体格精悍高挑，腿法高手，赤手

开局即战。每半拍至一拍一次攻防，不作停顿。

integrated_multimodal_description:
[Shot 1] handheld follow at chest height. 起幅：A画面左侧、B右侧、间距 2.4 米。A右脚蹬地突进，后手直拳 hammers 砸向B面门，格挡点炸出 spark burst；B抬臂硬架、被震得后撤半步。A不收手，平勾 rips 横抽，B头猛然偏转、视线甩离，掠过处留下 impact frames。落幅：B背距台角 0.6 米、重心外飘。
[Shot 2] side tracking. 承接上一镜末帧：B重心外飘未稳。B侧闪下潜，抱腿 slams 贴身，把A抡起过肩摔投砸向水泥地，砸点炸出 shockwave ring；A砸地即团身翻滚卸力、单膝撑起。落幅：A单膝撑地，B在左距A 1.0 米。
[Shot 3] close-up of contact then track the force line. 承接上一镜末帧：A起身未尽。A后手重锤 hammers 灌注全身重量命中B胸口，接触点爆出 shockwave ring 与 impact frames；B双脚离地沿出拳直线凌空飞出、滞空后仰，撞上车间墙壁，碎石剥落、尘土炸开。A沿同一条线贴到墙前，拳仍半举。尘埃落定。
overall_soundscape: 拳腿破空声、衣料剧烈摩擦声、格挡沉闷撞击声、重拳轰鸣命中声、人体凌空翻飞风声、墙体碎裂声、急促喘息声。
non_diegetic_music: None."""
idx[233]['widgets_values'] = [PROMPT]
idx[133]['widgets_values'] = [PROMPT, idx[133]['widgets_values'][1], idx[133]['widgets_values'][2], idx[133]['widgets_values'][3]]

d['last_node_id'] = max(n['id'] for n in d['nodes'])
d['last_link_id'] = NEXT_LINK - 1

os.makedirs(os.path.dirname(DST), exist_ok=True)
json.dump(d, open(DST, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print('WROTE', DST)
print('nodes', len(d['nodes']), 'links', len(d['links']))
