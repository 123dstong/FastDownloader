"""生成应用图标 build/icon.ico（纯标准库绘制 PNG，再用 Pillow 转 ico；若无 Pillow 则跳过）。"""
import struct
import sys
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUILD = HERE / "build"
BUILD.mkdir(exist_ok=True)
# build.py 只清理 build/work，icon.ico 会保留；这里再保险重建一次


def make_png(size: int) -> bytes:
    """画一个蓝色圆角方形 + 白色下载箭头。"""
    bg = (43, 140, 240)      # FastDownloader 蓝
    fg = (255, 255, 255)
    rows = []
    r = size * 0.18          # 圆角半径
    for y in range(size):
        row = bytearray([0])  # filter type 0
        for x in range(size):
            # 圆角矩形判定
            dx = min(x, size - 1 - x)
            dy = min(y, size - 1 - y)
            inside = True
            if dx < r and dy < r:
                inside = (r - dx) ** 2 + (r - dy) ** 2 <= r * r
            if not inside:
                row += bytes((0, 0, 0, 0))
                continue
            # 箭头：竖杆 + 三角头
            cx = size / 2
            shaft_w = size * 0.14
            top = size * 0.24
            shaft_bot = size * 0.55
            tri_top = size * 0.55
            tri_bot = size * 0.76
            tri_half = size * 0.26
            on = False
            if abs(x - cx) <= shaft_w / 2 and top <= y <= shaft_bot:
                on = True
            elif tri_top <= y <= tri_bot:
                t = (y - tri_top) / (tri_bot - tri_top)
                on = abs(x - cx) <= tri_half * (1 - t)
            if on:
                row += bytes((*fg, 255))
            else:
                row += bytes((*bg, 255))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def main() -> int:
    sizes = (16, 32, 48, 64, 128, 256)
    pngs = {s: make_png(s) for s in sizes}

    # 首选 Pillow 生成真正的多尺寸 ico
    try:
        from PIL import Image
        import io

        imgs = [Image.open(io.BytesIO(pngs[s])).convert("RGBA") for s in sizes]
        ico_path = BUILD / "icon.ico"
        imgs[-1].save(ico_path, format="ICO",
                      sizes=[(s, s) for s in sizes])
        print(f"[OK] icon.ico (Pillow): {ico_path}")
        return 0
    except ImportError:
        pass

    # 退化方案：手写 ICO 容器（PNG 压缩格式，Windows Vista+ 支持）
    entries = []
    offset = 6 + 16 * len(sizes)
    data = b""
    for s in sizes:
        p = pngs[s]
        entries.append(struct.pack("<BBBBHHII", s if s < 256 else 0,
                                   s if s < 256 else 0, 0, 0, 1, 32,
                                   len(p), offset))
        data += p
        offset += len(p)
    header = struct.pack("<HHH", 0, 1, len(sizes))
    ico = header + b"".join(entries) + data
    ico_path = BUILD / "icon.ico"
    ico_path.write_bytes(ico)
    print(f"[OK] icon.ico (built-in): {ico_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
