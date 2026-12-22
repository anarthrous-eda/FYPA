"""The capacitors of the ``KiCad_CapMounting`` example, in FastHenry.

The board (``ExampleDesigns/KiCad_CapMounting``, written by
``tools/kicad_cap_mounting_board.py``) carries one 0402 capacitor mounted
five ways. Each mounting is a case of ``studies/fasthenry_cases.py``. A real
board differs from those cases in four ways, and each moves the answer:

* its planes are 76 x 59 mm, not 20 x 14 mm;
* its copper is 35 um thick, where the cases put all current on sheets with
  no thickness. The plane the current has to pass is thick, so the return via
  is longer, and a trace has sides and a top that carry current too;
* its via lands are round, not square;
* the load has a return via, whose hole is close to where the current ends.

So the board has references of its own, made here. The load is where the loop
is closed: a post 0.8 mm across from plane to plane at U1's VDD via, which is
the port FYPA's Tier 2 puts there. U1's own vias and pads above the planes
take no part. A flat strip stands for the capacitor, as in the cases, and
its own inductance is taken off again.

Thick copper is drawn as a closed shell: a thin sheet for each face, joined
all round its edges by a strip as high as the copper is thick. At the
frequencies this is about the current is on the surface, and the shell keeps
the field out of the copper as skin effect does.

``steps`` in the stored file goes from the case to the board one change at a
time, on the coarsest grid. Its first step is the case itself. ``case`` has the
case on the study's own grid, where it must give the study's own answer, and on
the finest grid here.

    python studies/cap_board_cases.py                  # FYPA against the stored answers
    python studies/cap_board_cases.py --run-fasthenry  # solve again and store
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import tempfile
from bisect import bisect
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402
import shapely  # noqa: E402
from shapely.geometry import Point, box  # noqa: E402

from studies import fasthenry_cases as fh  # noqa: E402

REFERENCE = Path(__file__).with_name("cap_board_reference.json")
BOARD_FILE = (REPO_ROOT / "ExampleDesigns" / "KiCad_CapMounting"
              / "KiCad_CapMounting.kicad_pcb")

# The board, in FYPA's mm (Y up).
COPPER_MM, DEPTH_MM, GAP_MM = 0.035, 0.2, 0.1
PLANES = (100.5, -119.5, 176.5, -60.5)
LOAD_XY, LOAD_GND_XY = (138.0, -98.0), (138.0, -99.0)
# designator: (case of fasthenry_cases.MOUNT, degrees round U1)
CAPS = {"C1": ("in_pad_0.2", 180.0), "C2": ("end_0.2", 135.0),
        "C3": ("side_0.2", 90.0), "C4": ("double_0.2", 45.0),
        "C5": ("long_0.2", 0.0)}
STEPS = ("case", "planes", "round lands", "load's return via", "thick plane",
         "thick traces")
# The planes' grid, as in the study, and the width in mm of the cell at each
# edge of the pads and traces. The study has no more than four cells across a
# pad, which left these five cases 1 to 3 % low.
GRIDS = ((1.4, 0.08), (1.0, 0.055), (0.7, 0.04))
STUDY_GRID = 1.0
# How thick a sheet of current is. The study's 1 um is too thin for cells this
# small: FastHenry's exact formula for two bars is then a small difference of
# very large numbers, and answers came out up to 5 % wrong either way. From
# 3 um to 5 um they change by 0.4 %.
SHEET_MM = 0.003
# Radii of the holes in the planes, for the effect of the clearance: the drill's
# plus 0.2, 0.3 and 0.4 mm.
HOLES = (0.35, 0.45, 0.55)
HOLES_OF = ("C1", "C3")
# The largest cell, and how far the upper face of the thick plane reaches
# beyond the outermost via, in mm.
H_MAX, FACE_MM = 2.5, 3.0

# FastHenry: form the equations in full, write them down, and stop.
DUMP = ("-m", "direct", "-p", "off", "-c", "1", "-d", "MZMt", "-k", "matlab")

Copper = Callable[[float, float], bool]


@dataclass(frozen=True)
class BoardCase:
    """One capacitor in its own frame: its centre at the origin, U1's VDD via
    ``fh.SHORT_X`` away along x."""
    ref: str
    planes: bool = True          # the board's planes, not the case's
    round_lands: bool = True
    load_hole: bool = True       # the hole of U1's GND via in the VDD plane
    thick_plane: bool = True
    thick_top: bool = True
    hole_r: float = fh.ANTIPAD_R  # of the holes in the planes

    @property
    def case(self) -> fh.MountCase:
        return next(c for c in fh.MOUNT if c.name == CAPS[self.ref][0])

    @property
    def centre(self) -> tuple[float, float]:
        a = math.radians(CAPS[self.ref][1])
        return (LOAD_XY[0] + fh.SHORT_X * math.cos(a),
                LOAD_XY[1] + fh.SHORT_X * math.sin(a))

    def local(self, x: float, y: float) -> tuple[float, float]:
        """A point of the board in the capacitor's frame."""
        a = math.radians(CAPS[self.ref][1])
        dx, dy = x - self.centre[0], y - self.centre[1]
        return (-dx * math.cos(a) - dy * math.sin(a),
                -dx * math.sin(a) + dy * math.cos(a))

    def on_board(self, x: float, y: float) -> tuple[float, float]:
        """The other way round (the frame is its own inverse but for the
        shift)."""
        a = math.radians(CAPS[self.ref][1])
        return (self.centre[0] - x * math.cos(a) - y * math.sin(a),
                self.centre[1] - x * math.sin(a) + y * math.cos(a))

    def vias(self, sign: int) -> list[tuple[float, float]]:
        """The rail's (-1) or the return's (+1), in the part's frame."""
        return [(sign * self.case.via_x, y) for y in self.case.via_y]

    def half_copper(self) -> shapely.Geometry:
        """The right half of the top copper, with half of the strip that
        stands for the capacitor."""
        c = self.case
        if not self.round_lands:
            return shapely.union_all(c.top_copper())
        lp, wp = c.pad
        shapes = [box(0.0, -wp / 2, c.gap / 2 + lp, wp / 2)]
        for x, y in self.vias(1):
            shapes.append(Point(x, y).buffer(fh.LAND_MM / 2, quad_segs=32))
            if c.trace:
                shapes.append(shapely.LineString([(c.pad_x, 0.0), (x, y)])
                              .buffer(c.trace / 2, quad_segs=32))
        return shapely.union_all(shapes)

    def plane(self) -> shapely.Polygon:
        if not self.planes:
            x0, x1, y0, y1 = fh.MOUNT_BOARD
            return box(x0, y0, x1, y1)
        x0, y0, x1, y1 = PLANES
        return shapely.Polygon([self.local(*p) for p in
                                ((x0, y0), (x1, y0), (x1, y1), (x0, y1))])

    def model(self, s: float, edge: float | None = None) -> fh.Model:
        """``edge``: the width of the cell at each edge of the top copper;
        None for the study's own grid and sheets."""
        r = self.case.r
        t = COPPER_MM
        thin = fh.THIN_MM if edge is None else SHEET_MM
        h0, h_max, growth = 1.4 * s, (H_MAX if self.planes else 2.5 * s), 2.0 ** s
        off = [r * c for c in (-1, -fh._COS45, 0, fh._COS45, 1)]
        soff = [fh.SHORT_R * c for c in (-1, -fh._COS45, 0, fh._COS45, 1)]
        hole = [-self.hole_r, self.hole_r]
        rail, ret = self.vias(-1), self.vias(1)
        upper_holes = list(ret)                 # in the VDD plane
        if self.load_hole:
            upper_holes.append(self.local(*LOAD_GND_XY))
        extra = upper_holes[len(ret):]
        plane = self.plane()
        x0, y0, x1, y1 = plane.bounds
        xs = fh.graded([x + o for x, _ in rail + ret for o in off + hole]
                       + [fh.SHORT_X + o for o in soff]
                       + [x + o for x, _ in extra for o in hole],
                       x0, x1, h0 * r, h_max, growth)
        ys = fh.graded([y + o for _, y in ret for o in off + hole] + soff
                       + [y + o for _, y in extra for o in hole],
                       y0, y1, h0 * r, h_max, growth)

        def sheet_with(holes) -> Copper:
            inside = _table(xs, ys, plane)

            def copper(x: float, y: float) -> bool:
                return inside(x, y) and all(
                    math.hypot(x - a, y - b) > self.hole_r for a, b in holes)
            return copper

        m = Joined()
        short = (fh.SHORT_X, 0.0, fh.SHORT_R)
        z_up = -self.case.depth
        z_under = z_up - (t if self.thick_plane else 0.0)
        z_low = z_under - self.case.h
        vdd, gnd = sheet_with(upper_holes), sheet_with(rail)
        face = under = m.sheet(xs, ys, z_under, vdd, thin, discs=[short])
        if self.thick_plane:
            # The upper face carries what flows under the part and its
            # traces, which has died away a few depths to the side.
            ax, ay = self.case.via_x + FACE_MM, max(self.case.via_y) + FACE_MM

            def near(x: float, y: float) -> bool:
                return abs(x) < ax and abs(y) < ay and vdd(x, y)
            face = m.sheet(xs, ys, z_up, near, thin)
            _edges(m, xs, ys, face, under, near, 0.5 * (z_up + z_under), t, thin)
            # Solid where the current comes in.
            for x, y in rail:
                for a, b in zip(fh.ring_on(face, xs, ys, x, y, r),
                                fh.ring_on(under, xs, ys, x, y, r)):
                    m.tie([a, b])
        low = m.sheet(xs, ys, z_low, gnd, thin, discs=[short])
        m.barrel(fh.ring_on(under, xs, ys, fh.SHORT_X, 0.0, fh.SHORT_R),
                 fh.ring_on(low, xs, ys, fh.SHORT_X, 0.0, fh.SHORT_R), fh.SHORT_R)

        ports = []
        for sign, plane_ids in ((-1, face), (1, low)):
            port, rings = self._half(m, s, edge, sign)
            ports.append(port)
            for (x, y), top in zip(self.vias(sign), rings):
                m.barrel(top, fh.ring_on(plane_ids, xs, ys, x, y, r), r)
        m.port(*ports)
        return m

    def _half(self, m: fh.Model, s: float, edge: float | None, sign: int
              ) -> tuple[int, list[list[int]]]:
        """One half of the top copper: a node of the port's face and the
        ring of nodes at each via, on the face towards the planes."""
        r, c = self.case.r, self.case
        shape = self.half_copper()
        thin = fh.THIN_MM if edge is None else SHEET_MM
        off = [r * k for k in (-1, -fh._COS45, 0, fh._COS45, 1)]
        half = fh.LAND_MM / 2
        land = [-half, half]
        if self.round_lands:
            land += [-half * fh._COS45, half * fh._COS45]
        w = c.trace / 2
        edges_x = [c.gap / 2, c.gap / 2 + c.pad[0]]
        edges_y = [-c.pad[1] / 2, c.pad[1] / 2]
        for x, y in self.vias(1):
            edges_x += [x + o for o in land + off]
            edges_y += [y + o for o in land + off]
            if c.trace and abs(y) > 1e-9:
                edges_x += [x - w, x + w]
            elif c.trace:
                edges_y += [y - w, y + w]
        if not self.round_lands:                    # the lines of the study
            bounds = [b.bounds for b in c.top_copper()]
            edges_x = [v for b in bounds for v in b[::2]]
            edges_y = [v for b in bounds for v in b[1::2]]
            edges_x += [c.via_x + o for o in off]
            edges_y += [y + o for y in c.via_y for o in off]
        x0, y0, x1, y1 = shape.bounds
        cells = (1.4 * s * r, 0.25 * s, 2.0 ** s) if edge is None \
            else (edge, 0.25, 2.0)
        tx = fh.graded(edges_x, 0.0, x1, *cells)
        ty = fh.graded(edges_y, y0, y1, *cells)
        inside = _table(tx, ty, shape)
        gx = np.sort(sign * tx)

        def copper(x: float, y: float) -> bool:
            return inside(sign * x, y)
        ids = m.sheet(gx, ty, 0.0, copper, thin, end_x=0.0)
        face = int(np.argmin(abs(gx)))
        port = next(n for (i, _), n in ids.items() if i == face)
        if self.thick_top:
            above = m.sheet(gx, ty, COPPER_MM, copper, thin, end_x=0.0)
            _edges(m, gx, ty, ids, above, copper, 0.5 * COPPER_MM, COPPER_MM,
                   thin, skip_x=0.0)
            m.tie([port, next(n for (i, _), n in above.items() if i == face)])
        return port, [fh.ring_on(ids, gx, ty, x, y, r) for x, y in self.vias(sign)]

    @property
    def body_ph(self) -> float:
        """The strip that stands for the capacitor, over the plane."""
        return self.case.gap * strip_ph_per_mm(
            self.case.pad[1], self.case.depth, COPPER_MM if self.thick_top else 0.0)

    def step(self, name: str) -> BoardCase:
        """This case with only the changes up to and including ``name``."""
        flags = ("planes", "round_lands", "load_hole", "thick_plane", "thick_top")
        n = STEPS.index(name)
        return replace(self, **{f: k < n for k, f in enumerate(flags)})


