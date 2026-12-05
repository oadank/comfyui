#!/usr/bin/env python3
"""架构探针：跳不跳得开 8090 —— 查清 hypit 的 comfyui provider 依赖 8090 的哪些接口，
   以及 8090 到底替你扛了几件事。零 GPU，纯读文件。"""
import glob
import io
import os
import re
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

print("=" * 74)
print("1) @oadank 那两个 provider 装在哪、源码多大")
roots = [
    os.path.join(os.environ.get("APPDATA", ""), "npm", "node_modules", "@oadank"),
    r"C:\D\opt\hypit-works\mianmian-dance\node_modules\@oadank",
    r"C:\D\opt\hypit-works\node_modules\@oadank",
    r"C:\D\opt\hypit-works\mianmian-dance\.hypit",
]
found = []
for r in roots:
    if os.path.isdir(r):
        for d in sorted(os.listdir(r)):
            p = os.path.join(r, d)
            if os.path.isdir(p):
                found.append(p)
                print(f"   {p}")
if not found:
    print("   没找到 @oadank 目录，全盘搜一次 …")
    for p in glob.glob(r"C:\**\provider-comfyui-*", recursive=True):
        if os.path.isdir(p):
            found.append(p)
            print("   ", p)

srcs = []
for d in found:
    srcs += glob.glob(os.path.join(d, "**", "*.mjs"), recursive=True)
    srcs += glob.glob(os.path.join(d, "**", "*.js"), recursive=True)
    srcs += glob.glob(os.path.join(d, "**", "*.ts"), recursive=True)

print("=" * 74)
print("2) provider 源码里出现的 HTTP 路径 / 关键字（判断它依赖 8090 的什么）")
kw = ["template", "ui_to_api", "prompt", "history", "upload/image", "/view", "first_image",
      "last_image", "sftp", "paramiko", "8001", "8090", "client_id", "ws://", "/prompt"]
for f in srcs[:12]:
    try:
        t = open(f, encoding="utf-8", errors="replace").read()
    except Exception as e:
        print(f"   读不了 {f}: {e}")
        continue
    paths = sorted(set(re.findall(r"[\"'`](/[A-Za-z0-9_\-./]{2,28})[\"'`]", t)))
    hits = {k: len(re.findall(re.escape(k), t)) for k in kw if re.search(re.escape(k), t)}
    print(f"   {os.path.basename(f)} ({len(t)} 字符)")
    print(f"      HTTP 路径: {paths}")
    print(f"      关键字: {hits}")

print("=" * 74)
print("3) 8090 server.py 承担的路由/职责（跳过去就得有人接手这些）")
sp = r"C:\D\opt\comfyui\server.py"
if os.path.exists(sp):
    t = open(sp, encoding="utf-8", errors="replace").read()
    routes = sorted(set(re.findall(r"path\s*(?:==|\.startswith\()\s*[\"']([^\"']+)[\"']", t)))
    print(f"   路由/路径判断 {len(routes)} 个：")
    for r in routes:
        print(f"      {r}")
    jobs = {
        "模板存储（读 templates/*.json）": len(re.findall(r"templates", t)),
        "UI→API 转换（import template_engine）": len(re.findall(r"template_engine|ui_to_api", t)),
        "提示词注入": len(re.findall(r"inject", t)),
        "sftp 上传图到 XDN input": len(re.findall(r"sftp|paramiko", t)),
        "转发到 XDN 8001": len(re.findall(r"8001|100\.119", t)),
        "轮询 history 取产物": len(re.findall(r"history", t)),
        "网页 UI（HTML/JS 内嵌）": len(re.findall(r"<html|<option|<button", t)),
        "队列/并发控制": len(re.findall(r"queue|lock|Thread", t)),
    }
    print("   职责命中次数：")
    for k, v in jobs.items():
        print(f"      {k:34s} {v}")
else:
    print("   缺 server.py")

print("=" * 74)
print("4) XDN 8001 原生有没有「模板」概念（决定能否直连）")
for name, u in [("8001 /templates", "http://100.119.140.33:8001/templates"),
                ("8001 /object_info 前 200 字", "http://100.119.140.33:8001/object_info")]:
    try:
        import urllib.request
        r = urllib.request.urlopen(u, timeout=25)
        body = r.read()[:200].decode("utf-8", errors="replace")
        print(f"   {name}: HTTP {r.status}  {body[:120]!r}")
    except Exception as e:
        print(f"   {name}: ✗ {type(e).__name__} {str(e)[:90]}")
