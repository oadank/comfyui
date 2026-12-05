#!/usr/bin/env python3
"""gate_check.py —— ComfyUI 模板 / 成片 提交前闸门（零 GPU，秒级）。

   来历：2026-09-23 复刻舞蹈视频时，因未做静态验证白跑 5 次 × 15 分钟。
   本脚本把当时踩的每一条坑变成硬检查，任何一条 FAIL 就 exit 1。

   用法：
     python gate_check.py --template "minimax_h3（参考复刻文生视频）" [--prompt-file p.txt]
                          [--expect-img lady_kf1.png ...] [--expect-video lady_master.mp4]
     python gate_check.py --pid <comfyui_prompt_id>          # 跑完回读「实际提交图」比对
     python gate_check.py --check-mp4 <file.mp4>             # 交付前手机兼容体检

   检查项：
     A 提示词真到了条件节点（长度 ≥ --min-prompt，默认 500）
     B 若提示词为空且模板指望 8090 注入 → 核对条件节点类型名是否含 MiniMaxH3（注入器按类型名匹配）
     C 参考图文件名无「模板默认残留」（pasted/ 等），且 --expect-img 全部到位
     D autogrow 同名多槽是否被 ui_to_api 覆盖（UI 连了 N 张、API 只剩 1 张 = FAIL）
     E 视频/音频参考节点的 widgets 是否真的带上了参数（inputs={} = FAIL）
     F 图里是否存在有效输出节点（SaveVideo / VHS_VideoCombine / SaveImage）
     G --check-mp4：level ≤ 51、yuv420p、moov 在 mdat 前、AAC-LC
"""
import argparse
import glob
import io
import json
import os
import subprocess
import sys
import urllib.request

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

LOCAL_TPL = r"C:\D\opt\comfyui\templates"
XDN = os.environ.get("XDN_COMFY", "http://100.119.140.33:8001")
CONSOLE = os.environ.get("COMFY_CONSOLE", "http://127.0.0.1:8090")
MIN_PROMPT_DEFAULT = 500

R = []          # (级别, 名称, 说明)
ok = lambda n, m: R.append(("PASS", n, m))
bad = lambda n, m: R.append(("FAIL", n, m))
warn = lambda n, m: R.append(("WARN", n, m))


def _obj_info():
    try:
        return json.loads(urllib.request.urlopen(f"{XDN}/object_info", timeout=90).read().decode("utf-8"))
    except Exception as e:
        warn("object_info", f"拉不到 XDN object_info（{e}）→ 转换按无校验模式跑，结论可能偏松")
        return {}


def _resolve(t):
    if t.endswith(".json") and os.path.exists(t):
        return t
    hits = glob.glob(os.path.join(LOCAL_TPL, f"*{t.replace('.json','')}*.json"))
    if not hits:
        raise SystemExit(f"找不到模板：{t}（查 {LOCAL_TPL}）")
    return hits[0]


def _text_of(api, node):
    """条件节点的 prompt 输入：可能是字面量，也可能是 ['233',0] 引用"""
    v = (node.get("inputs") or {}).get("prompt")
    if isinstance(v, list) and str(v[0]) in api:
        return str((api[str(v[0])].get("inputs") or {}).get("text", "")), str(v[0])
    return str(v or ""), None