class Joined(fh.Model):
    """A model that ties nodes once only, as FastHenry warns about a second
    time, and is solved exactly.

    FastHenry's iterative solver does not settle on these shells: 420.0 pH
    after 200 steps and 415.8 pH after 800 on one of them. So FastHenry sets
    up its equations and writes them to a file, and LAPACK solves those. On a
    model small enough for FastHenry to solve directly as well, the two agree
    within 1 part in 100 000 (``lapack_check`` in the stored file)."""

    def __init__(self) -> None:
        super().__init__()
        self._root: dict[int, int] = {}

    def _find(self, n: int) -> int:
        while self._root.get(n, n) != n:
            n = self._root[n]
        return n

    def tie(self, nodes) -> None:
        fresh: list[int] = []
        for n in nodes:
            root = self._find(n)
            if not fresh:
                fresh.append(n)
            elif root != self._find(fresh[0]):
                self._root[root] = self._find(fresh[0])
                fresh.append(n)
        super().tie(fresh)

    def text(self, freqs) -> str:
        """In metres, every coordinate a whole number of 2^-34 m (0.06 nm).

        FastHenry stops with "filament not expected length" where a length
        and the difference of two coordinates disagree by 1 part in 1e13. For
        a cell of a few micrometres far from the origin that is less than
        ordinary rounding. In these steps the subtraction is exact."""
        def exact(found: re.Match) -> str:
            return f"{found[1]}{round(float(found[2]) * 1e-3 * 2**34) / 2**34!r}"
        lines = []
        for line in super().text(freqs).split("\n"):
            if line.startswith("N"):
                line = re.sub(r"([xyz]=)(\S+)", exact, line)
            elif line.startswith("E"):
                line = re.sub(r"\b([wh]=)(\S+)",
                              lambda f: f"{f[1]}{float(f[2]) * 1e-3!r}", line)
            elif line == ".units mm":
                line = ".units m"
            elif line.startswith(".default sigma"):
                line = f".default sigma={self.sigma * 1e3!r}"
            lines.append(line)
        return "\n".join(lines)

    def inductance(self, freq: float = fh.F_SURFACE_HZ,
                   options: tuple[str, ...] = ()) -> float:
        return solve_exactly(self, freq)


