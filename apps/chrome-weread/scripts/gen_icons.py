"""Generate the extension icons (stdlib only — no PIL dependency).

Draws a simple open-book glyph (two pages + a spine gutter) on a teal square
and writes valid PNGs at 16/48/128 px. Run: `.venv/bin/python scripts/gen_icons.py`.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parents[1] / "icons"

TEAL = (11, 114, 133)          # #0B7285 background
PAGE = (246, 248, 250)         # #F6F8FA pages
SPINE = (11, 114, 133)         # gutter shows background

SIZES = {16: 16, 48: 48, 128: 128}


def _png(width: int, height: int, pixels: list[list[tuple[int, int, int, int]]]) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    raw = b"".join(
        b"\x00" + b"".join(
            struct.pack("4B", *px) for px in row
        )
        for row in pixels
    )
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def _in_rounded(x: float, y: float, x0: float, y0: float, x1: float, y1: float, r: float) -> bool:
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    # Round the four corners.
    cx = x0 + r if x < x0 + r else x1 - r if x > x1 - r else None
    cy = y0 + r if y < y0 + r else y1 - r if y > y1 - r else None
    if cx is not None and cy is not None:
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r
    return True


def _draw(size: int) -> list[list[tuple[int, int, int, int]]]:
    grid: list[list[tuple[int, int, int, int]]] = []
    for py in range(size):
        row: list[tuple[int, int, int, int]] = []
        for px in range(size):
            # Normalized coordinates in a 0..100 space.
            x = (px + 0.5) / size * 100
            y = (py + 0.5) / size * 100
            color = TEAL
            # Open book: left page, spine gutter, right page.
            if _in_rounded(x, y, 20, 22, 46, 80, 4):
                color = PAGE
            if _in_rounded(x, y, 54, 22, 80, 80, 4):
                color = PAGE
            if x >= 46 and x <= 54 and y >= 22 and y <= 80:
                color = SPINE  # gutter
            # Bookmark tab on the left page top.
            if _in_rounded(x, y, 38, 12, 46, 34, 2):
                color = (214, 36, 47)  # #D6242F
            row.append((color[0], color[1], color[2], 255))
        grid.append(row)
    return grid


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for size in (16, 48, 128):
        grid = _draw(size)
        (OUT_DIR / f"icon{size}.png").write_bytes(_png(size, size, grid))
        print(f"wrote icon{size}.png")


if __name__ == "__main__":
    main()
