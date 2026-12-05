# -*- coding: utf-8 -*-
"""Z-Image 人像皮肤 QC —— 出图后自查（v3：双口径）

用法:
    python skin_qc.py <图片路径> [更多图片...]
    退出码 0 = 无硬失败（可能有警告）；1 = 有硬失败；2 = 参数错误

为什么要双口径（v1/v2 都栽过）：
  - 只对整个面部框求均值（v1）：暖色道具/窗帘/墙面会把 b* 带偏，把正常暖调照片误判成黄。
  - 只统计肤色像素（v2）：白色镜面高光点本身就不是肤色，会被排除 → 反光点测不出；
    欠曝时肤色像素极少且都是亮部 → 欠曝也测不出。
  - 因此：**色彩（a*/b*/C*）只算肤色像素；曝光（L*）与高光裁切算整个面部框。**

ROI = 画面宽 20%~80% × 高 8%~60%（偏向脸部所在的上半部）。
孤立高光斑（specular hotspot）单独用连通域检测：面积 15~1200 像素、且外圈 ≥50% 是
肤色像素的裁切小块才计入——亮窗户、白衣服那类大面积高光不会被误算成「脸上反光点」。
"""
import sys
import os
from PIL import Image, ImageFilter, ImageStat

ROI_X = (0.20, 0.80)
ROI_Y = (0.08, 0.60)

# YCbCr 经典肤色区间
Y_MIN, Y_MAX = 40, 250
CB_MIN, CB_MAX = 77, 127
CR_MIN, CR_MAX = 133, 173

# 阈值（本机 8 张样本标定，见 zimage.md 7.2 / 7.3）
TH = {
    'L_dark': 35.0,        # 面部明度下限
    'L_bright': 70.0,      # 面部明度上限
    'C_pale': 8.0,         # 皮肤色度下限（低于=蜡白/石膏）
    'C_sat': 26.0,         # 皮肤色度上限
    'b_warm': 12.0,        # 皮肤黄蓝轴：>此值记偏暖
    'b_blue': -12.0,       # 皮肤黄蓝轴：<此值记偏青
    'a_pale': 5.0,         # 皮肤红通道下限（低于=无血色）
    'clip_warn': 0.10,     # 面部高光裁切率 警告线
    'clip_fail': 0.20,     # 面部高光裁切率 失败线
    'dot_min': 6,         # 孤立高光斑面积下限（像素）
    'dot_max': 600,       # 孤立高光斑面积上限
    'dot_ring_skin': 0.5,  # 外圈肤色像素占比阈值
    'dots_many': 6,        # 孤立高光斑数量：多于此值需判断
    'clip_combo': 0.15,    # 光斑多 且 裁切率≥此值 → 判皮肤镜面高光斑
    'sharp_soft': 25.0,    # 全图细节锐度下限
    'cover_low': 1.5,      # 肤色像素覆盖率下限
}

# 硬失败（退出码 1）/ 警告（仅提示）
# 硬失败只保留「机器能可靠判定」的 5 项
FAIL = {'NO_SKIN', 'PALE', 'BLOODLESS', 'UNDEREXPOSED', 'OVEREXPOSED'}
# 高光斑类降级为警告：实测无法区分「眼镜/窗户/首饰反光」与「皮肤油光点」，
# 一张正常逆光图会被误判 30 处，故必须人工看图确认，不做机器门槛。
WARN = {'WARM_CAST', 'BLUE_CAST', 'SATURATED', 'HIGHLIGHT_HOT',
        'SPECULAR_HOTSPOT', 'SPECULAR_DOTS', 'SMOOTHED'}


def _is_skin(y, cb, cr):
    return CB_MIN <= cb <= CB_MAX and CR_MIN <= cr <= CR_MAX and Y_MIN <= y <= Y_MAX


