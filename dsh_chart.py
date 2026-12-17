#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""折线图像素分析：比较橙色/蓝色曲线在指定整数 x 上的高低。

用法：
    python3 dsh_chart.py <图片路径> [起始x=1] [结束x=10]

输出一行：`2, 6`（橙色严格高于蓝色的整数 x）；无法可靠解析时退出码 2。
用于 OCR 只能读出坐标、多模态模型容易看漏交叉点时的客观像素校验。
"""
import re
import sys

sys.path.insert(0, "/tmp/dsh_bench_libs")

try:
    import numpy as np
    from PIL import Image
except Exception as exc:                                           # noqa: BLE001
    print("CHARTERR missing PIL/numpy: %s" % exc, file=sys.stderr)
    sys.exit(2)


def _clusters(xs, gap=2):
    out = []
    for x in xs:
        if not out or x > out[-1][-1] + gap:
            out.append([x])
        else:
            out[-1].append(x)
    return [sum(g) / float(len(g)) for g in out]


def _find_frame(gray):
    h, w = gray.shape
    row_frac = (gray < 170).mean(axis=1)
    cand = [i for i, f in enumerate(row_frac) if f > 0.45]
    if len(cand) < 2:
        cand = [i for i, f in enumerate(row_frac) if f > 0.30]
    if len(cand) < 2:
        return None
    top, bottom = cand[0], cand[-1]
    if bottom - top < 30:
        return None
    col_frac = (gray[top:bottom + 1] < 170).mean(axis=0)
    cols = [i for i, f in enumerate(col_frac) if f > 0.45]
    if len(cols) >= 2:
        left, right = cols[0], cols[-1]
    else:
        left, right = 0, w - 1
    if right - left < w * 0.4:
        return None
    return left, right, top, bottom


def _ocr_items(path):
    try:
        from rapidocr_onnxruntime import RapidOCR
        engine = RapidOCR()
        result, _ = engine(path)
    except Exception:                                              # noqa: BLE001
        return []
    out = []
    for item in result or []:
        box, text, score = item[0], (item[1] or "").strip(), item[2]
        if not text:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        out.append({"text": text, "cx": (min(xs) + max(xs)) / 2.0,
                    "cy": (min(ys) + max(ys)) / 2.0,
                    "left": min(xs), "right": max(xs)})
    return out


def _tick_pairs(path, gray, left, right, bottom):
    h, w = gray.shape
    # 1) 检测 x 轴刻度线：底边框下方 1~6 行里的暗色竖线
    cols = []
    for y in range(bottom + 1, min(h, bottom + 7)):
        cols.extend(int(x) for x in np.where(gray[y] < 165)[0])
    ticks = [c for c in _clusters(sorted(set(cols))) if left - 10 <= c <= right + 10]
    if len(ticks) < 2:
        return None
    # 2) OCR 最近的数字刻度标签，把数字与刻度像素配对
    labels = []
    for it in _ocr_items(path):
        txt = it["text"].replace(",", "").strip()
        if not re.match(r"^-?\d+(?:\.\d+)?$", txt):
            continue
        if bottom + 1 <= it["cy"] <= bottom + 45:
            labels.append((float(txt), it["cx"]))
    pairs = []
    for val, cx in labels:
        near = min(ticks, key=lambda t: abs(t - cx))
        if abs(near - cx) <= 14:
            if all(abs(v - val) > 1e-6 for v, _ in pairs):
                pairs.append((val, near))
    pairs.sort()
    if len(pairs) < 2:
        return None
    vals = np.array([p[0] for p in pairs])
    pix = np.array([p[1] for p in pairs])
    k, b = np.polyfit(vals, pix, 1)
    if k <= 0:
        return None
    resid = np.abs(k * vals + b - pix).max()
    if resid > 5:
        return None
    return float(k), float(b)


def analyze(path, x_lo=1, x_hi=10):
    try:
        arr = np.asarray(Image.open(path).convert("RGB"), dtype=np.int16)
    except Exception:                                              # noqa: BLE001
        return None
    h, w, _ = arr.shape
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    gray = (r + g + b) / 3.0
    frame = _find_frame(gray)
    if not frame:
        return None
    left, right, top, bottom = frame
    mapping = _tick_pairs(path, gray, left, right, bottom)
    if not mapping:
        return None
    k, c = mapping
    orange = (r > 170) & (g > 55) & (g < 205) & (b < 125) & (r - b > 70) & (r - g > 45)
    blue = (b > 105) & (b - r > 45) & (g > 55) & (g < 195) & (r < 135)
    # 图例一般在右下角，排除该区域避免把图例线段当作曲线
    legend_x0 = int(right - 0.30 * (right - left))
    legend_y0 = int(bottom - 0.28 * (bottom - top))
    orange[legend_y0:, legend_x0:] = False
    blue[legend_y0:, legend_x0:] = False
    found = []
    for xv in range(int(x_lo), int(x_hi) + 1):
        px = int(round(k * xv + c))
        if px <= left or px >= right:
            continue
        x0, x1 = max(left + 1, px - 2), min(right, px + 3)
        ys_o = np.where(orange[top + 1:bottom, x0:x1].any(axis=1))[0] + top + 1
        ys_b = np.where(blue[top + 1:bottom, x0:x1].any(axis=1))[0] + top + 1
        if len(ys_o) == 0 or len(ys_b) == 0:
            continue
        yo = float(np.median(ys_o))
        yb = float(np.median(ys_b))
        if yo < yb - 1.5:
            found.append(xv)
    return found


def main(argv):
    if not argv:
        print("用法: python3 dsh_chart.py <图片> [xlo] [xhi]", file=sys.stderr)
        return 2
    path = argv[0]
    x_lo = int(argv[1]) if len(argv) > 1 and re.match(r"^-?\d+$", argv[1]) else 1
    x_hi = int(argv[2]) if len(argv) > 2 and re.match(r"^-?\d+$", argv[2]) else 10
    if x_hi - x_lo > 100:
        return 2
    ans = analyze(path, x_lo, x_hi)
    if ans is None:
        return 2
    print(", ".join(str(v) for v in ans))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))