def check_graph(api, ui, want_imgs, want_video, min_prompt):
    """对「转换后的 API 图」做全套体检"""
    cond = [(nid, n) for nid, n in api.items()
            if isinstance(n, dict)
            # 必须是「真的带 prompt 输入」的条件节点：TESpeedMiniMaxH3 这类同名节点没有 prompt，
            # 早先只按关键字匹配会误报（本脚本自己踩的坑，别让它骗你放行或误杀）
            and "prompt" in (n.get("inputs") or {})
            and any(k in str(n.get("class_type", "")) for k in
                    ("MiniMaxH3", "AD_MiniMax_Ref2V", "Ref2V", "ReferenceToVideo", "ImageToVideo"))]
    if not cond:
        warn("A/B 条件节点", "图里没找到 H3 条件节点，跳过提示词与参考图检查")
    for nid, n in cond:
        ct = str(n.get("class_type"))
        text, src = _text_of(api, n)
        # A 提示词
        if len(text) >= min_prompt:
            ok("A 提示词到位", f"#{nid} {ct} ← #{src} 文本 {len(text)} 字")
        else:
            bad("A 提示词丢失", f"#{nid} {ct} 只拿到 {len(text)} 字（要求 ≥{min_prompt}）→ 模型会自由发挥")
            # B 注入器可达性
            if src and "MiniMaxH3" not in ct:
                bad("B 注入器不认该节点",
                    f"类型名 '{ct}' 不含 MiniMaxH3：template_engine L165 会跳过整张图，"
                    f"params['prompt'] 注入不进来 → 提示词必须写死在 #{src} 的 widgets_values[0]")
            elif src:
                warn("B 注入器可达", f"{ct} 类型名匹配，注入应生效；若仍为空，检查 #{src} 是否为文本源节点")
        ins = n.get("inputs") or {}
        # C 参考图
        imgs = {}
        for k, v in ins.items():
            if k.startswith("ref_image") and k != "ref_image_size" and isinstance(v, list) and str(v[0]) in api:
                imgs[k] = str((api[str(v[0])].get("inputs") or {}).get("image", ""))
        dirty = {k: f for k, f in imgs.items() if "pasted/" in f or not f}
        if dirty:
            bad("C 参考图有默认残留", f"{dirty} → 克隆模板没清 widgets_values，会污染比例与背景")
        elif imgs:
            ok("C 参考图干净", json.dumps(imgs, ensure_ascii=False)[:220])
        if want_imgs:
            miss = [w for w in want_imgs if w not in set(imgs.values())]
            (bad if miss else ok)("C 期望参考图齐全",
                                  f"缺 {miss}" if miss else f"{len(want_imgs)} 张全部到位")
        if want_video:
            vids = [str((api.get(str(v[0]), {}).get("inputs") or {}).get("video", ""))
                    for k, v in ins.items() if k.startswith("ref_video") and isinstance(v, list)]
            (ok if want_video in vids else bad)("C 参考视频", f"期望 {want_video}，实到 {vids}")
        # D autogrow 覆盖
        uin = [x for x in next((m for m in ui.get("nodes", []) if str(m.get("id")) == nid), {}).get("inputs", [])]
        for slot in ("ref_images", "ref_videos", "ref_audios"):
            linked = [i for i in uin if i.get("name") == slot and i.get("link") is not None]
            if len(linked) > 1:
                val = ins.get(slot)
                multi = isinstance(val, dict) and len(val) > 1
                (bad if not multi else ok)("D autogrow 未被覆盖",
                    f"UI 里 {slot} 连了 {len(linked)} 槽，API 得到 {type(val).__name__}"
                    + ("" if multi else " → 同名槽被覆盖，只剩一张；多参考图请改用独立命名槽（ref_image_0..8）"))
    # E widget 参数是否带上
    for nid, n in api.items():
        if not isinstance(n, dict):
            continue
        ct = str(n.get("class_type", ""))
        if ct in ("VHS_LoadVideo", "LoadImage", "LoadAudio") and not (n.get("inputs") or {}):
            bad("E 节点参数全丢", f"#{nid} {ct} 的 inputs 为空 → UI 里没在 inputs 数组声明 {{'widget':{{'name':…}}}}")
    e_hits = [n for n in R if n[0] == "FAIL" and n[1].startswith("E")]
    if not e_hits:
        ok("E 节点参数齐", "所有 LoadImage / LoadAudio / VHS_LoadVideo 都带上了 widget 值")
    # F 输出节点
    outs = [str(n.get("class_type")) for n in api.values() if isinstance(n, dict)]
    has_out = any(t in ("VHS_VideoCombine", "SaveVideo", "SaveAnimatedWEBP", "SaveImage") for t in outs)
    (ok if has_out else bad)("F 输出节点存在", f"找到 {[t for t in outs if 'Save' in t or 'Combine' in t] or '无'}")


