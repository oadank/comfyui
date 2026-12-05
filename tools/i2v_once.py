# -*- coding: utf-8 -*-
"""I2VA 首帧生视频 —— 绕开 /video 的默认 postprocess=False，显式开后处理（插帧+放大+颗粒）。
用法: python i2v_once.py <首帧图绝对路径> <提示词文件.txt> <秒数> [--wushu]
"""
import sys, os, json, time, uuid, urllib.request, mimetypes

sys.path.insert(0, r"C:\D\opt\comfyui")
import config  # noqa: E402
from xdn_client import ComfyUIGenerator, XDNStatus  # noqa: E402

BASE = config.current_comfy_url()
generator = ComfyUIGenerator(XDNStatus())


def upload_first(img_bytes, name):
    boundary = "----gw" + uuid.uuid4().hex
    body = b"".join([
        ('--%s\r\nContent-Disposition: form-data; name="image"; filename="%s"\r\n'
         'Content-Type: application/octet-stream\r\n\r\n' % (boundary, name)).encode(),
        img_bytes,
        ('\r\n--%s\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n--%s--\r\n'
         % (boundary, boundary)).encode()])
    req = urllib.request.Request(
        BASE + "/upload/image", data=body,
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.loads(r.read().decode("utf-8"))
    got = d.get("name") or ""
    print("[upload] ->", got, "| bytes", len(img_bytes), flush=True)
    if not got:
        raise RuntimeError("上传失败: %s" % d)
    return got


def main():
    img_path, prompt_path, secs = sys.argv[1], sys.argv[2], float(sys.argv[3])
    wushu = "--wushu" in sys.argv
    prompt = open(prompt_path, encoding="utf-8").read().strip()
    img = open(img_path, "rb").read()
    print(f"[in] base={BASE} 秒数={secs} 词数={len(prompt.split())} wushu={wushu}", flush=True)

    first = upload_first(img, "svc_i2v_%s.png" % uuid.uuid4().hex[:8])
    t0 = time.time()
    v = generator.gen_video(prompt, first, None, duration_s=secs,
                            aspect="16:9", postprocess=True, wushu=wushu)
    print("[gen] 出片 %s | 耗时 %.0fs" % (v, time.time() - t0), flush=True)

    fn = v.get("filename") or v.get("name")
    sub = v.get("subfolder") or "video"
    url = "%s/view?filename=%s&subfolder=%s&type=output" % (
        BASE, urllib.parse.quote(str(fn)), urllib.parse.quote(str(sub)))
    raw = urllib.request.urlopen(url, timeout=600).read()
    out_dir = r"C:\D\opt\comfyui\runs\video"
    os.makedirs(out_dir, exist_ok=True)
    local = os.path.join(out_dir, str(fn))
    open(local, "wb").write(raw)
    print("[done] %s (%d 字节) 总耗时 %.0fs" % (local, len(raw), time.time() - t0), flush=True)


if __name__ == "__main__":
    main()