def _read_mat(path: Path) -> np.ndarray:
    """A full matrix from the MATLAB version 4 file FastHenry writes, by
    rows, with the real parts of all of it before the imaginary parts."""
    with path.open("rb") as f:
        _kind, rows, cols, has_imag, name = (int(v) for v in np.fromfile(f, "<i4", 5))
        f.seek(name, 1)
        out = np.fromfile(f, "<f8", rows * cols).astype(complex)
        if has_imag:
            out += 1j * np.fromfile(f, "<f8", rows * cols)
    return out.reshape(rows, cols)


def solve_exactly(m: fh.Model, freq: float = fh.F_SURFACE_HZ) -> float:
    """The inductance (H) at a model's port: FastHenry's equations for the
    currents round each mesh, ``(R + j w L) i = v``, solved by LAPACK."""
    from scipy.linalg import solve

    exe = fh.fasthenry_exe()
    if exe is None:
        raise RuntimeError("FastHenry is not installed")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        folder = Path(td)
        (folder / "case.inp").write_text(m.text((freq,)), encoding="ascii")
        # One step of its iterative solver, with nothing to prepare for it:
        # the least it can do and still write both the matrix and the port's
        # voltages. That one step's own answer is not used.
        run = subprocess.run([str(exe), "case.inp", *DUMP], cwd=td,
                             capture_output=True, text=True)
        log_text = (run.stdout + run.stderr).replace(
            "Warning: Convergence not reached", "")     # of course not
        if run.returncode or "warning" in log_text.lower() \
                or "huh" in log_text.lower():
            raise RuntimeError("FastHenry failed:\n" + log_text[-1500:])
        z = _read_mat(folder / "MZMt.mat")
        v = _read_mat(folder / "b.mat").real.ravel()
    z.imag *= 2.0 * math.pi * freq
    i = solve(z, v, assume_a="sym", overwrite_a=True, check_finite=False)
    return float((1.0 / (v @ i)).imag / (2.0 * math.pi * freq))