def count_specular_dots(w, h, skin_mask, clipped):
    """孤立高光斑：连通域 >= dot_min，<= dot_max，且外圈以肤色为主。"""
    seen = bytearray(len(skin_mask))
    dots = 0
    for start in clipped:
        if seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        blob = []
        while stack:
            i = stack.pop()
            blob.append(i)
            if len(blob) > TH['dot_max']:
                break
            y, x = divmod(i, w)
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                ny, nx = y + dy, x + dx
                if 0 <= ny < h and 0 <= nx < w:
                    j = ny * w + nx
                    if not seen[j] and (j in clipped):
                        seen[j] = 1
                        stack.append(j)
        if not (TH['dot_min'] <= len(blob) <= TH['dot_max']):
            continue
        # 外圈肤色占比
        blobset = set(blob)
        ring = skin = 0
        for i in blob:
            y, x = divmod(i, w)
            for dy in (-2, -1, 0, 1, 2):
                for dx in (-2, -1, 0, 1, 2):
                    ny, nx = y + dy, x + dx
                    if 0 <= ny < h and 0 <= nx < w:
                        j = ny * w + nx
                        if j in blobset:
                            continue
                        ring += 1
                        if skin_mask[j]:
                            skin += 1
        if ring and skin / float(ring) >= TH['dot_ring_skin']:
            dots += 1
    return dots


