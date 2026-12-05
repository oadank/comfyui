#!/usr/bin/env python3
"""视频放大/补帧客户端（8090 /v1/videos 的 relayvsr-x2、seedvr2-upscale）。

固化三条已被踩过的坑：
  1. 任务状态真实值是 completed / failed，不是 OpenAI 风格的 succeeded；
     只认 succeeded 会死等满超时。
  2. 分块必须覆盖到片尾，否则尾部秒数被静默丢掉。
  3. RelayVSR 有内存闸门（宽×高×帧数 ≤ 4e8 且帧数 ≤ 500），必须按闸门反推分块时长。

用法：
  python vsr_upscale.py --input in.mp4 --output out.mp4
  python vsr_upscale.py --input in.mp4 --output out.mp4 --model seedvr2-upscale
  python vsr_upscale.py --input in.mp4 --output out.mp4 --target 1280x720 --crf 18
"""
from __future__ import annotations

import argparse
import base64
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.request

BASE_DEFAULT = "http://127.0.0.1:8090"
DONE = {"completed", "succeeded"}
FAIL = {"failed", "error", "cancelled", "canceled"}
AREA_LIMIT = 400_000_000   # 宽×高×帧数
FRAME_LIMIT = 500          # 单任务帧数


def sh(cmd: list[str], quiet: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], check=True,
                          capture_output=quiet, text=True)


def probe(path: pathlib.Path) -> dict:
    r = sh(["ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate,nb_frames",
            "-show_entries", "format=duration", "-of", "json", str(path)])
    j = json.loads(r.stdout)
    st = j["streams"][0]
    num, den = (st.get("r_frame_rate") or "30/1").split("/")
    fps = float(num) / float(den or 1)
    nb = st.get("nb_frames")
    dur = float(j["format"]["duration"])
    nb = int(nb) if nb and nb.isdigit() else int(round(dur * fps))
    return {"w": int(st["width"]), "h": int(st["height"]), "fps": fps,
            "frames": nb, "duration": dur}


def has_audio(path: pathlib.Path) -> bool:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a",
                        "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    return "audio" in r.stdout


def post_json(url: str, body: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def plan_chunks(info: dict, model: str, chunk_sec: float | None) -> list[tuple[float, float]]:
    w, h, fps, dur = info["w"], info["h"], info["fps"], info["duration"]
    if model.startswith("seedvr2"):
        limit = 8.0
    elif chunk_sec:
        limit = chunk_sec
    else:
        by_frames = FRAME_LIMIT / max(fps, 1.0)
        by_area = AREA_LIMIT / max(w * h * fps, 1.0)
        limit = min(by_frames, by_area, 15.0)
    limit = max(limit, 1.0)
    out, start = [], 0.0
    while start < dur - 0.02:
        d = min(limit, dur - start)
        out.append((round(start, 3), round(d, 3)))
        start += d
    return out


def upscale_one(chunk: pathlib.Path, dst: pathlib.Path, model: str, base: str,
                detail: float, poll: int = 900) -> pathlib.Path:
    data = base64.b64encode(chunk.read_bytes()).decode("ascii")
    res = post_json(base + "/v1/videos", {"model": model, "video": data, "detail": detail})
    vid = res.get("id")
    if not vid:
        raise RuntimeError("提交未返回任务 id: " + json.dumps(res, ensure_ascii=False)[:400])
    print("  TASK", vid, flush=True)
    for _ in range(poll):
        st = get_json(base + "/v1/videos/" + vid)
        status = st.get("status")
        if status in DONE:
            with urllib.request.urlopen(base + "/v1/videos/" + vid + "/content", timeout=900) as r:
                dst.write_bytes(r.read())
            return dst
        if status in FAIL:
            raise RuntimeError("任务失败: " + json.dumps(st, ensure_ascii=False)[:600])
        time.sleep(3)
    raise TimeoutError("任务超时: " + vid)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--model", default="relayvsr-x2")
    ap.add_argument("--base", default=BASE_DEFAULT)
    ap.add_argument("--chunk", type=float, default=None, help="分块秒数，默认按闸门自动算")
    ap.add_argument("--detail", type=float, default=1.0)
    ap.add_argument("--target", default="", help="如 1280x720；留空则保持模型输出尺寸")
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--workdir", default="")
    args = ap.parse_args()

    src = pathlib.Path(args.input).resolve()
    out = pathlib.Path(args.output).resolve()
    work = pathlib.Path(args.workdir) if args.workdir else pathlib.Path(tempfile.mkdtemp(prefix="vsr_"))
    work.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)

    info = probe(src)
    print("SRC %dx%d %.2ffps %d帧 %.3fs" % (info["w"], info["h"], info["fps"], info["frames"], info["duration"]), flush=True)
    chunks = plan_chunks(info, args.model, args.chunk)
    print("PLAN %d 段:" % len(chunks), chunks, flush=True)

    ups: list[pathlib.Path] = []
    for i, (start, dur) in enumerate(chunks):
        chunk = work / ("part%d.mp4" % i)
        if not chunk.exists():
            sh(["ffmpeg", "-y", "-v", "error", "-ss", "%.3f" % start, "-t", "%.3f" % dur,
                "-i", src, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", chunk])
        dst = work / ("part%d_up.mp4" % i)
        if dst.exists() and dst.stat().st_size > 100_000:
            print("[%d/%d] 复用 %s" % (i + 1, len(chunks), dst.name), flush=True)
        else:
            print("[%d/%d] 放大 %.2f~%.2fs" % (i + 1, len(chunks), start, start + dur), flush=True)
            upscale_one(chunk, dst, args.model, args.base, args.detail)
        ups.append(dst)

    concat = work / "concat.txt"
    concat.write_text("".join("file '%s'\n" % p.as_posix() for p in ups), encoding="utf-8")
    joined = work / "joined_up.mp4"
    sh(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", concat, "-c", "copy", joined])

    cmd = ["ffmpeg", "-y", "-v", "error", "-i", joined]
    audio = "0:a" if has_audio(joined) else None
    if audio is None:
        cmd += ["-i", src]
        audio = "1:a"
    cmd += ["-map", "0:v", "-map", audio]
    if args.target:
        cmd += ["-vf", "scale=%s:flags=lanczos" % args.target.replace("x", ":")]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", str(args.crf), "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", out]
    sh(cmd)

    fin = probe(out)
    print("OUT %s | %dx%d %.2ffps %d帧 %.3fs | %.1fMB"
          % (out, fin["w"], fin["h"], fin["fps"], fin["frames"], fin["duration"], out.stat().st_size / 1048576),
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