def _table(xs: np.ndarray, ys: np.ndarray, shape: shapely.Geometry) -> Copper:
    """Whether the middle of each cell of a grid is in ``shape``."""
    mx, my = 0.5 * (xs[1:] + xs[:-1]), 0.5 * (ys[1:] + ys[:-1])
    grid = shapely.contains_xy(shape, *np.meshgrid(mx, my, indexing="ij")).tolist()
    lx, ly = xs.tolist(), ys.tolist()

    def inside(x: float, y: float) -> bool:
        return grid[bisect(lx, x) - 1][bisect(ly, y) - 1]
    return inside


def _edges(m: fh.Model, xs: np.ndarray, ys: np.ndarray, a: dict, b: dict,
           copper: Copper, z: float, t: float, thin: float,
           skip_x: float | None = None) -> None:
    """Close two faces of one piece of copper into a shell: their nodes are
    joined along every edge of it, and a strip as high as the copper is thick
    carries current along the edge. ``skip_x``: a face left open, the port's."""
    nx, ny = len(xs), len(ys)
    cell = np.zeros((nx + 1, ny + 1), dtype=bool)
    for i in range(nx - 1):
        for j in range(ny - 1):
            cell[i + 1, j + 1] = copper(0.5 * (xs[i] + xs[i + 1]),
                                        0.5 * (ys[j] + ys[j + 1]))
    middle: dict[tuple[int, int], int] = {}

    def at(i: int, j: int) -> int:
        if (i, j) not in middle:
            middle[i, j] = m.node(xs[i], ys[j], z)
            m.tie([middle[i, j], a[i, j], b[i, j]])
        return middle[i, j]
    for i in range(nx - 1):
        for j in range(ny):
            if cell[i + 1, j] != cell[i + 1, j + 1]:
                m.bar(at(i, j), at(i + 1, j), t, thin, (0, 0, 1))
    for i in range(nx):
        if skip_x is not None and abs(xs[i] - skip_x) < 1e-9:
            continue
        for j in range(ny - 1):
            if cell[i, j + 1] != cell[i + 1, j + 1]:
                m.bar(at(i, j), at(i, j + 1), t, thin, (0, 0, 1))