def check_anchors(ui):
    """H. 锚点秒数不得等间隔 —— 等间隔意味着关键帧落在动作之间的过渡帧上，
       模型拿不到正确的时序目标，复刻出来必然又慢又柔（2026-09-23 实测教训）。
       秒数从 build_ref_template 写进 LoadImage 节点 title 的「关键帧N（X秒）」里取。"""
    import re
    secs = []
    for n in (ui.get("nodes") or []):
        m = re.search(r"关键帧\s*\d+\s*[（(]\s*([\d.]+)\s*秒?\s*[）)]", str(n.get("title") or ""))
        if m:
            secs.append(float(m.group(1)))
    if len(secs) < 3:
        warn("锚点分布", f"只解析到 {len(secs)} 个锚点秒数，无法判断分布（节点 title 需含「关键帧N（X秒）」）")
        return
    secs.sort()
    gaps = [round(b - a, 3) for a, b in zip(secs, secs[1:])]
    if max(gaps) - min(gaps) <= 0.05:
        warn("锚点分布", f"间隔完全等差 {gaps} → 🔴 疑似等间隔瞎抽帧，没落在动作转折点上。"
             "正确做法：母本抽密帧网格（fps=1/0.6,tile=4x7）用眼睛逐段读，"
             "找出甩头/举手/展开/回眸的真实秒数再抽。")
    else:
        ok("锚点分布", f"{len(secs)} 个锚点间隔不等 {gaps} → 落在动作转折点上 ✓")


def cmd_graph(a):
    """直连模式（跳 8090）的闸门：校验预编译好的 ComfyUI API 图。
       与 --template 的区别：这里没有注入器可查（提示词本就该写死在图里），
       但必须多查一条「图是不是比 UI 模板旧」—— 改了模板忘了重导出，是直连模式新增的唯一翻车点。"""
    path = a.graph
    if not os.path.exists(path):
        bad("图存在", f"找不到 API 图：{path}")
        return
    doc = json.load(open(path, encoding="utf-8"))
    api = doc.get("graph") if isinstance(doc.get("graph"), dict) else doc
    meta = doc.get("_meta") or {}
    ok("图可解析", f"{len(api)} 个节点，导出时间 {meta.get('exported_at', '未知')}")
    check_graph(api, {"nodes": []}, a.expect_img, a.expect_video, a.min_prompt)
    # 新鲜度：UI 模板比 API 图新 → 说明改完模板没重跑 export_api.py
    src = meta.get("source_template")
    if src:
        sp = os.path.join(r"C:\D\opt\comfyui\templates", src)
        if os.path.exists(sp):
            import datetime
            mt = datetime.datetime.fromtimestamp(os.path.getmtime(sp)).isoformat(timespec="seconds")
            st = meta.get("source_mtime")
            if st and mt > st:
                bad("图新鲜度", f"UI 模板已改动（{mt}）晚于导出记录（{st}）→ 🔴 必须重跑 "
                    "python C:\\D\\opt\\hypit-works\\_ref\\export_api.py 再提交，否则跑的还是旧结构")
            else:
                ok("图新鲜度", f"UI 模板未改动（{mt} ≤ {st}）✓")
    # 提示词文件也比图新 → 同样要重导出（虽然 provider 运行时会覆盖，但保持一致更好判断）
    pf = meta.get("prompt_file")
    if pf:
        pfp = os.path.join(r"C:\D\opt\hypit-works\mianmian-dance\authors", pf)
        if os.path.exists(pfp):
            import datetime
            pt = datetime.datetime.fromtimestamp(os.path.getmtime(pfp)).isoformat(timespec="seconds")
            (warn if pt > str(meta.get("exported_at", "")) else ok)(
                "提示词新鲜度", f"{pf} 改动于 {pt}，导出时间 {meta.get('exported_at')}"
                + ("（provider 运行时会用文件内容覆盖图里的文本，功能不受影响）" if pt > str(meta.get("exported_at", "")) else " ✓"))
    # 直连专属：确认条件节点的 prompt 链接指向一个真有文本的节点（不靠注入器）
    cond = [(k, v) for k, v in api.items() if "MiniMax" in str(v.get("class_type"))
            and "prompt" in (v.get("inputs") or {})]
    if not cond:
        bad("条件节点", "图里没有带 prompt 输入的 MiniMax 节点")
        return
    for k, v in cond:
        p = (v.get("inputs") or {}).get("prompt")
        if isinstance(p, list) and len(p) == 2:
            src2 = api.get(str(p[0]))
            txt = ((src2 or {}).get("inputs") or {}).get("text") or ""
            if isinstance(txt, str) and len(txt) >= a.min_prompt:
                ok(f"直连提示词 #{k}", f"← #{p[0]} {src2.get('class_type')} {len(txt)} 字 ✓ 无注入器参与")
            elif isinstance(txt, str):
                bad(f"直连提示词 #{k}", f"← #{p[0]} 只有 {len(txt)} 字（低于 {a.min_prompt}）→ 空指令图，别提交")
            else:
                warn(f"直连提示词 #{k}", f"源节点 {src2.get('class_type') if src2 else '?'} 没有 text 字段")
        else:
            bad(f"直连提示词 #{k}", f"prompt 不是节点链接而是 {type(p).__name__}，检查图结构")


