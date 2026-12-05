#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""通用 ComfyUI API prompt 必填参数校验（2026-11-27 老大令：别再漏 SaveVideo.format 这类必填）。

用法：
  python validate_prompt.py <prompt.json>                    # 校验
  python validate_prompt.py <prompt.json> --self-test-missing-format   # 负样本：应拦下这个假节点并 PASS

真源：远端 XDB /object_info/<class_type> 的 input.required（走 SSH，和提交同一台机）。
必填缺失 → exit 2。schema 拉不到也 → exit 2（不许裸奔提交）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import config
except Exception:
    config = None

CACHE = {}


def _remote_schema(class_type):
    """通过 SSH 在 XDB 本机 curl /object_info，拿到节点 required 列表。"""
    if class_type in CACHE:
        return CACHE[class_type]
    import paramiko
    if config is None or not getattr(config, "XDB_HOST", None):
        raise RuntimeError("config 不可用，无法拉 schema")
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(config.XDB_HOST, username=config.XDB_USER,
              password=config.XDB_PASS, timeout=15)
    try:
        py = "python" if str(getattr(config, "XDB_HOST", "")) == "100.119.140.33" else "python3"
        cmd = ("curl -s -m 15 http://127.0.0.1:8000/object_info/%s "
               "| %s -c \"import sys,json;d=json.load(sys.stdin);"
               "n=d.get('%s',{});print(json.dumps(list((n.get('input') or {})"
               ".get('required',{}).keys())))\"") % (class_type, py, class_type)
        i, o, e = c.exec_command(cmd, timeout=25)
        out = o.read().decode("utf-8", "ignore").strip()
        req = json.loads(out)
        if not isinstance(req, list):
            raise ValueError("bad schema: " + out[:200])
    finally:
        c.close()
    CACHE[class_type] = req
    return req


def validate(prompt, inject_missing_format=False):
    bad = []
    if inject_missing_format:
        prompt = dict(prompt)
        prompt["__SELFTEST__"] = {
            "class_type": "SaveVideo",
            "inputs": {"video": ["1", 0], "filename_prefix": "selftest"},
        }
    for nid, node in prompt.items():
        ct = node.get("class_type") if isinstance(node, dict) else None
        if not ct:
            continue
        inp = node.get("inputs", {})
        try:
            req = _remote_schema(ct)
        except Exception as e:
            bad.append("[%s] %s schema 拉取失败: %s" % (nid, ct, e))
            continue
        miss = [k for k in req if k not in inp or inp[k] in (None, "", [], {})]
        if miss:
            bad.append("[%s] %s 缺必填: %s" % (nid, ct, ", ".join(miss)))
    return (not bad), bad


def main():
    if len(sys.argv) < 2:
        print("usage: python validate_prompt.py <prompt.json> [--self-test-missing-format]")
        return 2
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    prompt = d.get("prompt", d)
    selftest = "--self-test-missing-format" in sys.argv
    ok, bad = validate(prompt, inject_missing_format=selftest)
    if ok:
        print("validate_prompt OK: %d nodes, all required inputs present" % len(prompt))
        if selftest:
            print("SELFTEST FAILED: 负样本没被抓住 —— 校验失效！")
            return 2
        return 0
    print("validate_prompt FAILED:")
    for b in bad:
        print("  " + b)
    if selftest and any("__SELFTEST__" in b for b in bad):
        print("SELFTEST PASS: 负样本(SaveVideo 缺 format)被正确拦截")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