def strip_ph_per_mm(width: float, depth: float, t: float) -> float:
    """External inductance per millimetre of a flat strip over a wide plane,
    as :func:`fh.strip_ph_per_mm`, but for a strip ``t`` thick: a shell of
    current on all four sides."""
    if t <= 0.0:
        return fh.strip_ph_per_mm(width, depth)

    def loop(length: float) -> float:
        m = fh.Model()
        half = max(6 * depth, 2 * width)
        ys = fh.graded([-width / 2, 0.0, width / 2], -half, half, width / 10,
                       width / 2, 1.5)
        inner = ys[(ys > -width / 2 - 1e-9) & (ys < width / 2 + 1e-9)]
        def bars(z: float, rows: np.ndarray) -> tuple[list[int], list[int]]:
            near, far = [], []
            mid = np.concatenate([[rows[0]], 0.5 * (rows[1:] + rows[:-1]), [rows[-1]]])
            for j, y in enumerate(rows):
                a, b = m.node(0, y, z), m.node(length, y, z)
                m.bar(a, b, mid[j + 1] - mid[j], fh.THIN_MM, (0, 1, 0))
                near.append(a)
                far.append(b)
            return near, far
        (near, far), (above, beyond) = bars(0.0, inner), bars(t, inner)
        near, far = near + above, far + beyond
        for y in (-width / 2, width / 2):
            a, b = m.node(0, y, t / 2), m.node(length, y, t / 2)
            m.bar(a, b, t, fh.THIN_MM, (0, 0, 1))
            near.append(a)
            far.append(b)
        ends = [(near, far), bars(-depth, ys)]
        for n, _ in ends:
            m.tie(n)
        m.tie(ends[0][1] + ends[1][1])
        m.port(ends[0][0][0], ends[1][0][0])
        return m.inductance()
    lo = 60 * max(depth, width)
    return (loop(1.5 * lo) - loop(lo)) / (0.5 * lo) * 1e12