def cmd_template(a):
    sys.path.insert(0, r"C:\D\opt\comfyui")
    import template_engine as te
    path = _resolve(a.template)
    ui = json.load(open(path, encoding="utf-8"))
    prompt = ""
    if a.prompt_file:
        prompt = open(a.prompt_file, encoding="utf-8").read().strip()
    oi = _obj_info()
    # 第一关：注入单测（模拟 8090 会做什么）
    if prompt:
        before = json.dumps(ui, ensure_ascii=False)
        te._inject_video_prompt(ui, prompt)
        (ok if json.dumps(ui, ensure_ascii=False) != before else bad)(
            "注入单测", "_inject_video_prompt 改动了 UI" if json.dumps(ui, ensure_ascii=False) != before
            else "UI 未被改动 → 该模板的类型名/链路不在注入器覆盖范围，提示词只能写死在模板里")
    params = {"prompt": prompt or "GATE-CHECK", "duration": a.duration, "ratio": a.ratio}
    try:
        api, ameta = te.ui_to_api(ui, params=params, object_info=oi, save_prefix="GateCheck/probe")
    except Exception as e:
        bad("转换可跑", f"{type(e).__name__}: {str(e)[:300]}")
        return
    ok("转换可跑", f"API 节点 {len(api)} 个，output={ameta.get('output')}")
    check_graph(api, ui, a.expect_img, a.expect_video, a.min_prompt)
    check_anchors(ui)


def cmd_pid(a):
    h = json.loads(urllib.request.urlopen(f"{XDN}/history/{a.pid}", timeout=60).read().decode("utf-8"))
    rec = list(h.values())[0] if h else {}
    p = rec.get("prompt")
    api = p.get("prompt") if isinstance(p, dict) else next((i for i in (p or []) if isinstance(i, dict)), {})
    if not api:
        bad("回读提交图", "history 里没有该 pid 的提交图")
        return
    ok("回读提交图", f"实际提交 {len(api)} 个节点")
    check_graph(api, {"nodes": []}, a.expect_img, a.expect_video, a.min_prompt)
    st = rec.get("status") or {}
    prod = [f.get("filename") for v in (rec.get("outputs") or {}).values()
            for f in ((v.get("images") or []) + (v.get("gifs") or []))]
    (ok if prod else bad)("产物", f"{prod[:2]}  status={st.get('value')}")


