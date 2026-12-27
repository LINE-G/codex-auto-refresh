# -*- coding: utf-8 -*-
"""由头像图 avatar_src.png 生成应用图标 icon.ico / icon.png（纯标准库，无第三方依赖）。

换头像：把新图片裁成正方形存为 avatar_src.png（建议 640×640 或更大），
       然后运行  python make_icon.py  即重新生成 icon.ico / icon.png。
想让快捷方式/桌面图标立刻更新：再运行一次  python make_shortcut.py。
"""
import math
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "avatar_src.png"
SIZES = [16, 24, 32, 48, 64, 128, 256]
CORNER_RADIUS_RATIO = 0.22   # 圆角占边长比例，0 = 直角，0.5 = 圆形


def read_png(path):
    """读取 8-bit 非隔行 PNG，返回 (w, h, RGBA bytes)。支持灰度/RGB/RGBA。"""
    d = Path(path).read_bytes()
    assert d[:8] == b"\x89PNG\r\n\x1a\n", "不是 PNG 文件"
    pos = 8
    idat = bytearray()
    w = h = bd = ct = inter = None
    while pos < len(d):
        ln = struct.unpack(">I", d[pos:pos + 4])[0]
        tag = d[pos + 4:pos + 8]
        data = d[pos + 8:pos + 8 + ln]
        if tag == b"IHDR":
            w, h, bd, ct, _c, _f, inter = struct.unpack(">IIBBBBB", data)
        elif tag == b"IDAT":
            idat += data
        elif tag == b"IEND":
            break
        pos += 12 + ln
    assert bd == 8 and inter == 0, "只支持 8-bit 非隔行 PNG"
    nch = {0: 1, 2: 3, 4: 2, 6: 4}.get(ct)
    assert nch, "不支持的 PNG 颜色类型: %s" % ct
    raw = zlib.decompress(bytes(idat))
    stride = w * nch
    out = bytearray(h * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        ft = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        if ft == 1:
            for i in range(nch, stride):
                line[i] = (line[i] + line[i - nch]) & 255
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(stride):
                a = line[i - nch] if i >= nch else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a = line[i - nch] if i >= nch else 0
                b = prev[i]
                c = prev[i - nch] if i >= nch else 0
                pa = abs(b - c)
                pb = abs(a - c)
                pc = abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        out[y * stride:(y + 1) * stride] = line
        prev = line
    if ct == 6:
        return w, h, bytes(out)
    rgba = bytearray(w * h * 4)
    if ct == 2:
        for i in range(w * h):
            rgba[i * 4:i * 4 + 4] = bytes((out[i * 3], out[i * 3 + 1], out[i * 3 + 2], 255))
    elif ct == 0:
        for i in range(w * h):
            v = out[i]
            rgba[i * 4:i * 4 + 4] = bytes((v, v, v, 255))
    else:  # 灰度 + alpha
        for i in range(w * h):
            v = out[i * 2]
            rgba[i * 4:i * 4 + 4] = bytes((v, v, v, out[i * 2 + 1]))
    return w, h, bytes(rgba)


def resize_rgba(sw, sh, src, dw, dh):
    """区域平均（面积）缩放，带 alpha 预乘，缩小时质量好。"""
    out = bytearray(dw * dh * 4)
    sx = sw / dw
    sy = sh / dh
    for dy in range(dh):
        y0 = dy * sy
        y1 = (dy + 1) * sy
        iy0 = int(y0)
        iy1 = min(sh - 1, int(y1 - 1e-9))
        for dx in range(dw):
            x0 = dx * sx
            x1 = (dx + 1) * sx
            ix0 = int(x0)
            ix1 = min(sw - 1, int(x1 - 1e-9))
            r = g = b = a = wt = 0.0
            for yy in range(iy0, iy1 + 1):
                wy = min(y1, yy + 1) - max(y0, yy)
                if wy <= 0:
                    continue
                base = yy * sw * 4
                for xx in range(ix0, ix1 + 1):
                    wx = min(x1, xx + 1) - max(x0, xx)
                    if wx <= 0:
                        continue
                    w = wx * wy
                    o = base + xx * 4
                    al = src[o + 3] / 255.0
                    r += src[o] * al * w
                    g += src[o + 1] * al * w
                    b += src[o + 2] * al * w
                    a += src[o + 3] * w
                    wt += w
            o = (dy * dw + dx) * 4
            af = a / wt / 255.0 if wt else 0.0
            if af <= 0:
                out[o:o + 4] = b"\x00\x00\x00\x00"
            else:
                out[o] = min(255, int(r / (wt * af) + 0.5))
                out[o + 1] = min(255, int(g / (wt * af) + 0.5))
                out[o + 2] = min(255, int(b / (wt * af) + 0.5))
                out[o + 3] = min(255, int(a / wt + 0.5))
    return bytes(out)


def _rounded_rect_sdf(x, y, cx, cy, hw, r):
    qx = abs(x - cx) - (hw - r)
    qy = abs(y - cy) - (hw - r)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def apply_round_corners(w, h, rgba, ratio=CORNER_RADIUS_RATIO):
    """把方形图标四角裁成圆角（抗锯齿）。"""
    if ratio <= 0:
        return rgba
    rad = min(w, h) * ratio
    cx, cy, hw = w / 2.0, h / 2.0, min(w, h) / 2.0
    out = bytearray(rgba)
    for y in range(h):
        for x in range(w):
            d = _rounded_rect_sdf(x + 0.5, y + 0.5, cx, cy, hw, rad)
            if d > 0.5:
                out[(y * w + x) * 4 + 3] = 0
            elif d > -0.5:
                cov = 0.5 - d
                o = (y * w + x) * 4 + 3
                out[o] = int(out[o] * max(0.0, min(1.0, cov)) + 0.5)
    return bytes(out)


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
    """images: [(size, png_bytes), ...] -> ICO（内嵌 PNG）"""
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
    if not SRC.exists():
        raise SystemExit("缺少头像源图：%s（请放一张正方形 PNG 命名为 avatar_src.png）" % SRC)
    sw, sh, rgba = read_png(SRC)
    if sw != sh:
        # 非正方形就取中间的正方形
        side = min(sw, sh)
        ox, oy = (sw - side) // 2, (sh - side) // 2
        crop = bytearray(side * side * 4)
        for y in range(side):
            row = rgba[((oy + y) * sw + ox) * 4:((oy + y) * sw + ox + side) * 4]
            crop[y * side * 4:(y + 1) * side * 4] = row
        sw = sh = side
        rgba = bytes(crop)
    images = []
    for s in SIZES:
        small = resize_rgba(sw, sh, rgba, s, s)
        small = apply_round_corners(s, s, small)
        images.append((s, png_bytes(s, s, small)))
    (ROOT / "icon.ico").write_bytes(ico_bytes(images))
    (ROOT / "icon.png").write_bytes(images[-1][1])
    print("icon.ico / icon.png 已由 avatar_src.png 生成：", ", ".join("%dpx" % s for s in SIZES))


if __name__ == "__main__":
    main()
