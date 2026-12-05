#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""作者/导演台工作流预检：模型精确名、参考图存在、同名重复、二采标志。

用法：
  python workflow_preflight.py <workflow.json> --author --refs-manifest refs.json
  python workflow_preflight.py <workflow.json> --json

退出码：0 通过；2 有硬伤。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import model_inventory
import template_engine

MODEL_EXTS = (".safetensors", ".pt", ".pth", ".ckpt", ".gguf", ".onnx", ".bin")


def _base(url: str | None) -> str:
    return (url or model_inventory._base_url(None)).rstrip("/")


def _get_json(url: str):
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _node_schema(oi: dict, class_type: str) -> dict:
    return ((oi.get(class_type) or {}).get("input") or {})


def _is_link(v) -> bool:
    return isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and isinstance(v[1], int)


def check_model_values(api: dict, oi: dict) -> list[str]:
    """只查模型枚举值；不拿 UI→API 的控件错位当工作流错误。"""
    errors = []
    for nid, node in api.items():
        ct = node.get("class_type")
        if not ct:
            continue
        schema = _node_schema(oi, ct)
        if not schema:
            errors.append(f"[{nid}] node schema not found: {ct}")
            continue
        for section in ("required", "optional"):
            for name, desc in (schema.get(section) or {}).items():
                value = (node.get("inputs") or {}).get(name)
                if _is_link(value) or not isinstance(value, str):
                    continue
                if not value.lower().endswith(MODEL_EXTS):
                    continue
                typ = desc[0] if isinstance(desc, list) and desc else None
                if isinstance(typ, list):
                    norm = {str(x).replace("\\", "/") for x in typ}
                    if value.replace("\\", "/") not in norm:
                        errors.append(f"[{nid}] {ct}.{name}: model not in combo: {value!r}")
    return errors


def _refs_from_ui(ui: dict) -> list[dict]:
    refs = []
    for n in ui.get("nodes", []):
        if n.get("type") != "MiniMaxH3Director":
            continue
        wv = n.get("widgets_values") or []
        if len(wv) < 12 or not isinstance(wv[11], str):
            continue
        try:
            timeline = json.loads(wv[11])
        except Exception:
            continue
        candidates = []
        g = timeline.get("global") or {}
        candidates.extend(g.get("refs") or [])
        for seg in timeline.get("segments") or []:
            candidates.extend(seg.get("refs") or [])
            for key in ("startImage", "endImage"):
                if isinstance(seg.get(key), dict):
                    candidates.append(seg[key])
        seen = set()
        for item in candidates:
            if not isinstance(item, dict):
                continue
            name = item.get("fileName") or item.get("imageFile") or ""
            if not name:
                continue
            sub = item.get("subfolder") or ""
            if "/" in name and not sub:
                sub, name = name.rsplit("/", 1)
            key = (sub, name)
            if key not in seen:
                seen.add(key)
                refs.append({"subfolder": sub, "fileName": name})
    return refs


def ref_exists(base: str, ref: dict) -> bool:
    q = urllib.parse.urlencode({"filename": ref["fileName"], "type": "input", "subfolder": ref.get("subfolder") or ""})
    try:
        with urllib.request.urlopen(base + "/view?" + q, timeout=20) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def load_manifest(path: str | None) -> set[str] | None:
    if not path:
        return None
    data = json.load(open(path, encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("refs") or data.get("files") or []
    names = set()
    for item in data:
        if isinstance(item, str):
            names.add(item.replace("\\", "/").rsplit("/", 1)[-1])
        elif isinstance(item, dict):
            name = item.get("fileName") or item.get("imageFile") or item.get("name")
            if name:
                names.add(str(name).replace("\\", "/").rsplit("/", 1)[-1])
    return names


def check_refs(base: str, refs: list[dict], manifest: set[str] | None, author: bool) -> list[str]:
    errors = []
    if author and manifest is None:
        errors.append("author workflow requires --refs-manifest")
    for ref in refs:
        name = ref["fileName"]
        if manifest is not None and name not in manifest:
            errors.append(f"ref not in manifest: {name}")
        if not ref_exists(base, ref):
            errors.append(f"ref file not found in ComfyUI input: {ref.get('subfolder','')}/{name}")
    if author and not refs:
        errors.append("author workflow has no reference images")
    return errors


def check_model_duplicates(inv: dict, api: dict) -> list[str]:
    errors = []
    for nid, node in api.items():
        for name, value in (node.get("inputs") or {}).items():
            if not isinstance(value, str) or not value.lower().endswith(MODEL_EXTS):
                continue
            norm = value.replace("\\", "/")
            paths = inv["by_basename"].get(norm.rsplit("/", 1)[-1]) or []
            if len(paths) > 1 and "/" not in norm:
                errors.append(f"[{nid}] {name}: ambiguous bare model name, candidates: {' | '.join(paths)}")
    return errors


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("workflow")
    ap.add_argument("--api")
    ap.add_argument("--base-url")
    ap.add_argument("--refs-manifest")
    ap.add_argument("--author", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    base = _base(args.base_url)
    ui = json.load(open(args.workflow, encoding="utf-8-sig"))
    oi = _get_json(base + "/object_info")
    inv = model_inventory.collect(base)
    api = json.load(open(args.api, encoding="utf-8")) if args.api else template_engine.ui_to_api(
        ui, params={}, object_info=oi, save_prefix="preflight")[0]
    errors = []
    errors.extend(check_model_values(api, oi))
    refs = _refs_from_ui(ui)
    errors.extend(check_refs(base, refs, load_manifest(args.refs_manifest), args.author))
    errors.extend(check_model_duplicates(inv, api))
    requires_second = any(
        n.get("class_type") == "MiniMaxH3DirectorRefine" and n.get("inputs", {}).get("confirm_first_pass") is True
        for n in api.values()
    )
    result = {
        "ok": not errors,
        "errors": errors,
        "refs": refs,
        "requires_second_queue": requires_second,
        "api_nodes": len(api),
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("PREFLIGHT", "PASS" if not errors else "FAIL")
        print("refs", len(refs), "requires_second_queue", requires_second)
        for e in errors:
            print("ERROR", e)
    return 0 if not errors else 2


if __name__ == "__main__":
    raise SystemExit(main())