# --------------------------------------------------------------- the record

def load_reference() -> dict:
    return json.loads(REFERENCE.read_text(encoding="utf-8"))


def answer_ph(ref: dict, designator: str) -> float:
    """The loop less the part, on the finest grid."""
    r = ref["caps"][designator]
    return r["ph"][-1] - r["ph_body"]


def lapack_check() -> dict:
    """One model small enough for both, solved by FastHenry and by LAPACK."""
    m = next(c for c in fh.MOUNT if c.name == "in_pad_0.2").model(2.0)
    return {"fasthenry_ph": m.inductance(options=fh.LU) * 1e12,
            "lapack_ph": solve_exactly(m) * 1e12}


def run_all(workers: int = 2) -> dict:
    """About an hour; the finest need 14 GB each, two at a time."""
    out: dict = {
        "program": fh.load_reference()["program"],
        "script": "studies/cap_board_cases.py --run-fasthenry",
        "settings": " ".join(DUMP) + ": FastHenry's equations, solved by "
                    "LAPACK (scipy.linalg.solve)",
        "copper": {"conductivity_s_per_m": fh.SIGMA_S_PER_MM * 1e3,
                   "shell_um": SHEET_MM * 1e3, "thickness_um": COPPER_MM * 1e3,
                   "frequency_hz": fh.F_SURFACE_HZ},
        "note": "Inductances in pH, of the whole loop. grids: the planes' grid "
                "and the cell at the edges of the top copper in mm; the finest, "
                "listed last, is the reference. ph_body is the strip that stands "
                "for the capacitor. case: the case of fasthenry_cases.py by this "
                "code, on that study's grid and on the finest here. steps: the "
                "loop less the strip, from the case to the board, on the "
                "coarsest grid. holes: the same for the board with holes of "
                "other radii (mm) in its planes, on the coarsest grid.",
        "lapack_check": lapack_check(), "caps": {}, "case": {}, "steps": {},
        "holes": {},
    }

    def solve(name: str, case: BoardCase, *grid: float) -> tuple[float, int]:
        m = case.model(*grid)
        ph = m.inductance() * 1e12
        print(f"  {name} {grid}: {ph:.2f} pH, {m.filaments} filaments", flush=True)
        return ph, m.filaments

    with ThreadPoolExecutor(workers) as large, ThreadPoolExecutor(workers) as pool:
        checks = {(ref, g): pool.submit(solve, f"{ref} case",
                                        BoardCase(ref).step("case"), *g)
                  for ref in CAPS for g in ((STUDY_GRID,), GRIDS[-1])}
        steps = {(ref, name): pool.submit(solve, f"{ref} {name}",
                                          BoardCase(ref).step(name), *GRIDS[0])
                 for ref in CAPS for name in STEPS[:-1]}
        grids = {(ref, g): (large if g == GRIDS[-1] else pool).submit(
                     solve, ref, BoardCase(ref), *g)
                 for g in GRIDS for ref in CAPS}
        holes = {(ref, r): pool.submit(solve, f"{ref} holes {r}",
                                       replace(BoardCase(ref), hole_r=r), *GRIDS[0])
                 for ref in HOLES_OF for r in HOLES}
        for ref in HOLES_OF:
            out["holes"][ref] = {str(r): round(holes[ref, r].result()[0]
                                               - BoardCase(ref).body_ph, 2)
                                 for r in HOLES}
        for ref in CAPS:
            got = [grids[ref, g].result() for g in GRIDS]
            out["caps"][ref] = {
                "grids": GRIDS, "ph": [ph for ph, _ in got],
                "filaments": [n for _, n in got], "ph_body": BoardCase(ref).body_ph}
            on_study, on_finest = (checks[ref, g].result()[0]
                                   for g in ((STUDY_GRID,), GRIDS[-1]))
            out["case"][ref] = {"ph_study_grid": on_study, "ph_finest_grid": on_finest,
                                "ph_body": BoardCase(ref).step("case").body_ph}
            row = {name: steps[ref, name].result()[0]
                   - BoardCase(ref).step(name).body_ph for name in STEPS[:-1]}
            row[STEPS[-1]] = out["caps"][ref]["ph"][0] - out["caps"][ref]["ph_body"]
            out["steps"][ref] = row
    return out


