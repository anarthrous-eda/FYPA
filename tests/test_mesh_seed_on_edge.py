"""A seed point on the copper edge must not reach Triangle.

Root cause of the hard crash kept in ``test_mesher_pad_near_curved_edge.py``.
A terminal pad whose outline runs along the copper edge has its outline
samples worked out along a line that is also the edge. Rounding leaves about
half of them a hair inside the copper, where the solver's strict containment
test lets them through as seed points. Triangle's quality pass splits the
edge beside such a vertex until the new edge vertices are as close to it as
it is to the edge; closer than the coordinates can tell apart, that cannot
be done, and Triangle dies with an access violation or never returns.

Measured with one Triangle call per child process, six seeds a call, on
random edges 10 and 120 mm from the origin (a call failed when it crashed or
had not returned in 20 s):

* slanted edge, seeds as worked out along it: 70 of 80 calls failed;
* the same seeds moved one, two and three representable steps into the
  copper: 79, 51 and 16 of 80; five steps or more: none of 480;
* edge along an axis, seeds one step inside: 15 of 80 never returned (60 s);
  two steps or more: none of 640;
* seeds 1e-12 mm to 1e-5 mm inside a slanted edge, at 10, 120 and 1000 mm
  from the origin: none of 1080 failed.

``pdnsolver.mesh._drop_seeds_on_segments`` leaves out every seed within a
picometre of a boundary segment. A seed exactly on the edge has always been
left out by the solver, and the copper edge has mesh vertices of its own
under the pad, so the terminal loses nothing.

Triangle is only called here in a child process, or on input that has been
checked first: the fault is a crash, not an exception.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import numpy as np
import pytest
import shapely
from shapely import affinity
from shapely.geometry import Point, Polygon, box

from pdnsolver import mesh as M

REPO_ROOT = Path(__file__).resolve().parent.parent
TOL = M._SEED_ON_EDGE_TOL_MM

# No edge along an axis: a point worked out along an edge is then on it only
# to rounding.
QUAD = Polygon([(0, 0), (10, 3), (10, 13), (0, 10)])


def _along(a, b, fractions) -> np.ndarray:
    a, b = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    return a + np.asarray(fractions)[:, None] * (b - a)


def _inward(a, b) -> np.ndarray:
    """Unit normal of a -> b pointing into a ring listed anticlockwise."""
    d = np.asarray(b, dtype=np.float64) - np.asarray(a, dtype=np.float64)
    return np.array([-d[1], d[0]]) / np.hypot(*d)


def _rings(poly: Polygon) -> tuple[np.ndarray, np.ndarray]:
    vertices, segments, _holes = M._prepare_polygon_for_triangle_arrays(poly, None)
    return vertices, segments


def _on_edge_direct(seeds, vertices, segments, tol) -> np.ndarray:
    """Every seed against every segment."""
    a = vertices[segments[:, 0]]
    ab = vertices[segments[:, 1]] - a
    out = np.zeros(len(seeds), dtype=bool)
    for i, p in enumerate(seeds):
        along = np.clip(((p - a) * ab).sum(axis=1)
                        / np.maximum((ab * ab).sum(axis=1), 1e-300), 0.0, 1.0)
        foot = a + along[:, None] * ab - p
        out[i] = (np.hypot(foot[:, 0], foot[:, 1]) <= tol).any()
    return out


# ------------------------------------------------------ what is left out

def test_seeds_worked_out_along_a_slanted_edge_are_left_out():
    """The crash input: collinear with the edge to rounding, some a hair
    inside the copper, some a hair outside, none on a ring vertex."""
    on_edge = _along((0, 0), (10, 3), np.linspace(0.05, 0.95, 40))
    inner = np.array([[5.0, 6.0]])
    inside = shapely.contains_xy(QUAD, on_edge[:, 0], on_edge[:, 1])
    assert 5 < inside.sum() < 35                 # the solver would pass these on
    vertices, segments, _ = M._prepare_polygon_for_triangle_arrays(
        QUAD, np.vstack([on_edge, inner]))
    assert len(segments) == 4
    np.testing.assert_array_equal(vertices[4:], inner)


def test_seed_one_step_inside_an_edge_along_an_axis_is_left_out():
    """A pad edge worked out two ways, one representable step apart: Triangle
    did not return on 15 of 80 such pads."""
    pad = box(119.0, -101.7, 120.6, -101.0)
    x = np.nextafter(120.6, -np.inf)
    seeds = np.array([[x, -101.6], [x, -101.4], [x, -101.2], [119.8, -101.35]])
    assert shapely.contains_xy(pad, seeds[:, 0], seeds[:, 1]).all()
    vertices, _segments, _ = M._prepare_polygon_for_triangle_arrays(pad, seeds)
    np.testing.assert_array_equal(vertices[4:], seeds[3:])


def test_seed_just_outside_the_edge_is_left_out_too():
    vertices, segments = _rings(QUAD)
    seeds = _along((0, 0), (10, 3), [0.3, 0.6]) - 1e-11 * _inward((0, 0), (10, 3))
    assert M._seeds_on_segments(seeds, vertices, segments, TOL).all()


@pytest.mark.parametrize("gap,left_out", [
    (1e-13, True), (1e-11, True), (1e-10, True),
    (1e-8, False), (1e-6, False), (1e-4, False), (0.01, False),
])
def test_the_edge_is_a_picometre_wide(gap, left_out):
    """A seed is on the edge within a picometre of it and a mesh vertex of
    its own beyond that: the Sandbox has seeds 3e-7 mm from an edge, and
    its mesh is pinned."""
    vertices, segments = _rings(QUAD)
    seeds = (_along((0, 0), (10, 3), [0.2, 0.5, 0.8])
             + gap * _inward((0, 0), (10, 3)))
    mask = M._seeds_on_segments(seeds, vertices, segments, TOL)
    assert mask.tolist() == [left_out] * 3


def test_seeds_clear_of_the_edge_come_back_as_they_went():
    """Nothing to drop: the very array, so a mesh that never had the fault
    is built from the same numbers as before."""
    vertices, segments = _rings(QUAD)
    seeds = np.array([[5.0, 6.0], [2.0, 3.0], [9.0, 11.0], [5.0, 1.5 + 1e-6]])
    assert M._drop_seeds_on_segments(seeds, vertices, segments) is seeds
    prepared, _, _ = M._prepare_polygon_for_triangle_arrays(QUAD, seeds)
    np.testing.assert_array_equal(prepared[4:], seeds)


def test_nothing_to_measure_against():
    none = np.empty((0, 2))
    square = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]])
    no_segments = np.empty((0, 2), dtype=np.int32)
    assert M._seeds_on_segments(none, square, np.array([[0, 1]]), TOL).shape == (0,)
    assert not M._seeds_on_segments(square, square, no_segments, TOL).any()


# ------------------------------------------------ the search for such seeds

def _perforated() -> Polygon:
    holes = [Point(3 + 1.6 * i, 3 + 1.6 * j).buffer(0.5, 4)
             for i in range(8) for j in range(8)]
    return box(0, 0, 17, 17).difference(shapely.union_all(holes))


SEARCHED = {
    "square": box(0, 0, 4, 4),
    "long thin track": box(-30, 5, 70, 5.2),
    "slanted quadrilateral": QUAD,
    "plane with round clearances": _perforated(),
    "the same, turned, far from the origin": affinity.translate(
        affinity.rotate(_perforated(), 31.0, origin=(0, 0)), 240.0, -310.0),
}


@pytest.mark.parametrize("name", SEARCHED)
@pytest.mark.parametrize("tol", [1e-9, 1e-4, 0.02])
def test_search_finds_what_a_direct_search_finds(name, tol):
    vertices, segments = _rings(SEARCHED[name])
    rng = np.random.default_rng(len(name))
    lo, hi = vertices.min(axis=0), vertices.max(axis=0)
    scattered = rng.uniform(lo - 0.5, hi + 0.5, size=(600, 2))
    # And seeds set at known distances either side of the edge, on the
    # segments and off their ends.
    pick = rng.integers(0, len(segments), size=400)
    a, b = vertices[segments[pick, 0]], vertices[segments[pick, 1]]
    d = b - a
    normal = np.column_stack([-d[:, 1], d[:, 0]]) / np.hypot(d[:, 0], d[:, 1])[:, None]
    off = tol * rng.choice([-30.0, -3.0, -0.5, -0.05, 0.0, 0.05, 0.5, 3.0, 30.0], size=400)
    placed = a + rng.uniform(-0.1, 1.1, size=400)[:, None] * d + off[:, None] * normal
    seeds = np.vstack([scattered, placed])
    found = M._seeds_on_segments(seeds, vertices, segments, tol)
    np.testing.assert_array_equal(
        found, _on_edge_direct(seeds, vertices, segments, tol))
    assert found[600:].sum() > 100 and not found[600:].all()


# ------------------------------------------------------- every mesh path

_PATHS = textwrap.dedent("""
    import sys
    sys.path.insert(0, sys.argv[1])
    import numpy as np
    import shapely
    from shapely import affinity
    from shapely.geometry import box
    from pdnsolver import mesh as M

    config = M.Mesher.Config()
    graded = (20.0, 0.6, 4.0, 0.75, 5.0)
    # Two wide areas joined by a 0.2 mm neck, which the thin-copper pass
    # refines, turned so that no edge lies along an axis.
    neck = affinity.rotate(shapely.union_all(
        [box(0, 0, 8, 8), box(8, 3.9, 12, 4.1), box(12, 0, 20, 8)]),
        17.0, origin=(0, 0))
    ring = shapely.get_coordinates(neck.exterior)
    a, b = ring[:-1], ring[1:]
    t = np.array([0.21, 0.34, 0.47, 0.58, 0.69, 0.83])
    along = (a[:, None, :] + t[None, :, None] * (b - a)[:, None, :]).reshape(-1, 2)
    # As the solver does: samples strictly inside the copper become seeds.
    on_edge = along[shapely.contains_xy(neck, along[:, 0], along[:, 1])]
    inner = shapely.get_coordinates(affinity.rotate(
        shapely.multipoints([[4.0, 4.0], [16.0, 4.0]]), 17.0, origin=(0, 0)))
    assert len(on_edge) >= 10, len(on_edge)
    switches = M.Mesher(config)._build_triangle_switches(
        max_size_override=config.polygon_size(neck))
    sizes = {}
    for name, adaptive, thin in (
            ("uniform", None, None),
            ("uniform+thin", None, config.thin_copper()),
            ("graded", graded, None),
            ("graded+thin", graded, config.thin_copper())):
        v, tri, _ = M.triangulate_piece(
            neck, np.vstack([inner, on_edge]), switches, adaptive, thin)
        kept = all(np.any(np.all(v == p, axis=1)) for p in inner)
        gone = not any(np.any(np.all(v == p, axis=1)) for p in on_edge)
        v0, tri0, _ = M.triangulate_piece(neck, inner, switches, adaptive, thin)
        same = np.array_equal(v, v0) and np.array_equal(tri, tri0)
        sizes[name] = len(tri)
        print(name, "kept", kept, "gone", gone, "same", same, flush=True)
        if name == "uniform+thin" and M._nearby_xy is not None:
            # The uniform path is what a spawned mesh worker runs.
            assert "scipy.spatial" not in sys.modules
    # The thin-copper pass did refine: its second Triangle call was made.
    assert sizes["uniform+thin"] > 1.5 * sizes["uniform"], sizes
    assert sizes["graded+thin"] > 1.5 * sizes["graded"], sizes

    # One representable step inside an edge along an axis.
    pad = box(119.03935467773759, -101.68677012504902, 120.6, -100.9663087525523)
    x = np.nextafter(120.6, -np.inf)
    seeds = np.array([[x, -101.6049964825569], [x, -101.41915004463534],
                      [x, -101.34445981260392], [x, -101.21278660610594],
                      [x, -101.09245615622565]])
    v, tri, _ = M.triangulate_piece(pad, seeds, "pq20a0.01Q", None, None)
    print("one step inside", len(tri) > 100, flush=True)
    print("done", flush=True)
