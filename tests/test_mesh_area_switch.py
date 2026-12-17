"""Regression: Triangle's area cap must survive small mesh sizes.

The ``a<area>`` switch was written with ``:.6g``, which turns to exponent
notation below 1e-4 mm². Triangle's switch parser stops at the ``e``: the
cap became the mantissa (``a1.08e-07`` → 1.08 mm²), so any triangle size
under ~15 µm - a trace narrower than ~75 µm at the default 0.6 mm mesh, or a
micron-scale film - was meshed with no area cap at all.
"""

import math

import numpy as np
import triangle

from pdnsolver.mesh import Mesher, _area_switch


def test_area_switch_has_no_exponent():
    for area in (1.08253e-07, 6.2e-5, 4.3e-9, 0.155885, 1.0, 25.0):
        sw = _area_switch(area)
        assert "e" not in sw.lower()
        assert math.isclose(float(sw[1:]), area, rel_tol=1e-5)


def test_mesher_switches_cap_small_triangles():
    sw = Mesher(Mesher.Config(maximum_size=0.0005))._build_triangle_switches()
    assert "e" not in sw.replace("Q", "")
    # A 200 x 3.8 um strip: the cap must refine it well past the ~40
    # triangles the angle constraint alone gives.
    v = np.array([[0, 0], [0.2, 0], [0.2, 0.0038], [0, 0.0038]], float)
    s = np.array([[0, 1], [1, 2], [2, 3], [3, 0]])
    tri = triangle.triangulate({"vertices": v, "segments": s}, sw)
    assert len(tri["triangles"]) > 5000
