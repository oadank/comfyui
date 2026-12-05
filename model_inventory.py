#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""模型台账：只读 ComfyUI object_info 的模型枚举，按 basename 检测重复路径。

用法：
  python model_inventory.py                 # 打印所有模型 + 重复项
  python model_inventory.py --json          # JSON
  python model_inventory.py --resolve NAME  # 精确解析一个模型名
  python model_inventory.py --check NAME    # 只检查名字是否可解析，不打印全表

退出码：
  0 成功 / 解析唯一
  2 找不到或同名多路径（歧义）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import config
except Exception:
    config = None

EXTS = (".safetensors", ".pt", ".pth", ".ckpt", ".gguf", ".onnx", ".bin")


def _base_url(value: str | None) -> str:
    if value:
        return value.rstrip("/")
    if config is not None:
        return str(config.COMFY_URL).rstrip("/")
    return "http://127.0.0.1:8090"


def _walk_inputs(schema: dict):
    inp = schema.get("input") or {}
    for section in ("required", "optional"):
        for name, desc in (inp.get(section) or {}).items():
            if isinstance(desc, list) and desc:
                yield section, name, desc[0], desc


def collect(base: str) -> dict:
    with urllib.request.urlopen(base + "/object_info", timeout=30) as r:
        oi = json.loads(r.read().decode("utf-8"))
    seen: dict[str, set[str]] = {}
    entries: list[dict] = []
    for class_type, schema in oi.items():
        for section, input_name, type_spec, desc in _walk_inputs(schema):
            options = type_spec if isinstance(type_spec, list) else None
            if options is None and isinstance(desc, list) and len(desc) > 1 and isinstance(desc[0], list):
                options = desc[0]
            if not options:
                continue
            for value in options:
                if not isinstance(value, str) or not value.lower().endswith(EXTS):
                    continue
                norm = value.replace("\\", "/")
                base_name = norm.rsplit("/", 1)[-1]
                seen.setdefault(base_name, set()).add(norm)
                entries.append({"node": class_type, "input": input_name, "value": norm, "basename": base_name})
    return {"base_url": base, "entries": entries, "by_basename": {k: sorted(v) for k, v in sorted(seen.items())}}


def resolve(inv: dict, name: str) -> tuple[int, str]:
    norm = name.replace("\\", "/")
    exact = [e for e in inv["entries"] if e["value"] == norm]
    if exact:
        return 0, exact[0]["value"]
    base = norm.rsplit("/", 1)[-1]
    paths = inv["by_basename"].get(base) or []
    if not paths:
        return 2, "not_found"
    if len(paths) == 1:
        return 0, paths[0]
    return 2, "ambiguous: " + " | ".join(paths)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--resolve")
    ap.add_argument("--check")
    args = ap.parse_args()
    base = _base_url(args.base_url)
    try:
        inv = collect(base)
    except Exception as exc:
        print("MODEL_INVENTORY_FAILED", repr(exc))
        return 2
    target = args.resolve or args.check
    if target:
        rc, result = resolve(inv, target)
        print(json.dumps({"query": target, "ok": rc == 0, "result": result}, ensure_ascii=False))
        return rc
    if args.json:
        print(json.dumps(inv, ensure_ascii=False, indent=2))
        return 0
    dups = {k: v for k, v in inv["by_basename"].items() if len(v) > 1}
    print("BASE", inv["base_url"])
    print("BASENAMES", len(inv["by_basename"]), "DUPLICATES", len(dups))
    for name, paths in dups.items():
        print("DUP", name)
        for p in paths:
            print("   ", p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