def cmd_mp4(a):
    f = a.check_mp4
    if not os.path.exists(f):
        raise SystemExit(f"文件不存在：{f}")
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "stream=codec_type,codec_name,profile,level,pix_fmt,width,height",
                            "-show_entries", "format=duration", "-of", "json", f],
                           capture_output=True, text=True)
    d = json.loads(probe.stdout or "{}")
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), {})
    au = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), None)
    lv = v.get("level")
    if isinstance(lv, int) and lv <= 51:
        ok("H264 level", f"level={lv}（手机硬解上限通常 4.x/5.x）")
    else:
        bad("H264 level", f"level={lv} → 太高，手机播不了；转码必须显式给 -level 4.0")
    (ok if v.get("pix_fmt") == "yuv420p" else bad)("像素格式", f"{v.get('pix_fmt')}（必须 yuv420p）")
    (ok if str(v.get("profile")) in ("High", "Main", "Baseline", "Constrained Baseline") else bad)(
        "profile", f"{v.get('profile')}")
    tr = subprocess.run(["ffprobe", "-v", "trace", f], capture_output=True, text=True)
    blob = (tr.stderr or "") + (tr.stdout or "")
    im, idat = blob.find("type:'moov'"), blob.find("type:'mdat'")
    streamed = 0 <= im < idat
    # 中间产物（ComfyUI 直出的成片）后面还要转码，moov 位置不必卡死；交付版必须卡。
    if streamed:
        ok("faststart", f"moov@{im} mdat@{idat}（moov 在前 ✓）")
    elif getattr(a, "intermediate", False):
        warn("faststart", f"moov@{im} mdat@{idat} 未前置 —— 中间产物可接受，交付版必须转码修掉")
    else:
        bad("faststart", f"moov@{im} mdat@{idat}（moov 必须在前面）")
    if au is None:
        warn("音轨", "无音轨（若本来就要静音可忽略）")
    else:
        (ok if str(au.get("profile")) in ("LC", "aac_low") else bad)("音频", f"{au.get('profile')}（手机要 AAC-LC）")
    print(f"  尺寸 {v.get('width')}x{v.get('height')}  时长 {d.get('format', {}).get('duration')}s")


def main():
    ap = argparse.ArgumentParser(description="ComfyUI 模板/成片 提交前闸门")
    ap.add_argument("--template")
    ap.add_argument("--graph", help="直连模式（跳 8090）：校验预编译的 ComfyUI API 图 .api.json")
    ap.add_argument("--pid")
    ap.add_argument("--check-mp4", dest="check_mp4")
    ap.add_argument("--intermediate", action="store_true",
                    help="按中间产物标准：moov 未前置只 WARN 不 FAIL（交付版别用）")
    ap.add_argument("--prompt-file", dest="prompt_file")
    ap.add_argument("--expect-img", dest="expect_img", nargs="*", default=[])
    ap.add_argument("--expect-video", dest="expect_video")
    ap.add_argument("--duration", type=int, default=15)
    ap.add_argument("--ratio", default="9:16 (Portrait Widescreen)")
    ap.add_argument("--min-prompt", dest="min_prompt", type=int, default=MIN_PROMPT_DEFAULT)
    a = ap.parse_args()
    if not (a.template or a.pid or a.check_mp4 or a.graph):
        ap.print_help()
        raise SystemExit(2)
    if a.graph:
        cmd_graph(a)
    if a.template:
        cmd_template(a)
    if a.pid:
        cmd_pid(a)
    if a.check_mp4:
        cmd_mp4(a)
    fails = [x for x in R if x[0] == "FAIL"]
    warns = [x for x in R if x[0] == "WARN"]
    print("=" * 72)
    for lv, n, m in R:
        print(f"  [{lv}] {n}: {m}")
    print("=" * 72)
    print(f"结论：{'❌ 不许跑片 —— ' + str(len(fails)) + ' 项 FAIL' if fails else '✅ 闸门通过'}"
          + (f"（另有 {len(warns)} 项 WARN）" if warns else ""))
    raise SystemExit(1 if fails else 0)


if __name__ == "__main__":
    main()
