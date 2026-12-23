# Adapted from FYTA fyta/viewer/bench_style.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
"""Bench colours and line icons for the board, sidebar and result tabs."""

from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from fypa.viewer import theme


# Outlines on a 24-unit grid for the native tab, panel and viewport controls.
PATHS = {
    "focus_fan": "M21 2.8v18.4M17 5 3 12l14 7M3 12h14M2.5 12h1",
    "focus_parallel": "M21 2.8v18.4M3 5h14M3 12h14M3 19h14",
    "adjust_spacing": "M3 7h4m4 0h10M3 17h10m4 0h4M7 4v6h4V4zM13 14v6h4v-6z",
    "contours_off": "M2 2l20 20M8 3Q11 2 15 4T21 15M17 20Q14 23 8 20T3 10L5 5",
    "tag_off": "M2 2l20 20M9 4h4l9 9-3 3M15 20l-2 2L3 12V5",
    "contours": "M3 10Q6 0 15 4T20 17Q17 24 8 20T3 10ZM7 10Q8 5 14 8T16 16Q12 20 8 16T7 10ZM11 12a1 1 0 1 0 2 0a1 1 0 1 0-2 0",
    "board": "M3 4h18v16H3z M7 8h5v5H7z M16 8h1m-1 4h1M7 16h10",
    "check": "M4 5h16v16H4z M8 3h8v4H8z M8 13l3 3 5-6",
    "chip": "M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
    "stack": "m2 8 10-5 10 5-10 5z M2 12l10 5 10-5 M2 16l10 5 10-5",
    "air": "M2 8h11a3 3 0 1 0-3-3M2 12h17a2 2 0 1 0-2-2M3 16h10a3 3 0 1 1-3 3",
    "more": "M5 12h.1M12 12h.1M19 12h.1",
    "square": "M4 4h16v16H4z",
    "cube": "M3 7l9-5 9 5v10l-9 5-9-5z M3 7l9 5 9-5M12 12v10",
    "temp": "M9 14V5a3 3 0 1 1 6 0v9a5 5 0 1 1-6 0zM12 9v9m6-12h3m-3 4h2",
    "compare": "M3 4h7v16H3z M14 4h7v16h-7z",
    "swipe": "M1 5h9.5v14H1z M13.5 5H23v14h-9.5z M8 12H3.5L6 9.5M3.5 12 6 14.5M16 12h4.5L18 9.5M20.5 12 18 14.5",
    "swap": "M2.5 7h19l-5-5M21.5 17h-19l5 5",
    "tick": "M4 12l5 5L20 6",
    "chat": "M3 4h18v13H10l-6 4v-4H3z M7 9h10m-10 4h6",
    "tune": "M3 7h3m6 0h9M9 4a3 3 0 1 0 .01 0M3 17h9m6 0h3m-6-3a3 3 0 1 0 .01 0",
    "help": "M12 2a10 10 0 1 0 .01 0M9 9a3 3 0 1 1 4 3q-1 .5-1 2m0 3v.2",
    "fit": "M3 9V3h6m6 0h6v6M3 15v6h6m6 0h6v-6M8 9h8v6H8z",
    "flow": "M2 9C8 1 12 15 21 6M15 5l6 1-1 6M2 17C7 10 12 22 18 17",
    "power": "M14 2 4 14h7l-1 8 10-13h-7z",
    "air_temp": "M5 14V5a2.5 2.5 0 0 1 5 0v9a4.5 4.5 0 1 1-5 0zM7.5 10v8M14 8h4a2 2 0 1 0-2-2M14 12h6a2 2 0 1 1-2 2",
    "convection": "M2 21h20M6 17C10 11 2 10 6 4M12 17C16 11 8 10 12 4M18 17C22 11 14 10 18 4",
    "delta": "M2 20 12 3l10 17z",
    "relief_flat": "M2 8h20M2 16h20",
    "relief_layers": "M2 11C7 11 8 4 12 4S17 11 22 11M2 20C7 20 8 13 12 13S17 20 22 20",
    "relief_shared": "M2 16C8 16 8 3 12 3S16 16 22 16M2 21h20",
    "chip_hidden": (
        "M2 2l20 20M10 5h9v9M5 5v14h14M9 2v1m6-1v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-1 6h1"
    ),
    "table": "M3 4h18v16H3z M3 9h18M3 14h18M10 9v11",
    "pins": "M4 5h16v14H4zM8 9h.1m4 0h.1m4 0h.1M8 15h.1m4 0h.1m4 0h.1",
    "down": "M5 8.5 12 15.5 19 8.5",
    "right": "M8.5 5 15.5 12 8.5 19",
    "up": "M5 15.5 12 8.5 19 15.5",
    "offset_layers": "M2 9h14v12H2z M5 6h14v12 M8 3h14v12",
    "plated_board": "M10 4H4a2 2 0 0 0-2 2v12q0 2 2 2h14q2 0 2-2v-4 M6 9h.1 M6 15h1 M11 15h1 M17 2l1.7 3.3L22 7l-3.3 1.7L17 12l-1.7-3.3L12 7l3.3-1.7z",
    "lens": "M4 6h16v12H4z M7 9h10v6H7z M4 6l3 3m13-3-3 3M4 18l3-3m13 3-3-3",
    "plane": "M4 5h16v14H4z M8 9l8 6m0-6-8 6",
    "tag": "M3 4h10l9 9-9 9-10-10zM8 8a1 1 0 1 0 .01 0",
}

