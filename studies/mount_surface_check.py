"""A capacitor's pads, runs and vias over one plane, by surface currents.

A second reference for the mounting models in ``fypa/caploop``, and a check
on how the FastHenry models in ``fasthenry_cases.py`` join a barrel to a sheet. It shares no code with either. ``fypa/caploop/sheet.py``
is of the same kind, triangles of constant current, but with flat strips for a
barrel and the copper FYPA sees; FastHenry is the reference of another kind.

The copper is a perfect conductor, so all current is on its surface. The
surface is cut into flat triangles, each with a constant current, and the
currents are those of least magnetic energy that

* cross every edge without loss, a barrel's rim in a pad included, and
* carry 1 A in all through the middle of the capacitor.

The energy is the double integral of ``1 / R`` over every two triangles
(the inner one exact: Wilton and others, IEEE Trans. Antennas Propagat.
AP-32, 1984; the outer one by a seven-point rule). The plane is infinite and
is replaced by the image of everything above it, so there is no plane pair
and no gap in this problem: it is the loop above the planes, and nothing
else.

A barrel here is a smooth closed tube that meets the pad all round its rim.
Nothing is tied together, so the current cannot step across a barrel for
free, which is what a disc of joined grid nodes allows.

The answers are stored in ``studies/mount_surface_reference.json``:

    python studies/mount_surface_check.py        # FYPA against the stored answers
    python studies/mount_surface_check.py --run  # solve again, about twenty minutes
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402
import scipy.linalg  # noqa: E402
import triangle  # noqa: E402
from shapely.geometry import Polygon  # noqa: E402
from shapely.ops import unary_union  # noqa: E402

from fypa.caploop.constants import MU0_H_PER_MM  # noqa: E402

REFERENCE = Path(__file__).with_name("mount_surface_reference.json")

# Seven-point rule on a triangle, exact to the fifth degree.
_A, _B = 0.059715871789770, 0.470142064105115
_C, _D = 0.797426985353087, 0.101286507323456
QUAD = np.array([(1 / 3, 1 / 3, 1 / 3), (_A, _B, _B), (_B, _A, _B),
                 (_B, _B, _A), (_C, _D, _D), (_D, _C, _D), (_D, _D, _C)])
QUAD_W = np.array([0.225, *3 * [0.132394152788506], *3 * [0.125939180544827]])


def surface(shapes, vias, r: float, depth: float, h: float, ring: int
            ) -> tuple[np.ndarray, np.ndarray]:
    """Triangles on the flat copper ``shapes`` at z = 0 and on a barrel of
    radius ``r`` down to the plane from each of ``vias``. Cells about ``h``
    across; ``ring`` sides to a barrel."""
    points: list[tuple[float, float]] = []
    lines: list[tuple[int, int]] = []

    def close(path: np.ndarray) -> None:
        k, n = len(points), len(path)
        points.extend((float(x), float(y)) for x, y in path)
        lines.extend((k + i, k + (i + 1) % n) for i in range(n))
    outline = unary_union(shapes)
    assert isinstance(outline, Polygon) and not outline.interiors
    corners = np.asarray(outline.exterior.coords)
    path = []
    for a, b in zip(corners, corners[1:]):
        n = max(1, round(float(math.dist(a, b)) / h))
        path.extend(a + (b - a) * i / n for i in range(n))
    close(np.asarray(path))
    # A polygon with the circle's own length round it.
    turn = 2.0 * math.pi * np.arange(ring) / ring
    rim_r = r * (math.pi / ring) / math.sin(math.pi / ring)
    rims = []
    for x, y in vias:
        rims.append(range(len(points), len(points) + ring))
        close(np.c_[x + rim_r * np.cos(turn), y + rim_r * np.sin(turn)])
    flat = triangle.triangulate({"vertices": points, "segments": lines},
                                f"pq30a{0.45 * h * h:.8f}YYQ")
    # The corners given to Triangle keep their numbers.
    xyz = [(x, y, 0.0) for x, y in flat["vertices"]]
    tris = [tuple(t) for t in flat["triangles"]]
    rows = max(4, round(depth / h))
    levels = -depth * np.linspace(0.0, 1.0, rows + 1) ** 1.4
    for rim in rims:
        above = list(rim)
        for z in levels[1:]:
            below = list(range(len(xyz), len(xyz) + ring))
            xyz.extend((*xyz[k][:2], float(z)) for k in rim)
            for i in range(ring):
                j = (i + 1) % ring
                tris += [(above[i], above[j], below[i]),
                         (above[j], below[j], below[i])]
            above = below
    return np.asarray(xyz), np.asarray(tris)


def _potential(tri: np.ndarray, at: np.ndarray) -> np.ndarray:
    """Integral of ``1 / R`` over each triangle, seen from each point."""
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    n /= np.linalg.norm(n, axis=1)[:, None]
    high = np.abs(at @ n.T - np.einsum("tk,tk->t", tri[:, 0], n))
    out = np.zeros_like(high)
    for i in range(3):
        p, q = tri[:, i], tri[:, (i + 1) % 3]
        size = np.linalg.norm(q - p, axis=1)
        along = (q - p) / size[:, None]
        side = np.cross(along, n)
        off = np.einsum("tk,tk->t", p, side) - at @ side.T
        lo = np.einsum("tk,tk->t", p, along) - at @ along.T
        hi = lo + size
        near2 = off ** 2 + high ** 2
        r_lo, r_hi = np.sqrt(lo ** 2 + near2), np.sqrt(hi ** 2 + near2)
        with np.errstate(all="ignore"):
            # asinh(hi / near) - asinh(lo / near), without cancellation.
            log = np.where(
                lo >= 0.0, np.log((r_hi + hi) / (r_lo + lo)),
                np.where(hi <= 0.0, np.log((r_lo - lo) / (r_hi - hi)),
                         np.log((r_hi + hi) * (r_lo - lo) / near2)))
        angle = (np.arctan2(off * hi, near2 + high * r_hi)
                 - np.arctan2(off * lo, near2 + high * r_lo))
        out += np.where(np.abs(off) < 1e-12, 0.0, off * log - high * angle)
    return out


def loop_h(xyz: np.ndarray, tris: np.ndarray, depth: float) -> float:
    """Inductance (H) of the loop over the plane. ``xyz`` is its right half;
    the left half is the mirror image, and current enters at x = 0."""
    tri = xyz[tris]
    n = len(tri)
    e1, e2 = tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]
    normal = np.cross(e1, e2)
    area = 0.5 * np.linalg.norm(normal, axis=1)
    normal /= 2.0 * area[:, None]
    t1 = e1 / np.linalg.norm(e1, axis=1)[:, None]
    basis = np.stack([t1, np.cross(normal, t1)], axis=1)
    energy = np.zeros((2 * n, 2 * n))
    # The left half carries x-current the same way and the rest reversed;
    # the plane's image reverses what runs along the plane.
    for left in (False, True):
        for image in (False, True):
            place = np.array([-1.0 if left else 1.0, 1.0,
                              -1.0 if image else 1.0])
            flow = np.array([1.0, -1.0, -1.0] if left else [1.0, 1.0, 1.0])
            if image:
                flow = flow * [-1.0, -1.0, 1.0]
            source = tri * place - ([0.0, 0.0, 2.0 * depth] if image else 0.0)
            g = np.empty((n, n))
            for k in range(0, n, 200):
                at = np.einsum("qa,tak->tqk", QUAD, tri[k:k + 200])
                v = _potential(source, at.reshape(-1, 3))
                g[k:k + 200] = np.einsum("q,tqs->ts", QUAD_W,
                                         v.reshape(-1, len(QUAD), n))
            g *= area[:, None]
            dots = np.einsum("iak,jbk->iajb", basis, basis * flow)
            energy += (g[:, None, :, None] * dots).reshape(2 * n, 2 * n)
    energy = 0.5 * (energy + energy.T) * MU0_H_PER_MM / (4.0 * math.pi)

    edges: dict[tuple[int, int], list[np.ndarray]] = defaultdict(list)
    for t, corner in enumerate(tris):
        for i in range(3):
            p, q, o = (int(corner[(i + k) % 3]) for k in range(3))
            out = np.cross(xyz[q] - xyz[p], normal[t])
            if out @ (xyz[o] - xyz[p]) > 0.0:
                out = -out
            flux = np.zeros(2 * n)
            flux[2 * t:2 * t + 2] = basis[t] @ out
            edges[min(p, q), max(p, q)].append(flux)
    rules, port = [], np.zeros(2 * n)
    for (p, q), fluxes in edges.items():
        ends = xyz[[p, q]]
        if len(fluxes) == 1 and np.all(np.abs(ends[:, 0]) < 1e-9):
            port -= fluxes[0]
        elif len(fluxes) == 1 and np.all(np.abs(ends[:, 2] + depth) < 1e-9):
            continue            # into the plane, where its image goes on
        else:
            rules.append(np.sum(fluxes, axis=0))
    c = np.asarray([*rules, port])
    want = np.zeros(len(c))
    want[-1] = 1.0
    x = scipy.linalg.cho_solve(scipy.linalg.cho_factor(energy), c.T)
    k = x @ np.linalg.lstsq(c @ x, want, rcond=1e-11)[0]
    assert np.abs(c @ k - want).max() < 1e-7
    return 2.0 * float(k @ energy @ k)


def reference_ph(case, h: float, ring: int) -> float:
    """The loop of a ``MountCase`` over an infinite plane, the capacitor's
    strip included."""
    xyz, tris = surface(case.top_copper(),
                        [(case.via_x, y) for y in case.via_y],
                        case.r, case.depth, h, ring)
    return loop_h(xyz, tris, case.depth) * 1e12


def load_reference() -> dict:
    return json.loads(REFERENCE.read_text(encoding="utf-8"))


def main(argv: list[str]) -> int:
    from studies import fasthenry_cases as fh
    cases = (*fh.MOUNT, *fh.MOUNT_BLIND, *fh.MOUNT_UNSEEN, *fh.MOUNT_FRESH)
    if "--run" in argv:
        ref = {"what": "pH over one infinite plane, capacitor's strip "
                       "included, on two meshes",
               "ph": {c.name: [round(reference_ph(c, h, n), 2)
                               for h, n in ((0.11, 12), (0.075, 16))]
                      for c in cases}}
        REFERENCE.write_bytes(
            (json.dumps(ref, indent=1) + "\n").replace("\n", "\r\n")
            .encode("utf-8"))
    ref = load_reference()["ph"]
    print("Loop over one infinite plane, capacitor's strip included (pH)")
    for case in cases:
        coarse, fine = ref[case.name]
        got = case.fypa_one_plane_ph()
        print(f"  {case.title:52s} surface currents {coarse:7.1f} "
              f"{fine:7.1f}  FYPA {got:7.1f} {100 * (got / fine - 1):+5.1f} %")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
