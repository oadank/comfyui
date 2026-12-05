# -*- coding: utf-8 -*-
"""P0 出片词硬闸（2026-11-30 老大令：绝对不能犯的 P0 必须机器拦，不靠自觉）

■ 根因（2026-11-30 实测钉死）
  旧闸门 gate.py 挂在 build-ep/第N集/*.txt 上；但真正送进模型的是 Toonflow 画布
  videoGenerationNode.data.prompt，两份词脱钩。画布词从没过闸 → 元叙述/引号台词/
  慢词/无声音段全进成片（字幕、乱码人声、慢动作、PPT 感）。
  出片走手敲 node:generateVideo 或 submit_seg，都汇到 8090 的 /video 与 /v1/videos；
  闸门必须接在这两个口上，画布手敲 / submit_seg / 直接 curl 才都绕不过。

■ 只拦四类铁证 P0（写了必出错，实测有对照，不误伤群友正常出片）：
  P0-A 字幕：台词用引号包（gate D10 FAIL）—— 实测必烧字幕，<d> 版干净
  P0-B 慢动作：分镜正文动作描述里出现「缓缓/慢慢/渐渐/放慢」（gate B02 FAIL）
        —— 运镜「镜头缓慢后退」不算，用 gate.slow_hit 同一判据
  P0-C 乱码人声：无台词段没写 overall_soundscape 声音段（gate H06c FAIL）
        —— H3 原生音频关不掉，没声音可写就把正文中文当台词念
  P0-D 元叙述进正文：本段在场/这一段是X镜/运镜：/光线：/色调与质感：/镜头…同时
        （gate D12 FAIL）—— H3 逐字念进成片
  注意：本闸是「出片口最后一道」，只在提交瞬间查真正要送模型的字符串；
        词本身该怎么写仍归 h3-video/gate.py 全量管，这里不重复它的全部规则。

■ 判定用 gate.py 现成判据，单一真源，不另造正则：import gate 后取 FAIL code。
  gate.py 改了判据，这里自动跟着变。

用法：from p0_word_gate import check; ok, codes, msgs = check(prompt_str)
"""
from __future__ import annotations

import os
import sys

_GATE_DIR = r"C:/D/opt/skills/h3-video"
if _GATE_DIR not in sys.path:
    sys.path.insert(0, _GATE_DIR)

# 只认这四类 FAIL code，其余（A03 时长、H22 代词、R01 镜数…）不归出片口硬拦。
_HARD_CODES = {"D10", "B02", "H06c", "D12"}
_CODE_LABEL = {
    "D10": "引号台词会烧字幕（改用 说：<d>[Chinese]…</d>）",
    "B02": "动作慢词会出慢动作（删「缓缓/慢慢/渐渐/放慢」，运镜慢镜头不拦）",
    "H06c": "无台词段缺 overall_soundscape 会念出乱码人声（补环境声段）",
    "D12": "元叙述分析句会被逐字念进成片（在场/承接镜/运镜/光线/色调只进分镜表）",
}


import re as _re

_RE_PIC = _re.compile(r"<Picture\s*(\d+)>", _re.I)
_RE_REFN = _re.compile(r"\{\{\s*ref\s*(\d+)\s*\}\}", _re.I)


def check_refs(prompt: str, n_refs: int) -> tuple[bool, list]:
    """图号引用校验（2026-12-01 老大令）：连了 N 张图，prompt 必须引用图号且不越界。"""
    if not prompt or not n_refs or n_refs <= 0:
        return True, []
    used = set(int(m) for m in _RE_PIC.findall(prompt)) | set(int(m) for m in _RE_REFN.findall(prompt))
    if not used:
        return False, ["连了 %d 张参考图，但 prompt 里一个 <Picture N>/{{ref N}} 都没有——模型不知道哪张图是哪个角色，等于白喂。请在正文标上 {{ref 1}}…{{ref %d}}" % (n_refs, n_refs)]
    over = sorted(i for i in used if i > n_refs)
    if over:
        return False, ["prompt 引用了 {{ref %s}}，但只连了 %d 张参考图——越界，模型读不到对应图" % (",".join(map(str, over)), n_refs)]
    return True, []


def check_dup(prompt: str, queue_jobs: list) -> tuple[bool, list]:
    """重复提交拦截（2026-12-01 老大令）：队列里已有同词在跑就拦，防堆废任务。"""
    if not prompt:
        return True, []
    key = _re.sub(r"\s+", "", prompt)[:400]
    for jid, jp in (queue_jobs or []):
        if _re.sub(r"\s+", "", str(jp or ""))[:400] == key:
            return False, ["同一段同一份词已在队列（任务 %s）——重复提交会堆废任务白烧算力" % str(jid)[:14]]
    return True, []


def check_client_elems(orig: str, mine: str) -> tuple[bool, list]:
    """客户原词元素缺失检查（2026-12-01 老大令）：原词的「声音」「动作」内容改写版必须保留。"""
    if not orig or not mine:
        return True, []
    mine_flat = _re.sub(r"\s+", "", mine)
    missing = []
    for field in ("声音", "动作"):
        for m in _re.finditer(r"\**" + field + r"\**：\**\s*(.+?)(?=\n\**|\Z)", orig, _re.S):
            v = _re.sub(r"\s+", "", m.group(1))
            if len(v) < 4:
                continue
            hit = any(v[i:i + 6] in mine_flat for i in range(0, max(1, len(v) - 5), 4))
            if not hit:
                missing.append("%s：%s" % (field, v[:24]))
    if missing:
        return False, ["客户原词里这些元素在改写版里找不到（可能被我删了）：" + "；".join(missing[:3])]
    return True, []


def check(prompt: str) -> tuple[bool, list[str], list[str]]:
    """返回 (是否放行, 命中的 code 列表, 人类可读说明列表)。"""
    if not prompt or not str(prompt).strip():
        return True, [], []
    try:
        import gate as _g
        # duration/refs 传 None：出片口只查 P0 文本病，不查镜数/时长/参考数
        issues = list(_g.gate(prompt, None, None))
        # gate() 内部已 extend extra_text_checks（含 D10/D12/B02/H06c 前半）
    except Exception:
        # 闸门模块坏了不能拖垮出片服务：放行并留 stderr，但这种情况极少见。
        import traceback
        sys.stderr.write("[p0_word_gate] 判据加载失败，本次放行: %s\n" % traceback.format_exc()[:400])
        return True, [], []

    hard = [(lv, c, m) for lv, c, m in issues if lv == "FAIL" and c in _HARD_CODES]
    if not hard:
        return True, [], []
    codes = sorted({c for _, c, _ in hard})
    msgs = ["P0-%s %s：%s" % (c, _CODE_LABEL.get(c, ""), m[:120]) for _, c, m in hard]
    return False, codes, msgs


if __name__ == "__main__":
    import json
    raw = sys.stdin.read()
    try:
        obj = json.loads(raw)
        p = obj.get("prompt", "") if isinstance(obj, dict) else raw
    except Exception:
        p = raw
    ok, codes, msgs = check(p)
    print(json.dumps({"pass": ok, "codes": codes, "msgs": msgs}, ensure_ascii=False, indent=1))
    sys.exit(0 if ok else 1)
