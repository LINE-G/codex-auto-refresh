# -*- coding: utf-8 -*-
"""生成应用图标 icon.ico / icon.png（纯标准库，无第三方依赖）。

想换图标：改下面的配色或形状参数，然后运行  python make_icon.py
"""
import math
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 配色（靛蓝渐变 + 白色播放键）
C_TOP = (108, 116, 250)     # #6c74fa
C_BOT = (63, 56, 202)       # #3f38ca
C_GLOW = (139, 146, 255)    # 左上高光


def _lerp(a, b, t):
    return a + (b - a) * t


def _clamp(v, lo=0.0, hi=255.0):
    return lo if v < lo else hi if v > hi else v


def _rounded_rect_sdf(x, y, cx, cy, hw, hh, r):
    """圆角矩形有符号距离（<0 在内部）"""
    dx = abs(x - cx) - (hw - r)
    dy = abs(y - cy) - (hh - r)
    ax, ay = max(dx, 0.0), max(dy, 0.0)
    return math.hypot(ax, ay) + min(max(dx, dy), 0.0) - r


def _triangle_sdf(px, py, pts):
    """三角形有符号距离（近似：内部为负）"""
    # 通过三条边的半平面距离取最大值（适用于凸三角形）
    n = len(pts)
    # 保证顶点按顺时针/逆时针一致；用重心方向修正
    cx = sum(p[0] for p in pts) / n
    cy = sum(p[1] for p in pts) / n
    dmin = None
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        ex, ey = x2 - x1, y2 - y1
        ln = math.hypot(ex, ey) or 1.0
        # 指向内部的法线
        nx, ny = -ey / ln, ex / ln
        if nx * (cx - x1) + ny * (cy - y1) < 0:
            nx, ny = -nx, -ny
        d = (px - x1) * nx + (py - y1) * ny
        dmin = d if dmin is None else min(dmin, d)
    return -dmin  # 法线朝内，取负后：<0 在内部（凸多边形，取各边最小深度）


def render(size, ss=4):
    """渲染 size×size 的 RGBA 像素字节（行优先）。"""
    S = size
    ss = ss if size <= 128 else 3
    W = S * ss
    # 归一化坐标：0..1
    cx = cy = 0.5
    hw = hh = 0.5
    r = 0.235
    # 播放键三角形（微圆角由多顶点近似）
    tri = [(0.395, 0.285), (0.395, 0.715), (0.735, 0.5)]
    # 顶点圆角化：在三边上插值出圆滑的六点
    tri_r = _round_poly(tri, 0.06)

    out = bytearray(S * S * 4)
    for j in range(S):
        for i in range(S):
            # 超采样累加
            ar = ag = ab = aa = 0.0
            for sj in range(ss):
                for si in range(ss):
                    x = (i + (si + 0.5) / ss) / S
                    y = (j + (sj + 0.5) / ss) / S
                    # 背景圆角矩形
                    d = _rounded_rect_sdf(x, y, cx, cy, hw, hh, r)
                    # 边缘抗锯齿：d 用一个超采样像素的宽度过渡
                    cov = 1.0 if d <= 0 else 0.0
                    if cov <= 0:
                        continue
                    # 渐变（左上 -> 右下）
                    t = min(1.0, max(0.0, (x * 0.55 + y * 0.75)))
                    cr = _lerp(C_TOP[0], C_BOT[0], t)
                    cg = _lerp(C_TOP[1], C_BOT[1], t)
                    cb = _lerp(C_TOP[2], C_BOT[2], t)
                    # 左上柔光
                    glow = max(0.0, 1.0 - math.hypot(x - 0.18, y - 0.12) / 0.55)
                    cr = _lerp(cr, C_GLOW[0], glow * 0.45)
                    cg = _lerp(cg, C_GLOW[1], glow * 0.45)
                    cb = _lerp(cb, C_GLOW[2], glow * 0.45)
                    # 底部压暗一点，显得立体
                    shade = 1.0 - 0.16 * max(0.0, (x * 0.35 + y - 0.55)) / 0.45
                    cr, cg, cb = cr * shade, cg * shade, cb * shade
                    # 白色播放键
                    dt = _triangle_sdf(x, y, tri_r)
                    if dt < 0:
                        k = 1.0  # 实心
                        # 轻微阴影边
                        cr = _lerp(cr, 255.0, k)
                        cg = _lerp(cg, 255.0, k)
                        cb = _lerp(cb, 255.0, k)
                    ar += cr
                    ag += cg
                    ab += cb
                    aa += 255.0
            n = ss * ss
            o = (j * S + i) * 4
            if aa <= 0:
                out[o:o + 4] = b"\x00\x00\x00\x00"
            else:
                # 颜色按“覆盖到的像素”平均；alpha = 覆盖率
                vis = aa / 255.0
                cov = vis / n
                r_ = _clamp(ar / vis)
                g_ = _clamp(ag / vis)
                b_ = _clamp(ab / vis)
                a_ = _clamp(cov * 255.0)
                out[o:o + 4] = bytes((int(r_), int(g_), int(b_), int(a_)))
    return bytes(out)


def _round_poly(pts, rad):
    """给凸多边形每个顶点做圆角近似（用切点+二次贝塞尔采样替换顶点）。"""
    n = len(pts)
    res = []
    for i in range(n):
        p0 = pts[(i - 1) % n]
        p1 = pts[i]
        p2 = pts[(i + 1) % n]
        v1 = (p0[0] - p1[0], p0[1] - p1[1])
        v2 = (p2[0] - p1[0], p2[1] - p1[1])
        l1 = math.hypot(*v1) or 1.0
        l2 = math.hypot(*v2) or 1.0
        d = min(rad, l1 * 0.45, l2 * 0.45)
        a = (p1[0] + v1[0] / l1 * d, p1[1] + v1[1] / l1 * d)
        b = (p1[0] + v2[0] / l2 * d, p1[1] + v2[1] / l2 * d)
        for k in range(5):
            t = k / 4.0
            x = (1 - t) ** 2 * a[0] + 2 * (1 - t) * t * p1[0] + t ** 2 * b[0]
            y = (1 - t) ** 2 * a[1] + 2 * (1 - t) * t * p1[1] + t ** 2 * b[1]
            res.append((x, y))
    return res


def png_bytes(w, h, rgba):
    raw = bytearray()
    stride = w * 4
    for y in range(h):
        raw.append(0)
        raw += rgba[y * stride:(y + 1) * stride]

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        c += struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        return c

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def ico_bytes(images):
    """images: [(size, png_bytes), ...]"""
    n = len(images)
    header = struct.pack("<HHH", 0, 1, n)
    entries = b""
    data = b""
    offset = 6 + 16 * n
    for size, png in images:
        w = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(png), offset)
        data += png
        offset += len(png)
    return header + entries + data


def main():
    sizes = [16, 24, 32, 48, 64, 128, 256]
    images = []
    for s in sizes:
        rgba = render(s)
        images.append((s, png_bytes(s, s, rgba)))
    (ROOT / "icon.ico").write_bytes(ico_bytes(images))
    (ROOT / "icon.png").write_bytes(images[-1][1])
    print("icon.ico / icon.png 已生成：", ", ".join("%dpx" % s for s in sizes))


if __name__ == "__main__":
    main()
