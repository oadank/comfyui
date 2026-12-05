# -*- coding: utf-8 -*-
"""把 XDB 上 3 份旧 H3 工作流从 turbo+TESpeed 升级到 Pika 6 步。

只换内核，不动其他结构：
  1. 加速 LoRA  turbo 4step 0.75  →  pika 1.0（强度 1.0）
  2. 删 TESpeed 节点，上游直连下游
  3. KSamplerSelect  res_multistep  →  lcm
  4. BasicScheduler  →  ManualSigmas（Pika 官方 7 个 knot，同 id 原位替换）
"""
import json
import os
import sys

PIKA = 'MiniMax-H3/pika_h3_flex_fl2va_comfy_bf16.safetensors'
SIGMAS = '1.0, 0.972973, 0.923077, 0.8, 0.571429, 0.333333, 0.0'


def upgrade(path):
    d = json.load(open(path, encoding='utf-8'))
    nodes = d['nodes']
    links = d['links']
    idx = {n['id']: n for n in nodes}
    log = []

    # ---- 1. turbo → pika
    for n in nodes:
        if n.get('type') == 'LoraLoaderModelOnly':
            w = n.get('widgets_values') or []
            if w and 'turbo' in str(w[0]).lower():
                log.append(f'turbo→pika (节点 {n["id"]})')
                w[0] = PIKA
                if len(w) > 1:
                    w[1] = 1.0
                n['widgets_values'] = w

    # ---- 2. 删 TESpeed，把上游接到下游
    for n in [x for x in nodes if x.get('type') == 'TESpeedMiniMaxH3']:
        tid = n['id']
        # 找它的 model 输入来自哪
        in_link = None
        for it in n.get('inputs', []):
            if it.get('name') == 'model' and it.get('link') is not None:
                in_link = it['link']
        upstream = None
        if in_link is not None:
            for L in links:
                if L[0] == in_link:
                    upstream = (L[1], L[2])
                    break
        # 找它的输出去向
        downs = [L for L in links if L[1] == tid]
        for L in downs:
            if upstream:
                L[1], L[2] = upstream
            # 目标节点的 input link 编号不变（还是这条 link）
        # 把上游节点的 outputs.links 从 in_link 改成 downs 里的新 link id
        if upstream and downs:
            up = idx.get(upstream[0])
            if up:
                for ot in up.get('outputs', []):
                    if ot.get('links') and in_link in ot['links']:
                        i = ot['links'].index(in_link)
                        ot['links'][i] = downs[0][0]
        # 删掉指向 TESpeed 的 link 和节点
        links[:] = [L for L in links if L[3] != tid and L[1] != tid or L in downs]
        links[:] = [L for L in links if L[3] != tid]
        nodes.remove(n)
        idx.pop(tid, None)
        log.append(f'删 TESpeed (节点 {tid})')

    # ---- 3. 采样器 → lcm
    for n in nodes:
        if n.get('type') == 'KSamplerSelect':
            w = n.get('widgets_values') or []
            if w:
                w[0] = 'lcm'
                n['widgets_values'] = w
                log.append(f'sampler→lcm (节点 {n["id"]})')

    # ---- 4. BasicScheduler → ManualSigmas（同 id 原位换）
    for n in nodes:
        if n.get('type') != 'BasicScheduler':
            continue
        nid = n['id']
        out_links = []
        for L in links:
            if L[1] == nid:
                out_links.append(L[0])
        n['type'] = 'ManualSigmas'
        n['title'] = 'Pika 6步 sigmas（官方值·勿改）'
        n['inputs'] = [{"localized_name": "sigmas", "name": "sigmas", "type": "STRING",
                        "widget": {"name": "sigmas"}, "link": None}]
        n['outputs'] = [{"localized_name": "SIGMAS", "name": "SIGMAS", "type": "SIGMAS",
                         "links": out_links, "slot_index": 0}]
        n['properties'] = {"Node name for S&R": "ManualSigmas"}
        n['widgets_values'] = [SIGMAS]
        # 删掉指向它的输入 link（原来是 model ← TESpeed，已删）
        links[:] = [L for L in links if L[3] != nid]
        log.append(f'BasicScheduler→ManualSigmas (节点 {nid})')

    # 重算 last_*
    d['last_node_id'] = max(n['id'] for n in nodes)
    d['last_link_id'] = max([L[0] for L in links] or [0])
    json.dump(d, open(path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print(os.path.basename(path), '|', ' ; '.join(log) if log else '无改动')


if __name__ == '__main__':
    for p in sys.argv[1:]:
        upgrade(p)
