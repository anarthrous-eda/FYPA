# Adapted from FYTA fyta/viewer/scale_bar.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
"""The board view's scale bar: which round length to show at a zoom.

The bar is drawn by the viewer (``GLMeshViewer._draw_scale_bar``); this picks
its length. Lengths go 1, 2, 5 x 10^n in the shown unit, the longest that
fits in *max_px*, so the bar is between 40 % and 100 % of that.

Metric reads in mm, in µm below 0.1 mm and in m from 1000 mm. Imperial reads
in mil, and in inches from 1000 mil (1 in).
"""
from __future__ import annotations

import math

MAX_PX = 140.0
_MIL_MM = 0.0254


def _num(v: float) -> str:
    """A round 1, 2 or 5 x 10^n without float noise: 0.2, 50, 1000."""
    return f"{round(v, 9):g}"


def pick_length(mm_per_px: float, imperial: bool = False,
                max_px: float = MAX_PX) -> tuple[float, str] | None:
    """``(length in mm, label)`` for a bar no longer than *max_px* at
    *mm_per_px*, or None when the scale is not a usable number."""
    if not (mm_per_px > 0 and math.isfinite(mm_per_px)) or max_px <= 0:
        return None
    base_mm = _MIL_MM if imperial else 1.0
    most = max_px * mm_per_px / base_mm          # in the base unit (mil or mm)
    e = math.floor(math.log10(most))
    step = 10.0 ** e
    v = step
    for m in (5.0, 2.0, 1.0):
        if m * step <= most * (1 + 1e-9):
            v = m * step
            break
    length_mm = v * base_mm
    if imperial:
        label = f"{_num(v / 1000)} in" if v >= 1000 else f"{_num(v)} mil"
    elif v < 0.1:
        label = f"{_num(v * 1000)} µm"
    elif v >= 1000:
        label = f"{_num(v / 1000)} m"
    else:
        label = f"{_num(v)} mm"
    return length_mm, label
