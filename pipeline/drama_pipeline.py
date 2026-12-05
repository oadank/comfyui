#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
短剧端到端流水线（本机免费通道，零积分消耗）
============================================
把验证过的零件串成一条可复用链：
  剧本(数据) -> 设定图(z-image) -> 分镜页(qwen2.1) -> 视频(H3, 首镜用设定图做 i2v)
  -> 配音(Hojo TTS) -> ffmpeg 拼装(转场+字幕) -> final.mp4

用法：
  python drama_pipeline.py            # 跑内置最小样片《雨夜便利店》
  python drama_pipeline.py --scale    # 同链但按剧本里被注释的 60-90s 扩展镜跑（会很慢，按需）

所有产物落在 C:\D\opt\comfyui\runs\drama_sample\
8090 网关 = 本机 ComfyUI；TTS = 18792 Hojo；ffmpeg = 本机 8.1.2
"""

import base64
import json
import os
import subprocess
import sys
import time

# ---------- 基础设施 ----------
COMFY = "http://127.0.0.1:8090"
TTS = "http://127.0.0.1:18792"
OUT = r"C:\D\opt\comfyui\runs\drama_sample"
os.makedirs(OUT, exist_ok=True)

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"


def log(*a):
    print("[pipeline]", *a, flush=True)


def call_comfy(path, body, timeout=240):
    import urllib.request
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(COMFY + path, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def gen_image(model, prompt, size, seed=None, tag="img"):
    body = {"model": model, "prompt": prompt, "size": size}
    if seed is not None:
        body["seed"] = seed
    log(f"生图 {model} {size} seed={seed}: {prompt[:30]}...")
    t0 = time.time()
    j = call_comfy("/v1/images/generations", body, timeout=180)
    d = j["data"][0]
    if "b64_json" in d:
        raw = base64.b64decode(d["b64_json"])
    elif "file" in d:
        with open(d["file"], "rb") as f:
            raw = f.read()
    else:
        raise RuntimeError("图片返回无 b64/file: " + str(j))
    p = os.path.join(OUT, f"{tag}.png")
    with open(p, "wb") as f:
        f.write(raw)
    log(f"  -> {p} ({time.time()-t0:.1f}s)")
    return p


def gen_video(prompt, duration, aspect, first_image=None, seed=None, tag="clip"):
    body = {"model": "h3-video", "prompt": prompt, "duration": duration, "aspect": aspect}
    if seed is not None:
        body["seed"] = seed
    if first_image:
        with open(first_image, "rb") as f:
            body["first_image"] = base64.b64encode(f.read()).decode("ascii")
    log(f"视频 H3 {duration}s {aspect} i2v={bool(first_image)}: {prompt[:30]}...")
    t0 = time.time()
    j = call_comfy("/v1/videos", body, timeout=300)
    if not j.get("ok"):
        raise RuntimeError("视频失败: " + str(j))
    src = j["file"].replace("\\", "/")
    p = os.path.join(OUT, f"{tag}.mp4")
    # 拷到样片目录（源在 runs/video）
    with open(src, "rb") as f:
        raw = f.read()
    with open(p, "wb") as f:
        f.write(raw)
    log(f"  -> {p} ({j.get('duration')}s, {time.time()-t0:.1f}s)")
    return p


def tts(text, tag="vo"):
    import urllib.request
    body = json.dumps({"text": text}).encode("utf-8")
    req = urllib.request.Request(TTS + "/tts", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
    p = os.path.join(OUT, f"{tag}.mp3")
    with open(p, "wb") as f:
        f.write(raw)
    log(f"配音 -> {p} ({len(raw)} bytes): {text}")
    return p


def probe_duration(path):
    out = subprocess.check_output(
        [FFPROBE, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path])
    return float(out.decode().strip())


def burn_subtitle(video_path, srt_path, out_path):
    # 每镜单独烧字幕，保证时间轴对齐。
    # 关键：subtitles 滤镜里 Windows 绝对路径的反斜杠/冒号会被当选项分隔符，
    # 所以切到 OUT 目录用相对文件名（无盘符、无反斜杠）。
    subprocess.check_call([
        FFMPEG, "-y", "-i", os.path.basename(video_path),
        "-vf", f"subtitles={os.path.basename(srt_path)}:force_style='FontName=Microsoft YaHei,FontSize=22,Alignment=2,MarginV=40'",
        "-c:a", "copy", os.path.basename(out_path)
    ], cwd=OUT)
    log(f"烧字幕 -> {out_path}")


def write_srt(cues, path):
    def ts(s):
        h = int(s // 3600); m = int((s % 3600) // 60); s2 = s % 60
        return f"{h:02d}:{m:02d}:{s2:06.3f}".replace(".", ",")
    with open(path, "w", encoding="utf-8") as f:
        for i, (start, end, text) in enumerate(cues, 1):
            f.write(f"{i}\n{ts(start)} --> {ts(end)}\n{text}\n\n")
    log(f"SRT -> {path}")


def assemble(clips_sub, vos, srts, out_path):
    # 1) 每镜烧字幕
    sub_clips = []
    for i, (c, s) in enumerate(zip(clips_sub, srts)):
        sp = os.path.join(OUT, f"shot{i+1}_sub.mp4")
        burn_subtitle(c, s, sp)
        sub_clips.append(sp)

    # 2) xfade 串联（统一到 544x960 / 24fps / sar=1）
    durs = [probe_duration(c) for c in sub_clips]
    log("各镜时长:", [round(d, 2) for d in durs])
    fade = 0.4
    off1 = durs[0] - fade
    off2 = durs[0] + durs[1] - 2 * fade
    norm = ("scale=544:960:force_original_aspect_ratio=decrease,"
            "pad=544:960:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24")
    fc = (f"[0:v]{norm}[v0];[1:v]{norm}[v1];[2:v]{norm}[v2];"
          f"[v0][v1]xfade=transition=fade:duration={fade}:offset={off1:.3f}[v01];"
          f"[v01][v2]xfade=transition=fade:duration={fade}:offset={off2:.3f}[v];"
          f"[v]format=yuv420p[vout]")
    tmp_vid = os.path.join(OUT, "_xfade.mp4")
    subprocess.check_call([
        FFMPEG, "-y",
        "-i", sub_clips[0], "-i", sub_clips[1], "-i", sub_clips[2],
        "-filter_complex", fc, "-map", "[vout]", "-c:v", "libx264",
        "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", tmp_vid
    ])
    log("xfade 串联完成")

    # 3) 配音拼接
    concat_list = os.path.join(OUT, "_vo_list.txt")
    with open(concat_list, "w", encoding="utf-8") as f:
        for v in vos:
            f.write(f"file '{v.replace(chr(92), chr(47))}'\n")
    vo_all = os.path.join(OUT, "_vo_all.mp3")
    subprocess.check_call([
        FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", concat_list,
        "-c", "copy", vo_all
    ])
    log("配音拼接完成")

    # 4) 混流：-shortest 防音频溢出截断；若音频比视频长则先 pad 视频
    vid_dur = probe_duration(tmp_vid)
    aud_dur = probe_duration(vo_all)
    extra = []
    if aud_dur > vid_dur + 0.1:
        extra = ["-filter_complex", f"[0:v]tpad=stop_mode=clone:stop_duration={aud_dur-vid_dur:.3f}[v]",
                 "-map", "[v]", "-map", "1:a"]
        log(f"音频({aud_dur:.2f}s)长于视频({vid_dur:.2f}s)，pad 视频")
    else:
        extra = ["-map", "0:v", "-map", "1:a"]
    subprocess.check_call([
        FFMPEG, "-y", "-i", tmp_vid, "-i", vo_all,
        *extra, "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags",
        "+faststart", out_path
    ])
    log(f"成片 -> {out_path} ({probe_duration(out_path):.2f}s)")


# ---------- 剧本（最小样片《雨夜便利店》）----------
# 扩到 60-90s 时，把下面 shots 换成更长的镜列即可，链路不变。
SHOTS = [
    {
        "tag": "shot1",
        "i2v": True,  # 用设定图做首帧
        "img_prompt": ("电影感写实人像，一位二十多岁的亚洲女性林晚，扎低马尾，"
                       "身穿米色长款风衣，站在雨夜便利店的暖光里，侧脸，"
                       "玻璃门映出霓虹，柔和暖色调，细腻皮肤质感，唯美氛围"),
        "video_prompt": ("雨夜街道，暖黄路灯，林晚撑透明伞走向便利店，"
                        "玻璃门映出她的侧脸，暖光，电影感，缓慢推进"),
        "duration": 2,
        "aspect": "9:16",
        "vo": "这座城市，最不缺匆忙的人。",
    },
    {
        "tag": "shot2",
        "i2v": False,
        "video_prompt": ("便利店店内，年轻男店员系着围裙，递给女孩一杯冒着热气的饮杯，"
                        "两人相视一笑，暖光，温馨，电影感"),
        "duration": 2,
        "aspect": "9:16",
        "vo": "可总有一盏灯，为晚归的人留着。",
    },
    {
        "tag": "shot3",
        "i2v": False,
        "video_prompt": ("林晚坐在靠窗吧台，雨停了，窗外城市霓虹渐次亮起，"
                        "她低头抿了一口热饮，安静满足，电影感，暖色调"),
        "duration": 2,
        "aspect": "9:16",
        "vo": "有些温暖，藏在最普通的夜里。",
    },
]

STORYBOARD_PROMPT = ("2x2 四格分镜，黑白线稿风格，不出现任何文字、对话气泡、拟声词、格号："
                     "第一格（左上）雨夜街道全景，女孩撑伞走向便利店；"
                     "第二格（右上）便利店玻璃门，女孩侧脸倒影；"
                     "第三格（左下）店内店员递热饮，两人微笑；"
                     "第四格（右下）女孩坐窗边吧台，窗外霓虹亮起。线条干净，每格有景别标注感。")


def main():
    log("==== 开始端到端样片 ====")
    # 1) 设定图（首镜 i2v 用）
    concept = gen_image("z-image", SHOTS[0]["img_prompt"], "1024x1536", seed=20261028, tag="concept")
    # 2) 分镜页（规划产物）
    board = gen_image("qwen-image-2.1", STORYBOARD_PROMPT, "1024x1536", seed=20261028, tag="storyboard")

    clips, vos, srts = [], [], []
    t_base = 0.0
    for i, s in enumerate(SHOTS):
        first = concept if s.get("i2v") else None
        clip = gen_video(s["video_prompt"], s["duration"], s["aspect"],
                         first_image=first, seed=1000 + i, tag=s["tag"])
        vo = tts(s["vo"], tag=f"vo{i+1}")
        # 字幕时间段：按生成后实际时长对齐（烧字幕阶段用 clip 自身时长）
        dur = probe_duration(clip)
        srt = os.path.join(OUT, f"shot{i+1}.srt")
        write_srt([(0, dur, s["vo"])], srt)
        clips.append(clip); vos.append(vo); srts.append(srt)

    final = os.path.join(OUT, "final.mp4")
    assemble(clips, vos, srts, final)
    log("==== 完成 ====")
    log(f"设定图: {concept}")
    log(f"分镜页: {board}")
    log(f"成片:   {final}")


if __name__ == "__main__":
    main()
