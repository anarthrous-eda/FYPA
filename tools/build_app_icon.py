"""Build ``assets/icon.ico`` (the window and taskbar icon) from ``assets/icon.svg``
with Qt, for machines without Inkscape.

    uv run python tools/build_app_icon.py

``assets/icon.svg`` is the PA tile (style D3, chosen on 4 Dec 2026): it uses no
clip paths, so Qt's SVG renderer draws it exactly, unlike the fang logo that
``tools/build_icon_ico.py`` renders with Inkscape. The app uses this one .ico
for the taskbar, the title bar, dialogs and the .exe. ``build_icon_ico.py``
still builds the launcher PNGs. Each size is
drawn at that size, not scaled down from a large one, so small icons stay crisp.
"""
from __future__ import annotations

import io
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def _icon_png(size: int) -> bytes:
    """``assets/icon.svg`` on a transparent *size* x *size* image, as PNG bytes."""
    from PySide6.QtCore import QBuffer, QIODevice, QRectF, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    r = QSvgRenderer(str(ROOT / "assets" / "icon.svg"))
    img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    r.render(p, QRectF(0, 0, size, size))
    p.end()
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    # The stubs type format as bytes, but PySide6 rejects bytes at run time
    # and wants a str.
    img.save(buf, "PNG")  # ty: ignore[no-matching-overload]
    return bytes(buf.data().data())


def main() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PIL import Image
    from PySide6.QtGui import QGuiApplication

    _app = QGuiApplication.instance() or QGuiApplication([])
    frames = [Image.open(io.BytesIO(_icon_png(s))).convert("RGBA") for s in ICON_SIZES]
    out = ROOT / "assets" / "icon.ico"
    frames[-1].save(out, sizes=[(s, s) for s in ICON_SIZES], append_images=frames[:-1])
    print("wrote", out)


if __name__ == "__main__":
    main()
