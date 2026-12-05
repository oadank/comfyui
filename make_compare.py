"""放大前后同帧对比图：左=原片，右=放大后，按时间点拼成一张。

用法：python make_compare.py --src orig.mp4 --dst upscaled.mp4 --out out.png [--center-crop 0.35]
"""
import argparse
import json
import pathlib
import subprocess
import tempfile


def duration(p: pathlib.Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "json", str(p)], capture_output=True, text=True, check=True)
    return float(json.loads(r.stdout)["format"]["duration"])


def grab(p: pathlib.Path, t: float, out: pathlib.Path, height: int) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "%.3f" % t, "-i", str(p),
                    "-frames:v", "1", "-vf", "scale=-2:%d:flags=lanczos" % height, str(out)],
                   check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--height", type=int, default=360)
    ap.add_argument("--points", default="0.1,0.35,0.6,0.85", help="按进度比例取帧，逗号分隔")
    args = ap.parse_args()

    src, dst = pathlib.Path(args.src), pathlib.Path(args.dst)
    dur = min(duration(src), duration(dst))
    pts = [round(float(x) * dur, 3) for x in args.points.split(",")]

    work = pathlib.Path(tempfile.mkdtemp(prefix="cmp_"))
    rows = []
    for i, t in enumerate(pts):
        a, b = work / ("s%d.png" % i), work / ("d%d.png" % i)
        grab(src, t, a, args.height)
        grab(dst, t, b, args.height)
        row = work / ("row%d.png" % i)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(a), "-i", str(b),
                        "-filter_complex",
                        "[0:v]pad=iw+8:ih:0:0:color=white[l];[l][1:v]hstack=inputs=2", str(row)],
                       check=True)
        rows.append(row)

    cmd = ["ffmpeg", "-y", "-v", "error"]
    for r in rows:
        cmd += ["-i", str(r)]
    cmd += ["-filter_complex", "vstack=inputs=%d" % len(rows), str(args.out)]
    subprocess.run(cmd, check=True)
    print("COMPARE", args.out, "| 时间点(s):", pts, "| 左=原片 右=放大")


if __name__ == "__main__":
    main()