PATHS.update(
    {
        "layers": "M2 9h14v12H2z M5 6h14v12 M8 3h14v12",
        "real": "M10 4H4a2 2 0 0 0-2 2v12q0 2 2 2h14q2 0 2-2v-4 M6 9h.1 M6 15h1 M11 15h1 M17 2l1.7 3.3L22 7l-3.3 1.7L17 12l-1.7-3.3L12 7l3.3-1.7z",
        "iso": "M3 10Q6 0 15 4T20 17Q17 24 8 20T3 10ZM7 10Q8 5 14 8T16 16Q12 20 8 16T7 10ZM11 12a1 1 0 1 0 2 0a1 1 0 1 0-2 0",
        "eye": "M2 12Q12 -2 22 12Q12 26 2 12ZM9 12a3 3 0 1 0 6 0a3 3 0 1 0-6 0",
        "v": "M12 2a10 10 0 1 0 .01 0M8 7l4 10 4-10",
        "drop": "M2 5l5 14 5-14M18 4v15m-4-4 4 4 4-4",
        "density": "M3 5h16m-3-3 3 3-3 3M3 12h18m-3-3 3 3-3 3M3 19h16m-3-3 3 3-3 3",
        "pending": "M12 2a10 10 0 1 0 .01 0M7 12h.4m4.4 0h.4m4.4 0h.4",
        "via": "M3 6a6 3 0 1 0 12 0a6 3 0 1 0-12 0M3 6v12a6 3 0 0 0 12 0V6M20 3v17m-3-3 3 3 3-3",
        "arrows": "M2 17h4l10-10h6m-5-4 5 4-5 4",
        "barrel": "M4 6a8 3 0 1 0 16 0a8 3 0 1 0-16 0M4 6v12a8 3 0 0 0 16 0V6M4 12q8 6 16 0M4 15q8 6 16 0",
        "roi": "M3 5h18v14H3ZM8 12a4 4 0 1 0 8 0a4 4 0 1 0-8 0M12 6v3m0 6v3M6 12h3m6 0h3",
        "rails": "M2 6h15m-11 0 9 12h2M17 4h4v4h-4zM17 16h4v4h-4z",
        "topology": "M9 3h6v5H9zM3 16h6v5H3zM15 16h6v5h-6zM12 8v4m-6 4v-4h12v4",
        "source": "M5.75 2.5 1 11h9.5ZM18.25 21.5 13.5 13h9.5Z",
        "props": "M4 3h16v18H4zM8 8h8M8 12h3M8 16h8",
        "bridge": (
            "M4.5 14V9a3 3 0 0 1 3-3h9a3 3 0 0 1 3 3v5"
            "M7.5 17a3 3 0 1 0-6 0 3 3 0 1 0 6 0"
            "M22.5 17a3 3 0 1 0-6 0 3 3 0 1 0 6 0"
        ),
        "models": "M2 12h7m6 0h7M9 5v14m6-14v14M3 3h2m14 0h2M3 21h2m14 0h2",
        "nodes": "M2 8h20M12 8v13",
        "fixes": "M14 4a6 6 0 0 0-4 8l-7 7 2 2 7-7a6 6 0 0 0 8-7l-4 4-3-3 4-4z",
        "vias": "M3 6a9 3 0 1 0 18 0a9 3 0 1 0-18 0M3 6v12a9 3 0 0 0 18 0V6M9 6h6",
        "caps": "M2 12h7m6 0h7M9 5v14m6-14v14",
        "imp": "M3 3v18h18M6 10q5 15 8 2t7-3",
    }
)


@lru_cache(maxsize=96)
def icon(name, colour):
    width = 2.6 if name in ("up", "down", "right", "more") else 1.8
    if name == "swipe":
        width = 1.45
    content = (
        f'<path fill="none" stroke="{colour}" stroke-width="{width}" stroke-linecap="round" '
        f'stroke-linejoin="round" d="{PATHS[name]}"/>'
    )
    if name == "nodes":
        content += f'<circle cx="12" cy="8" r="4" fill="{colour}"/>'
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{content}</svg>'
    pix = QPixmap(72, 72)
    pix.fill(Qt.GlobalColor.transparent)
    with QPainter(pix) as p:
        QSvgRenderer(svg.encode()).render(p)
    pix.setDevicePixelRatio(2)
    return QIcon(pix)


@lru_cache(maxsize=16)
def swatch(colour):
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><path fill="{colour}" d="M0 11L5 4H16L11 11Z"/><path fill="{colour}" fill-opacity=".6" d="M0 12H11L16 5V7L11 14H0Z"/></svg>'
    pix = QPixmap(42, 42)
    pix.fill(Qt.GlobalColor.transparent)
    with QPainter(pix) as p:
        QSvgRenderer(svg.encode()).render(p)
    pix.setDevicePixelRatio(3)
    return pix


TAB_ICONS = {
    "Board": "board",
    "Topology": "topology",
    "Sources & Sinks": "source",
    "Properties": "props",
    "Bridges": "bridge",
    "Cap Models": "models",
    "Nodes": "nodes",
    "Vias": "vias",
    "Fixes": "fixes",
    "Capacitors": "caps",
    "Impedance": "imp",
    "Scenarios": "compare",
    "Messages": "chat",
    "Settings": "tune",
    "Help": "help",
}
MODE_ICONS = {
    "Copper": "board",
    "Voltage": "v",
    "Voltage Drop": "drop",
    "Current Density": "density",
    "Power Density": "power",
    "Via Current": "via",
    "Copper ROI": "roi",
    "Temperature": "temp",
}


def tab_icon(text):
    title = text.replace("&&", "&")
    key = next((glyph for label, glyph in TAB_ICONS.items() if title.startswith(label)), None)
    return icon(key, theme._T()["accent"]) if key else QIcon()