def measure(path):
    im = Image.open(path).convert('RGB')
    W, H = im.size
    box = (int(W * ROI_X[0]), int(H * ROI_Y[0]), int(W * ROI_X[1]), int(H * ROI_Y[1]))
    roi = im.crop(box)

    # --- 口径 A：整个面部框（曝光 / 高光裁切）---
    roi_lab = ImageStat.Stat(roi.convert('LAB')).mean
    L_roi = roi_lab[0] * 100.0 / 255.0
    roi_y = list(roi.convert('YCbCr').getdata())
    n = len(roi_y)
    nclip = sum(1 for (y, cb, cr) in roi_y if y >= 245)
    clip = nclip / float(n) * 100.0 if n else 0.0

    # --- 口径 B：肤色像素（色彩 / 覆盖率）---
    rgb_px = list(roi.getdata())
    rw, rh = roi.size
    skin_mask = bytearray(rw * rh)
    clipped = set()
    sr = sg = sb = 0
    nskin = 0
    for idx, ((r, g, b), (y, cb, cr)) in enumerate(zip(rgb_px, roi_y)):
        if _is_skin(y, cb, cr):
            skin_mask[idx] = 1
            nskin += 1
            sr += r
            sg += g
            sb += b
        elif y >= 240:
            clipped.add(idx)
    cover = nskin / float(n) * 100.0 if n else 0.0
    dots = count_specular_dots(rw, rh, skin_mask, clipped) if clipped else 0

    m = dict(size=(W, H), L_roi=L_roi, clip=clip, cover=cover, dots=dots,
             sharp=ImageStat.Stat(im.convert('L').filter(ImageFilter.FIND_EDGES)).stddev[0],
             mean_lum=ImageStat.Stat(im.convert('L')).mean[0],
             L=None, a=None, b=None, C=None)
    if nskin >= 200:
        patch = Image.new('RGB', (1, 1), (sr // nskin, sg // nskin, sb // nskin))
        l0, a0, b0 = patch.convert('LAB').getpixel((0, 0))
        m['L'] = l0 * 100.0 / 255.0
        m['a'] = a0 - 128.0
        m['b'] = b0 - 128.0
        m['C'] = (m['a'] ** 2 + m['b'] ** 2) ** 0.5
    return m


def judge(m):
    d = []
    if m['cover'] < TH['cover_low'] or m['L'] is None:
        d.append(('NO_SKIN', '肤色像素覆盖仅 %.2f%%（阈值 %.1f%%），主体非皮肤/石膏白模/构图偏移'
                  % (m['cover'], TH['cover_low'])))
        return d
    # 曝光
    if m['L_roi'] < TH['L_dark']:
        d.append(('UNDEREXPOSED', '面部框 L*=%.1f < %.0f，主光不足/脸落阴影' % (m['L_roi'], TH['L_dark'])))
    if m['L_roi'] > TH['L_bright']:
        d.append(('OVEREXPOSED', '面部框 L*=%.1f > %.0f，高光区膨胀、中间调压缩' % (m['L_roi'], TH['L_bright'])))
    # 高光：光斑多 + 裁切也高 = 皮肤镜面高光；只有光斑多 = 多半是眼镜/首饰反光
    if m['dots'] >= TH['dots_many'] and m['clip'] >= TH['clip_combo']:
        d.append(('SPECULAR_HOTSPOT', '孤立高光斑 %d 处 + 高光裁切 %.2f%%——需看图确认是皮肤油光点还是眼镜/窗户/首饰反光'
                  % (m['dots'], m['clip'])))
    elif m['dots'] >= TH['dots_many']:
        d.append(('SPECULAR_DOTS', '孤立高光斑 %d 处（裁切 %.2f%% 不高）——多半是眼镜/首饰反光，人工确认'
                  % (m['dots'], m['clip'])))
    elif m['clip'] >= TH['clip_fail']:
        d.append(('SPECULAR_HOTSPOT', '面部高光裁切 %.2f%% 偏高，需看图确认来源' % m['clip']))
    elif m['clip'] > TH['clip_warn']:
        d.append(('HIGHLIGHT_HOT', '面部高光裁切 %.2f%% 偏高（警告线 %.2f%%）' % (m['clip'], TH['clip_warn'])))
    # 色彩（肤色像素）
    if m['C'] < TH['C_pale']:
        d.append(('PALE', '皮肤 C*=%.1f < %.0f，色度不足/血色缺失（蜡白或石膏感）' % (m['C'], TH['C_pale'])))
    if m['C'] > TH['C_sat']:
        d.append(('SATURATED', '皮肤 C*=%.1f > %.0f，过饱和' % (m['C'], TH['C_sat'])))
    if m['a'] < TH['a_pale']:
        d.append(('BLOODLESS', '皮肤 a*=%.1f < %.0f，红通道缺失（无血色）' % (m['a'], TH['a_pale'])))
    if m['b'] > TH['b_warm']:
        d.append(('WARM_CAST', '皮肤 b*=%.1f > %.0f，暖色偏（结合场景光源判断，暖光室内属正常）'
                  % (m['b'], TH['b_warm'])))
    if m['b'] < TH['b_blue']:
        d.append(('BLUE_CAST', '皮肤 b*=%.1f < %.0f，冷色偏发青' % (m['b'], TH['b_blue'])))
    # 细节（参考值：FIND_EDGES 受构图/对比度影响，只能同构图/同分辨率横比，不作硬判据）
    if m['sharp'] < TH['sharp_soft']:
        d.append(('SMOOTHED', '锐度 %.1f < %.0f 偏低（参考值，仅同构图可比；磨皮还需人工确认）'
                  % (m['sharp'], TH['sharp_soft'])))
    return d


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    failed = 0
    for p in argv[1:]:
        if not os.path.exists(p):
            print('SKIP 不存在: %s' % p)
            continue
        m = measure(p)
        print('=' * 82)
        print(os.path.basename(p), ' %dx%d' % m['size'])
        if m['L'] is None:
            print('  肤色覆盖=%5.2f%%  面部框L*=%6.1f  高光裁切=%5.2f%%  光斑=%d  锐度=%5.2f  (肤色样本不足)'
                  % (m['cover'], m['L_roi'], m['clip'], m['dots'], m['sharp']))
        else:
            print('  肤色覆盖=%5.2f%%  面部框L*=%6.1f  皮肤L*=%6.1f  a*=%5.1f  b*=%6.1f  C*=%5.1f  裁切=%5.2f%%  光斑=%d  锐度=%5.2f'
                  % (m['cover'], m['L_roi'], m['L'], m['a'], m['b'], m['C'], m['clip'], m['dots'], m['sharp']))
        d = judge(m)
        if not d:
            print('  ✅ 通过')
            continue
        for code, msg in d:
            if code in FAIL:
                failed = 1
                print('  ❌ [%s] %s' % (code, msg))
            else:
                print('  ⚠️  [%s] %s' % (code, msg))
    return failed


if __name__ == '__main__':
    sys.exit(main(sys.argv))
