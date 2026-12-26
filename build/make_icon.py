"""Generate assets/app.png and multi-size assets/app.ico using PySide6 QPainter."""
from __future__ import annotations

import os
import struct

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QLinearGradient, QPainter, QPen


def render_png_bytes(size: int) -> bytes:
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)

    pad = size * 0.06
    rect = QRectF(pad, pad, size - 2 * pad, size - 2 * pad)
    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0.0, QColor("#107C41"))   # Excel emerald
    grad.setColorAt(0.55, QColor("#0F6CBD"))  # Win11 Fluent blue
    grad.setColorAt(1.0, QColor("#004E8C"))
    p.setBrush(grad)
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(rect, size * 0.20, size * 0.20)

    # Subtle white table grid lines in upper half
    pen_w = max(1.2, size * 0.035)
    p.setPen(QPen(QColor(255, 255, 255, 210), pen_w))
    gx = size * 0.20
    gy = size * 0.20
    gw = size * 0.60
    gh = size * 0.34
    p.drawRoundedRect(QRectF(gx, gy, gw, gh), size * 0.04, size * 0.04)
    p.drawLine(int(gx), int(gy + gh * 0.5), int(gx + gw), int(gy + gh * 0.5))
    p.drawLine(int(gx + gw * 0.42), int(gy), int(gx + gw * 0.42), int(gy + gh))

    # Bold "SQL" label in lower half
    f = QFont("DejaVu Sans", max(6, int(size * 0.21)), QFont.Black)
    p.setFont(f)
    p.setPen(QColor("#FFFFFF"))
    p.drawText(QRectF(0, size * 0.53, size, size * 0.36), Qt.AlignCenter, "SQL")
    p.end()

    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data())


def build_ico(png_by_size: list[tuple[int, bytes]]) -> bytes:
    count = len(png_by_size)
    header = struct.pack("<HHH", 0, 1, count)
    entries = bytearray()
    payload = bytearray()
    offset = 6 + 16 * count
    for sz, data in png_by_size:
        w = 0 if sz >= 256 else sz
        entries += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(data), offset)
        payload += data
        offset += len(data)
    return header + bytes(entries) + bytes(payload)


def main() -> None:
    _app = QGuiApplication.instance() or QGuiApplication([])
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assets = os.path.join(root, "assets")
    os.makedirs(assets, exist_ok=True)

    png256 = render_png_bytes(256)
    with open(os.path.join(assets, "app.png"), "wb") as f:
        f.write(png256)

    sizes = [(s, render_png_bytes(s)) for s in (256, 64, 48, 32, 16)]
    with open(os.path.join(assets, "app.ico"), "wb") as f:
        f.write(build_ico(sizes))
    print("Generated assets/app.png and assets/app.ico")


if __name__ == "__main__":
    main()
