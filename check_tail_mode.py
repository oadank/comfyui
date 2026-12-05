#!/usr/bin/env python3
"""尾帧模式到底有没有真接上：静态查模板接线 + 查 8090 注入逻辑，零 GPU。

   要回答的问题（老大 2026-09-23 提出）：
     「我理解的只有首帧、首尾帧、尾帧，而且尾帧我都不知道有没有效果」
   本脚本查三件事：
     1) 尾帧模板里，LoadImage 那张图最终连到 H3 节点的哪个输入名？
     2) 那个输入名在节点真实定义里存不存在、是不是 last_frame 语义？
     3) 8090 的注入代码认不认这个槽（会不会静默丢）？
"""
import glob
import io
import json
import os
import re
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

T = r"C:\D\opt\comfyui\templates"


def load(fn):
    p = os.path.join(T, fn)
    if not os.path.exists(p):
        return None, None
    return json.load(open(p, encoding="utf-8")), p


def report(fn, want):
    d, p = load(fn)
    if d is None:
        print(f"  缺模板: {fn}")
        return
    nodes = {n["id"]: n for n in d["nodes"]}
    print("=" * 70)
    print(f"{fn}   ({os.path.getsize(p) // 1024} KB)")
    # 找 H3  conditioning 节点（类型名含 MiniMax，且有 prompt 输入）
    h3s = [n for n in d["nodes"]
           if "MiniMax" in (n.get("type") or "")
           and any((i.get("name") or "") == "prompt" for i in (n.get("inputs") or []))]
    if not h3s:
        print("  🔴 没找到带 prompt 输入的 MiniMax 节点")
        return
    for h3 in h3s:
        print(f"  节点 #{h3['id']} type={h3['type']} title={h3.get('title', '')}")
        ins = {i.get("name"): i.get("link") for i in (h3.get("inputs") or [])}
        print(f"      输入清单: {[k for k in ins if k]}")
        # 每个有连线的输入，回溯源头
        for l in d["links"]:
            lid, src, sslot, dst, dslot, lt = l[0], l[1], l[2], l[3], l[4], l[5]
            if dst != h3["id"]:
                continue
            s = nodes.get(src, {})
            wv = s.get("widgets_values") or []
            tag = str(wv[0])[:40] if wv and not isinstance(wv[0], (dict, list)) else (s.get("type") or "?")
            dname = next((k for k, v in ins.items() if v == lid), f"slot{dslot}")
            print(f"      {dname:22s} ← #{src} {s.get('type')}:{tag}")
        # 关键判定
        names = set(ins)
        hit = [n for n in names if n in want]
        if hit:
            print(f"      ✅ 存在目标槽 {hit}")
        else:
            print(f"      🔴 模板里没有 {want} 这些槽位名 → 尾帧/首帧图无处可连")
    # 图节点数
    li = [n for n in d["nodes"] if (n.get("type") or "").startswith("LoadImage")]
    print(f"  LoadImage 节点 {len(li)} 个:")
    for n in li:
        wv = n.get("widgets_values") or []
        outs = n.get("outputs") or []
        wired = [o.get("links") for o in outs if o.get("links")]
        print(f"      #{n['id']} title={n.get('title','')[:22]:24s} 图={str(wv[0])[:34] if wv else '?'} 出线={wired}")


print("########## 尾帧 / 首尾帧 / 首帧 / 参考复刻 四个模板的接线真相 ##########")
for fn, want in [
    ("minimax_h3（尾帧文生视频）.json", {"last_frame", "end_frame", "tail_frame", "ref_image_0"}),
    ("minimax_h3（首尾帧文生视频）.json", {"first_frame", "last_frame"}),
    ("minimax_h3（首帧文生视频）.json", {"first_frame", "image"}),
    ("minimax_h3（参考复刻文生视频）.json", {"ref_image_0", "ref_images", "first_frame"}),
]:
    report(fn, want)

print("=" * 70)
print("########## 8090 注入代码认哪些槽（尾帧会不会被静默丢）##########")
for f in [r"C:\D\opt\comfyui\server.py", r"C:\D\opt\comfyui\template_engine.py"]:
    if not os.path.exists(f):
        print(f"  缺 {f}")
        continue
    txt = open(f, encoding="utf-8", errors="replace").read()
    print(f"  --- {os.path.basename(f)} ({len(txt)} 字符) ---")
    for kw in ["last_frame", "first_frame", "last_image", "first_image", "ref_image", "MiniMaxH3"]:
        n = len(re.findall(re.escape(kw), txt))
        print(f"      {kw:14s} 出现 {n} 次")
    # 打印注入函数里跟帧相关的行
    for m in re.finditer(r"^.*(last_frame|first_frame|last_image|first_image).*$", txt, re.M):
        s = m.group(0).strip()
        if len(s) < 150 and ("=" in s or "in " in s or "def " in s):
            print(f"      L{txt[:m.start()].count(chr(10)) + 1}: {s[:140]}")
