"""Regression: seed points that coincide to within floating-point noise.

On a KiCad import, the same pad / via centre reached the mesher twice,
~2.8e-14 mm apart (computed two ways). The seed guard dropped only exact
repeats, so Triangle got both points; its quality refinement then chased the
sub-picometre edge until "Out of memory" and the mesh worker aborted, failing
the whole solve. Seeds that coincide to within
the ring-weld tolerance must reach Triangle once.
"""

import numpy as np
import shapely.geometry

from pdnsolver.mesh import (
    _MESH_VERTEX_SIMPLIFY_TOL_MM,
    _drop_seeds_on_vertices,
    _prepare_polygon_for_triangle_arrays,
)

NOISE_MM = 2.84e-14


def test_noise_level_seed_repeat_is_dropped():
    seeds = np.array([[1.0, 1.0], [1.0 + NOISE_MM, 1.0], [2.0, 2.0]])
    kept = _drop_seeds_on_vertices(seeds, np.empty((0, 2)))
    assert kept.shape == (2, 2)
    assert np.allclose(kept, [[1.0, 1.0], [2.0, 2.0]])


def test_seed_on_ring_vertex_within_noise_is_dropped():
    ring = np.array([[0.0, 0.0], [4.0, 0.0], [4.0, 4.0], [0.0, 4.0]])
    seeds = np.array([[4.0, 4.0 - NOISE_MM], [2.0, 2.0]])
    kept = _drop_seeds_on_vertices(seeds, ring)
    assert np.allclose(kept, [[2.0, 2.0]])


def test_distinct_close_seeds_are_kept():
    """Points further apart than the weld tolerance are real, separate
    attachment points and stay."""
    gap = 10 * _MESH_VERTEX_SIMPLIFY_TOL_MM
    seeds = np.array([[1.0, 1.0], [1.0 + gap, 1.0]])
    assert _drop_seeds_on_vertices(seeds, np.empty((0, 2))).shape == (2, 2)


def test_prepared_arrays_carry_each_seed_once():
    square = shapely.geometry.box(0.0, 0.0, 4.0, 4.0)
    seeds = np.array([[1.0, 1.0], [1.0, 1.0 + NOISE_MM], [3.0, 3.0]])
    vertices, _segments, _holes = _prepare_polygon_for_triangle_arrays(square, seeds)
    assert len(vertices) == 4 + 2