# --------------------------------------------------------------------- FYPA

def fypa_rows(board: Path = BOARD_FILE) -> dict[str, dict[str, float]]:
    """FYPA's terms for each capacitor on the board, in pH: those the
    Capacitors tab lists when the pointer rests on L3. ``total_ph`` is the
    first three, which is what the reference holds; ``device_ph`` is U1's own
    pair of vias, which it does not."""
    from fypa.altium.loader import _layer_z_centers_mm
    from fypa.altium_geometry import build_net_layer_shapes
    from fypa.caploop.identify import identify_capacitors
    from fypa.caploop.tier1 import mounted_inductance
    from fypa.caploop.tier2_fem import run_tier2
    from fypa.caploop.tier3 import build_ic_geometry, total_loop
    from fypa.cli import _load_solution_pickle
    from fypa.cli import main as fypa
    from fypa.rail_groups import TopologyMetadata, compute_rail_groups

    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "board.pkl"
        if fypa(["solve", str(board), str(out)]) != 0:
            raise RuntimeError(f"FYPA could not solve {board}")
        _solution, metadata = _load_solution_pickle(out)
    from fypa.altium.loader import load_project

    extracted = load_project(board).extracted
    layers = extracted.enabled_copper_layer_ids()
    shapes = build_net_layer_shapes(extracted, layers)
    assert metadata is not None
    _rails, members = compute_rail_groups(cast(TopologyMetadata, metadata))
    caps = identify_capacitors(extracted, members, net_layer_shapes=shapes,
                               metadata_directives=metadata["directives"])
    spread, _ = run_tier2(extracted, caps, shapes, members)
    index = {n.name: i for i, n in enumerate(extracted.nets)}
    rows = {}
    for cap in caps:
        device = build_ic_geometry(
            extracted, cap, {index[cap.rail_net]}, {index[cap.return_net]},
            layers, _layer_z_centers_mm(extracted, layers))
        loop = total_loop(cap, mounted_inductance(cap),
                          spread[cap.designator].spread_h, device)
        assert loop is not None and not loop.is_partial
        parts = {"escape_ph": loop.escape_h, "vias_ph": loop.via_loop_cap_h,
                 "spread_ph": loop.spread_h, "device_ph": loop.via_loop_ic_h}
        rows[cap.designator] = {k: 1e12 * v for k, v in parts.items()} | {
            "total_ph": 1e12 * (loop.total_h - loop.via_loop_ic_h)}
    return rows


def main(argv: list[str]) -> int:
    if "--run-fasthenry" in argv:
        REFERENCE.write_bytes(
            (json.dumps(run_all(), indent=1) + "\n").replace("\n", "\r\n")
            .encode("utf-8"))
    ref = load_reference()
    rows = fypa_rows()
    print("Escape, cap vias and plane spreading to U1 (pH): FYPA, FastHenry")
    for name, row in sorted(rows.items()):
        want = answer_ph(ref, name)
        case = BoardCase(name).case
        ph = ref["caps"][name]["ph"]
        print(f"  {name}  {case.title:52s} {row['total_ph']:8.1f} {want:8.1f} "
              f"{100 * (row['total_ph'] / want - 1):+6.1f} %  "
              f"esc {row['escape_ph']:.0f} via {row['vias_ph']:.0f} "
              f"spr {row['spread_ph']:.0f}; last change "
              f"{100 * (ph[-1] / ph[-2] - 1):+.1f} %")
    print("With wider holes in the planes, FastHenry (pH, coarsest grid)")
    for name, by_radius in ref["holes"].items():
        print(f"  {name}  " + ", ".join(f"{r} mm {v:.1f}" for r, v in by_radius.items()))
    print("From the case to the board, FastHenry (pH, coarsest grid)")
    for name, steps in ref["steps"].items():
        print(f"  {name}  " + ", ".join(f"{k} {v:.1f}" for k, v in steps.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
