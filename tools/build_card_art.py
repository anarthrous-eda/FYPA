"""Draw the launcher's mode-card pictures: ``assets/{mark,hero}_{dc,ac}.svg``
to a PNG beside each.

Qt takes about 0.25 s to draw the four SVGs, on every start, so FYPA shows the
PNGs. Run this on Windows after changing one of the SVGs:

    uv run python tools/build_card_art.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from fypa.viewer import product_mode  # noqa: E402


def main() -> None:
    _app = QApplication.instance() or QApplication([])
    # The pictures have words in Segoe UI, and Qt's offscreen platform has no
    # fonts: it would draw boxes.
    if QGuiApplication.platformName() != "windows":
        sys.exit("Run this on Windows, without QT_QPA_PLATFORM set.")
    for name, width in product_mode.CARD_ART_WIDTHS.items():
        source = product_mode.ASSETS / name
        target = source.with_suffix(".png")
        image = product_mode.draw_svg(source, width * product_mode.CARD_ART_SCALE)
        if image is None:
            sys.exit(f"Couldn't draw {source}.")
        # Lets a test tell when the SVG has changed since.
        image.setText(product_mode.CARD_ART_HASH_KEY,
                      product_mode.card_art_hash(source))
        if not image.save(str(target)):
            sys.exit(f"Couldn't write {target}.")
        print(target.name, f"{image.width()} x {image.height()}")


if __name__ == "__main__":
    main()