""")


def test_no_mesh_path_gives_triangle_a_seed_on_the_edge(tmp_path):
    """Uniform and variable-density, each with and without the thin-copper
    refining pass: all four crashed on these seeds. Then the pad that never
    returned. In a child process, so a crash fails this test and no more."""
    script = tmp_path / "paths.py"
    script.write_text(_PATHS, encoding="utf-8")
    try:
        run = subprocess.run(
            [sys.executable, str(script), str(REPO_ROOT)],
            capture_output=True, text=True, timeout=180, check=False)
    except subprocess.TimeoutExpired as late:
        pytest.fail(f"Triangle did not return within 180 s; got as far as: "
                    f"{late.stdout!r}")
    assert run.returncode == 0, (
        f"exit code {run.returncode} after: {run.stdout!r} {run.stderr[-600:]}")
    lines = run.stdout.splitlines()
    for name in ("uniform", "uniform+thin", "graded", "graded+thin"):
        # The seeds on the edge are not mesh vertices; the others are.
        assert f"{name} kept True gone True" in run.stdout
    # Without the seeds on the edge the uniform mesh is the same mesh.
    assert "uniform kept True gone True same True" in lines
    assert "uniform+thin kept True gone True same True" in lines
    assert "one step inside True" in lines and lines[-1] == "done"
