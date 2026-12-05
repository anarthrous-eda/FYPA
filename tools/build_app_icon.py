"""Build ``assets/icon.ico`` (the window and taskbar icon) from ``assets/icon.svg``
with Qt, for machines without Inkscape.

    uv run python tools/build_app_icon.py

``assets/icon.svg`` is the PA tile (style D3, chosen on 4 Dec 2026): it uses no
clip paths, so Qt's SVG renderer draws it exactly, unlike the fang logo that
``tools/build_icon_ico.py`` renders with Inkscape. The app uses this one .ico
for the taskbar, the title bar, dialogs and the .exe. ``build_icon_ico.py``
still builds the launcher PNGs. Each size is
drawn at that size, not scaled down from a large one, so small icons stay crisp. The smallest sizes (``BOLD_SIZES``, the
title bar's icon) draw the letters bolder, their outer edges unmoved, and at
every size each letter is nudged under half a pixel so it sits evenly on the
pixel grid (see ``_snap_letters``).
"""
from __future__ import annotations

import io
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)

#: Sizes drawn with ``BOLD_WEIGHT`` letter strokes instead of the SVG's 46
#: (chosen 5 Dec 2026, as FYTA: the title bar icon was too thin; taskbar
#: sizes unchanged).
BOLD_SIZES = (16, 20)
BOLD_WEIGHT = 62
_R = 30  # the letters' corner radius, path units


def _p_path(h: float) -> str:
    """The P with its strokes' centre lines *h* in from its outer edges."""
    return (f"M{h:g},230 V{h:g} H{190 - h - _R:g} Q{190 - h:g},{h:g} {190 - h:g},{h + _R:g} "
            f"V{140 - _R:g} Q{190 - h:g},140 {190 - h - _R:g},140 H{h:g}")


def _a_path(h: float) -> str:
    """The A with its strokes' centre lines *h* in from its outer edges."""
    return (f"M{h:g},230 V{h + _R:g} Q{h:g},{h:g} {h + _R:g},{h:g} H{190 - h - _R:g} "
            f"Q{190 - h:g},{h:g} {190 - h:g},{h + _R:g} V230 M{h:g},140 H{190 - h:g}")


#: (path at the SVG's weight, path for a half-width, axis of symmetry): the
#: axis is the middle of the letter's outline, in path units.
_LETTERS = ((_p_path(23), _p_path, 95.0), (_a_path(23), _a_path, 95.0))
_LETTER_G = re.compile(r'<g transform="translate\(([-\d.]+) ([-\d.]+)\) scale\(([\d.]+)\)">')


def _bold_svg(svg: str, w: float) -> str:
    """*svg* with the letters stroked *w* wide instead of 46, each path moved
    inward by the extra half-width so the letters keep their outer size."""
    for path, draw, _axis in _LETTERS:
        if f'd="{path}"' not in svg:
            raise SystemExit("assets/icon.svg letter paths changed: update _LETTERS")
        svg = svg.replace(f'd="{path}"', f'd="{draw(w / 2)}"')
    return svg.replace('stroke-width="46"', f'stroke-width="{w:g}"')


#: Sizes drawn with the tile filling the whole square (its outline's outer
#: edge, 8 units in, on the image edge) instead of the SVG's margin, so the
#: taskbar icon is as big as its neighbours' (chosen 5 Dec 2026, as FYTA).
#: The taskbar scales these down; the title bar's 16-24 px keep the margin.
FILL_SIZES = tuple(s for s in ICON_SIZES if s >= 32)
_TILE_EDGE = 8.0


def _view(size: int) -> tuple[float, float]:
    """(pixels per SVG unit, SVG unit at the image's left/top edge)."""
    if size in FILL_SIZES:
        return size / (256.0 - 2 * _TILE_EDGE), _TILE_EDGE
    return size / 256.0, 0.0


def _snap_letters(svg: str, size: int) -> str:
    """*svg* with each letter moved sideways (under half a pixel) so that,
    drawn at *size* px, the middle of its outline lands on a whole or half
    pixel: both sides then render alike, and a small A does not look like an
    R from one leg being sharper than the other."""
    groups = list(_LETTER_G.finditer(svg))
    if len(groups) != len(_LETTERS):
        raise SystemExit("assets/icon.svg letter groups changed: update _snap_letters")
    px, edge = _view(size)
    for m, (_path, _draw, axis) in reversed(list(zip(groups, _LETTERS))):
        x, y, sc = (float(v) for v in m.groups())
        centre = (x + axis * sc - edge) * px
        x += (round(centre * 2) / 2 - centre) / px
        svg = (svg[:m.start()] + f'<g transform="translate({x:.4f} {y}) scale({sc})">'
               + svg[m.end():])
    return svg


def _icon_svg(size: int) -> bytes:
    """``assets/icon.svg`` as drawn at *size* px: bolder at ``BOLD_SIZES``,
    its letters on the pixel grid."""
    svg = (ROOT / "assets" / "icon.svg").read_text(encoding="utf-8")
    if size in BOLD_SIZES:
        svg = _bold_svg(svg, BOLD_WEIGHT)
    return _snap_letters(svg, size).encode("utf-8")


def _icon_png(size: int) -> bytes:
    """``assets/icon.svg`` on a transparent *size* x *size* image, as PNG bytes."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    r = QSvgRenderer(QByteArray(_icon_svg(size)))
    img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    px, edge = _view(size)
    r.render(p, QRectF(-edge * px, -edge * px, 256 * px, 256 * px))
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
