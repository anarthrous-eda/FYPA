"""FYPA's inductance models against FastHenry.

FastHenry (M. Kamon, M. J. Tsuk and J. White, MIT) computes the inductance
of three-dimensional conductors by splitting them into straight filaments
and solving for the current in each. It shares nothing with FYPA: no mesh,
no plane-pair approximation, no closed forms.

What is compared:

* **Calibration**: shapes with a formula (a straight bar, two parallel
  bars, a long pair of barrels, a rectangular loop). FYPA takes no part;
  these say whether the set-up can be trusted.
* **Spreading** between two via-sized ports on a plane pair: Tier 2 and the
  AC levels' plane solve.
* **Penetration**: how the same inductance falls with frequency as the
  current moves to the facing surfaces of the two planes.
* **Parallel via pairs**: the inductance per millimetre of one, two and
  four pairs, against FYPA's sum over every pair of vias.
* **Capacitor mounting**: pads, traces, vias and a plane pair, shorted
  between the planes a few millimetres away, against FYPA's Tier 1 terms
  plus its Tier 2 plane solve.
* **One plane**: the same pads, traces and vias over an infinite plane, which
  ``studies/mount_surface_check.py`` also solves by another method. It
  settles how a barrel has to be joined to a sheet.

How the current is made comparable. FYPA's models are for current on the
surface of the copper. The references therefore use copper 1 um thick at
10 GHz, so that resistance and the depth of the current play no part and
only the external inductance is left, except in the penetration case, which
is about exactly that and uses real 35 um copper.

FastHenry is not needed to run the tests. Its answers are stored, with the
program's version and the size of each model, in
``studies/fasthenry_reference.json``:

    python studies/fasthenry_cases.py                  # FYPA against the stored answers
    python studies/fasthenry_cases.py --run-fasthenry  # solve again and store
    python studies/fasthenry_cases.py --run-fasthenry blind  # only the groups named

The ``blind``, ``unseen`` and ``fresh`` groups were each chosen after a change
to FYPA's model, and its answers for them written down before FastHenry was run
on them. Only ``fresh`` came after the last one, the current spreading over the
pads, so that is the honest test of it.

``--run-fasthenry`` needs ``C:\\fasthenry\\bin\\fasthenry.exe``, or the path
in the environment variable ``FASTHENRY_EXE``. docs/validation.md says how
that program was built.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402
import shapely  # noqa: E402
from shapely.geometry import Point, box  # noqa: E402
from shapely.ops import unary_union  # noqa: E402

from fypa.acpdn.cavity import (  # noqa: E402
    Physics,
    PortSpec,
    build_cavity,
    rectangular_cavity_loop_l,
)
from fypa.caploop.constants import MU0_H_PER_MM, CapLoopSettings  # noqa: E402
from fypa.caploop.identify import (  # noqa: E402
    CapInstance,
    CavityRef,
    EscapeVia,
    _SurfaceCopper,
    _with_runs,
)
from fypa.caploop.partial import (  # noqa: E402
    microstrip_h_per_mm,
    via_group_loop_h,
)
from fypa.caploop.sheet import sheet_loop_h
from fypa.caploop.tier1 import (  # noqa: E402
    Tier1Result,
    _branches,
    mounted_inductance,
)
from fypa.caploop.tier2_fem import (  # noqa: E402
    _make_port,
    _via_radius,
    sheet_coefficient,
    solve_cavity_matrix,
)
from pdnsolver import problem as P  # noqa: E402

REFERENCE = Path(__file__).with_name("fasthenry_reference.json")
SIGMA_S_PER_MM = 5.8e4
THIN_MM = 1e-3
F_SURFACE_HZ = 1e10

# Marks, set before any comparison was run (docs/validation.md).
TOL_CALIBRATION = 0.01
TOL_CONVERGED = 0.02
TOL_SPREADING = 0.05
TOL_VIA_PAIR = 0.05
TOL_PARALLEL = 0.20
TOL_MOUNT = 0.25

_COS45 = math.sqrt(0.5)
# Eight points round a barrel, in units of its radius.
RING = ((1.0, 0.0), (_COS45, _COS45), (0.0, 1.0), (-_COS45, _COS45),
        (-1.0, 0.0), (-_COS45, -_COS45), (0.0, -1.0), (_COS45, -_COS45))
# A square bar's self geometric mean distance is 0.4470 x its side. Eight
# bars on a ring of radius r stand for a hollow barrel of radius r when each
# has a mean distance of r / 8.
RING_BAR = 1.0 / (8.0 * 0.44705)


# ---------------------------------------------------------------- FastHenry

def fasthenry_exe() -> Path | None:
    for cand in (os.environ.get("FASTHENRY_EXE"),
                 r"C:\fasthenry\bin\fasthenry.exe"):
        if cand and Path(cand).is_file():
            return Path(cand)
    return None


# Each grid case is solved on three grids of one family: ``s`` scales the
# finest cell and the largest cell, and the growth between cells follows. The
# finest grid is the reference, and the last change says how settled it is.
SPREAD_GRIDS = (0.7, 0.5, 0.35)
MOUNT_GRIDS = (1.0, 0.7, 0.5)
ONE_PLANE_GRIDS = (0.7, 0.5, 0.35)
# Iterative, with the preconditioner that suits these grids. A direct solve
# (LU) agrees within 0.01 % and is kept for two grids as a check on it.
ITER = ("-p", "posdef")
LU = ("-s", "ludecomp", "-m", "direct")


def on_grids(model: Callable[[float], Model],
             grids: tuple[float, ...]) -> dict:
    ph, count = [], []
    for s in grids:
        m = model(s)
        ph.append(m.inductance(options=ITER) * 1e12)
        count.append(m.filaments)
    return {"grids": list(grids), "ph": ph, "filaments": count}


def graded(required: Iterable[float], lo: float, hi: float, h0: float,
           h_max: float, growth: float) -> np.ndarray:
    """Grid lines through every required position, ``h0`` apart beside one
    and growing away from it."""
    pts = sorted({round(p, 6) for p in required if lo < p < hi} | {lo, hi})
    out = [pts[0]]
    for a, b in zip(pts, pts[1:]):
        gap = b - a
        steps: list[float] = []
        h = min(h0, gap)
        while True:
            total = 2.0 * sum(steps)
            if total + h >= gap:
                break
            steps.append(h)
            h = min(h * growth, h_max)
        # The middle takes one cell when that is not much larger than its
        # neighbours; everything is then scaled to fit.
        middle = [h] if gap - 2.0 * sum(steps) > 0.4 * h or not steps else []
        cells = np.array([*steps, *middle, *steps[::-1]])
        out.extend(a + np.cumsum(cells * (gap / cells.sum())))
    return np.asarray(out)


def in_disc(xs: np.ndarray, ys: np.ndarray, cx: float, cy: float,
            r: float) -> np.ndarray:
    """Which grid nodes lie within ``r`` of a point."""
    return np.add.outer((xs - cx) ** 2, (ys - cy) ** 2) <= (r + 2e-6) ** 2


def ring_on(ids: dict[tuple[int, int], int], gx: np.ndarray, gy: np.ndarray,
            cx: float, cy: float, r: float) -> list[int]:
    """A sheet's own nodes at the eight points of a barrel."""
    return [ids[int(np.argmin(abs(gx - cx - r * p))),
                int(np.argmin(abs(gy - cy - r * q)))] for p, q in RING]


class Model:
    """Conductors as FastHenry segments. Lengths in millimetres."""

    def __init__(self, sigma: float = SIGMA_S_PER_MM) -> None:
        self.sigma = sigma
        self.nodes: list[str] = []
        self.segments: list[str] = []
        self.ties: list[list[int]] = []
        self.ports: list[tuple[int, int]] = []
        self.filaments = 0

    def node(self, x: float, y: float, z: float) -> int:
        # Rounded to a nanometre: a barrel must be exactly square to the
        # sheets it lands on, or FastHenry takes the two as overlapping.
        k = len(self.nodes)
        self.nodes.append(f"N{k} x={x:.6f} y={y:.6f} z={z:.6f}")
        return k

    def bar(self, a: int, b: int, w: float, h: float,
            across: tuple[float, float, float], nh: int = 1, nw: int = 1,
            ) -> None:
        self.segments.append(
            f"E{len(self.segments)} N{a} N{b} w={w:.9g} h={h:.9g} "
            f"nwinc={nw} nhinc={nh} rw=1 rh=1 "
            "wx={:g} wy={:g} wz={:g}".format(*across))
        self.filaments += nh * nw

    def tie(self, nodes: Iterable[int]) -> None:
        nodes = list(nodes)
        if len(nodes) > 1:
            self.ties.append(nodes)

    def port(self, a: int, b: int) -> None:
        self.ports.append((a, b))

    def sheet(self, xs: np.ndarray, ys: np.ndarray, z: float,
              copper: Callable[[float, float], bool],
              t: float = THIN_MM, nh: int = 1,
              discs: Iterable[tuple[float, float, float]] = (),
              end_x: float | None = None) -> dict[tuple[int, int], int]:
        """A flat sheet of copper as a grid of bars along x and y. A bar is
        as wide as the half cells of copper beside it. The nodes in each of
        ``discs`` (x, y, radius) are tied into one: the end of a barrel. So
        are those on the line ``end_x``: the face of a port."""
        nx, ny = len(xs), len(ys)
        cell = np.zeros((nx + 1, ny + 1), dtype=bool)    # padded by one
        for i in range(nx - 1):
            for j in range(ny - 1):
                cell[i + 1, j + 1] = copper(0.5 * (xs[i] + xs[i + 1]),
                                            0.5 * (ys[j] + ys[j + 1]))
        dx = np.concatenate([[0.0], np.diff(xs), [0.0]])
        dy = np.concatenate([[0.0], np.diff(ys), [0.0]])
        ids: dict[tuple[int, int], int] = {}
        disc = np.full((nx, ny), -1)
        for k, (cx, cy, rad) in enumerate(discs):
            disc[in_disc(xs, ys, cx, cy, rad)] = k
        if end_x is not None:
            disc[abs(xs - end_x) < 1e-6, :] = disc.max() + 1

        def at(i: int, j: int) -> int:
            if (i, j) not in ids:
                ids[i, j] = self.node(xs[i], ys[j], z)
            return ids[i, j]

        for i in range(nx - 1):
            for j in range(ny):
                w = 0.5 * (dy[j] * cell[i + 1, j]
                           + dy[j + 1] * cell[i + 1, j + 1])
                if w > 0.0 and not disc[i, j] == disc[i + 1, j] >= 0:
                    self.bar(at(i, j), at(i + 1, j), w, t, (0, 1, 0), nh)
        for i in range(nx):
            for j in range(ny - 1):
                w = 0.5 * (dx[i] * cell[i, j + 1]
                           + dx[i + 1] * cell[i + 1, j + 1])
                if w > 0.0 and not disc[i, j] == disc[i, j + 1] >= 0:
                    self.bar(at(i, j), at(i, j + 1), w, t, (1, 0, 0), nh)
        for k in range(disc.max() + 1):
            self.tie([ids[i, j] for i, j in zip(*np.nonzero(disc == k))
                      if (i, j) in ids])
        return ids

    def ring(self, x: float, y: float, r: float, z: float) -> list[int]:
        out = [self.node(x + r * a, y + r * b, z) for a, b in RING]
        self.tie(out)
        return out

    def barrel(self, top: list[int], bottom: list[int], r: float) -> None:
        side = r * RING_BAR
        for a, b in zip(top, bottom):
            self.bar(a, b, side, side, (1, 0, 0))

    def text(self, freqs: Iterable[float]) -> str:
        freqs = list(freqs)
        fmin, fmax = min(freqs), max(freqs)
        ndec = 1.0 if len(freqs) == 1 else \
            (len(freqs) - 1) / math.log10(fmax / fmin)
        lines = ["* made by studies/fasthenry_cases.py", ".units mm",
                 f".default sigma={self.sigma:.9g}", *self.nodes,
                 *self.segments]
        for group in self.ties:
            # Short lines: the reader has a limit on length.
            for k in range(1, len(group)):
                lines.append(f".equiv N{group[0]} N{group[k]}")
        lines += [f".external N{a} N{b}" for a, b in self.ports]
        lines += [f".freq fmin={fmin:.9g} fmax={fmax:.9g} ndec={ndec:.9g}",
                  ".end", ""]
        return "\n".join(lines)

    def solve(self, freqs: Iterable[float] = (F_SURFACE_HZ,),
              options: tuple[str, ...] = ()) -> list[tuple[float, complex]]:
        """``(frequency, impedance)`` of the first port."""
        exe = fasthenry_exe()
        if exe is None:
            raise RuntimeError("FastHenry is not installed")
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "case.inp").write_text(self.text(freqs),
                                               encoding="ascii")
            run = subprocess.run([str(exe), "case.inp", *options], cwd=td,
                                 capture_output=True, text=True,
                                 errors="replace", check=False)
            out = Path(td) / "Zc.mat"
            if run.returncode or not out.is_file() \
                    or "warning" in run.stderr.lower():
                raise RuntimeError(
                    f"FastHenry failed ({run.returncode}):\n"
                    + run.stdout[-1500:] + run.stderr[-500:])
            text = out.read_text(encoding="ascii", errors="replace")
        found = []
        for m in re.finditer(
                r"frequency = (\S+) \d+ x \d+\s+(\S+)\s+([-+]\S+?)j", text):
            found.append((float(m[1]), complex(float(m[2]), float(m[3]))))
        if not found:
            raise RuntimeError("FastHenry wrote no impedance:\n" + text[:500])
        return found

    def inductance(self, freq: float = F_SURFACE_HZ,
                   options: tuple[str, ...] = ()) -> float:
        (f, z), = self.solve((freq,), options)
        return z.imag / (2.0 * math.pi * f)


# -------------------------------------------------------------- calibration

def bar_formula(length: float, w: float, h: float) -> float:
    """Partial self inductance (H) of a straight bar with uniform current,
    from the bar's geometric and arithmetic mean distances (Grover)."""
    g = 0.22313 * (w + h)
    return MU0_H_PER_MM / (2 * math.pi) * length * (
        math.log(2 * length / g) - 1.0 + g / length)


def parallel_formula(length: float, w: float, d: float) -> float:
    """Loop inductance (H) of two parallel square bars ``d`` apart, ends
    left out: twice the self less twice the mutual inductance."""
    mutual = MU0_H_PER_MM / (2 * math.pi) * length * (
        math.asinh(length / d) - math.sqrt(1 + (d / length) ** 2)
        + d / length)
    return 2 * (bar_formula(length, w, w) - mutual)


def rectangle_formula(a: float, b: float, w: float) -> float:
    """Inductance (H) of a rectangular loop of square bar, as the four
    sides' self inductances less the mutuals of opposite sides."""
    def pair(length: float, d: float) -> float:
        return parallel_formula(length, w, d)
    return pair(a, b) + pair(b, a)


def _cal_bar() -> float:
    m = Model()
    m.bar(m.node(0, 0, 0), m.node(10, 0, 0), 0.5, 0.1, (0, 1, 0), nh=3, nw=5)
    m.port(0, 1)
    return m.inductance(1.0)


def _cal_parallel() -> float:
    m = Model()
    a = [m.node(0, 0, 0), m.node(20, 0, 0)]
    b = [m.node(0, 1, 0), m.node(20, 1, 0)]
    m.bar(a[0], a[1], 0.1, 0.1, (0, 1, 0))
    m.bar(b[0], b[1], 0.1, 0.1, (0, 1, 0))
    m.tie([a[1], b[1]])
    m.port(a[0], b[0])
    return m.inductance(1.0)


def _cal_rectangle() -> float:
    m = Model()
    n = [m.node(0, 0, 0), m.node(10, 0, 0), m.node(10, 6, 0), m.node(0, 6, 0),
         m.node(0, 0, 0)]
    for i in range(4):
        m.bar(n[i], n[i + 1], 0.05, 0.05,
              (0, 1, 0) if i % 2 == 0 else (1, 0, 0))
    m.port(n[0], n[4])
    return m.inductance(1.0)


CALIBRATION = {
    "bar": (_cal_bar, lambda: bar_formula(10, 0.5, 0.1),
            "Straight bar 10 x 0.5 x 0.1 mm, partial self inductance"),
    "parallel": (_cal_parallel, lambda: parallel_formula(20, 0.1, 1.0),
                 "Two 0.1 mm square bars 20 mm long, 1 mm apart"),
    "rectangle": (_cal_rectangle, lambda: rectangle_formula(10, 6, 0.05),
                  "Rectangular loop 10 x 6 mm of 0.05 mm square bar"),
    "barrels": (lambda: barrels_per_mm(((0.0, 0.0),), ((1.0, 0.0),), 0.15),
                lambda: MU0_H_PER_MM / math.pi * math.acosh(1.0 / 0.3),
                "Two 0.3 mm barrels 1 mm apart, per mm of a long pair"),
}


# ------------------------------------------------------- parallel via pairs

def _barrel_group(rail, ret, r: float, length: float, bars: int) -> float:
    """Loop inductance of the groups ``rail`` and ``ret`` of barrels, each
    group tied at both ends and the two groups joined at the far end. Each
    barrel is a ring of ``bars`` square bars with the same mean radius."""
    turn = 2.0 * math.pi * np.arange(bars) / bars
    side = r / (bars * 0.44705)
    m = Model()
    top: list[list[int]] = [[], []]
    far: list[int] = []
    for k, group in enumerate((rail, ret)):
        for x, y in group:
            a, b = ([m.node(x + r * math.cos(t), y + r * math.sin(t), z)
                     for t in turn] for z in (0.0, length))
            for p, q in zip(a, b):
                m.bar(p, q, side, side, (1, 0, 0))
            top[k] += a
            far += b
    m.tie(top[0])
    m.tie(top[1])
    m.tie(far)
    m.port(top[0][0], top[1][0])
    return m.inductance()


def barrels_per_mm(rail, ret, r: float, bars: int = 8,
                   lengths: tuple[float, float] = (40.0, 60.0)) -> float:
    """Inductance per millimetre of a long group: the difference between two
    lengths, which leaves out what the open ends add."""
    lo, hi = lengths
    return (_barrel_group(rail, ret, r, hi, bars)
            - _barrel_group(rail, ret, r, lo, bars)) / (hi - lo)


@dataclass(frozen=True)
class ParallelCase:
    name: str
    title: str
    rail: tuple[tuple[float, float], ...]
    ret: tuple[tuple[float, float], ...]
    r: float = 0.15

    def reference(self) -> dict:
        coarse = barrels_per_mm(self.rail, self.ret, self.r)
        fine = barrels_per_mm(self.rail, self.ret, self.r, bars=16)
        return {"ph_per_mm_coarse": coarse * 1e12,
                "ph_per_mm_fine": fine * 1e12}

    def fypa_ph_per_mm(self) -> float:
        """As FYPA works out a device's vias."""
        return 1e12 * via_group_loop_h(
            [(x, y, self.r) for x, y in self.rail],
            [(x, y, self.r) for x, y in self.ret], 1.0)


PARALLEL = (
    ParallelCase("one", "One pair, 1 mm apart", ((0, 0),), ((1, 0),)),
    ParallelCase("one_wide", "One pair, 2 mm apart", ((0, 0),), ((2, 0),)),
    ParallelCase("two_tight", "Two pairs 0.5 mm apart, 1 mm across",
                 ((0, 0), (0, 0.5)), ((1, 0), (1, 0.5))),
    ParallelCase("two", "Two pairs 1 mm apart, 1 mm across",
                 ((0, 0), (0, 1)), ((1, 0), (1, 1))),
    ParallelCase("two_wide", "Two pairs 2 mm apart, 1 mm across",
                 ((0, 0), (0, 2)), ((1, 0), (1, 2))),
    ParallelCase("four", "Four pairs 0.5 mm apart, 1 mm across",
                 tuple((0, 0.5 * i) for i in range(4)),
                 tuple((1, 0.5 * i) for i in range(4))),
)
PARALLEL_BLIND = (
    ParallelCase("chequer", "Four vias of 0.2 mm in a square, nets in turn",
                 ((0, 0), (0.8, 0.8)), ((0.8, 0), (0, 0.8)), r=0.1),
    ParallelCase("three_to_one", "Three 0.2 mm vias round one return via",
                 ((-0.8, 0), (0, 0.8), (1.6, 0)), ((0, 0),), r=0.1),
)


# ---------------------------------------------------------- spreading

@dataclass(frozen=True)
class SpreadCase:
    """Two barrels of radius ``r`` between the planes, ``sep`` apart in the
    middle of a ``board`` plane pair ``h`` apart."""
    name: str
    title: str
    r: float
    sep: float
    h: float = 0.1
    board: tuple[float, float] = (30.0, 20.0)

    def lines(self, s: float) -> tuple[np.ndarray, np.ndarray]:
        a, b = self.board
        off = [self.r * c for c in (-1, -_COS45, 0, _COS45, 1)]
        centres = (-self.sep / 2, self.sep / 2)
        xs = graded([c + o for c in centres for o in off], -a / 2, a / 2,
                    s * self.r, 2.5 * s, 1.9 ** s)
        ys = graded(off, -b / 2, b / 2, s * self.r, 2.5 * s, 1.9 ** s)
        return xs, ys

    def model(self, s: float, t: float = THIN_MM, nh: int = 1) -> Model:
        xs, ys = self.lines(s)
        centres = (-self.sep / 2, self.sep / 2)
        m = Model()
        # Facing surfaces h apart: the copper is outside that.
        discs = [(c, 0.0, self.r) for c in centres]
        top = m.sheet(xs, ys, self.h + t / 2, lambda x, y: True, t, nh, discs)
        bot = m.sheet(xs, ys, -t / 2, lambda x, y: True, t, nh, discs)

        def ring_on(ids, cx: float) -> list[int]:
            return [ids[int(np.argmin(abs(xs - cx - self.r * p))),
                        int(np.argmin(abs(ys - self.r * q)))]
                    for p, q in RING]
        # Far barrel: a short from plane to plane.
        m.barrel(ring_on(top, centres[1]), ring_on(bot, centres[1]), self.r)
        # Near barrel: the same, with the port at its top.
        head = m.ring(centres[0], 0.0, self.r, self.h + t / 2)
        m.barrel(head, ring_on(bot, centres[0]), self.r)
        m.port(ring_on(top, centres[0])[0], head[0])
        return m

    def reference(self) -> dict:
        return on_grids(self.model, SPREAD_GRIDS)

    def flat_network_ph(self, s: float) -> float:
        """The same grid solved as a flat network, each bar an inductance
        ``mu0 h x length / width``: what FastHenry's grid would give if the
        planes were infinitely close. Its exact answer is known (the cavity
        double sum), so it measures the error of the grid alone."""
        import scipy.sparse as sp
        from scipy.sparse.linalg import spsolve
        xs, ys = self.lines(s)
        nx, ny = len(xs), len(ys)

        def half(v: np.ndarray) -> np.ndarray:
            d = np.concatenate([[0.0], np.diff(v), [0.0]])
            return 0.5 * (d[1:] + d[:-1])
        n = np.arange(nx * ny).reshape(nx, ny)
        gx = half(ys)[None, :] / np.diff(xs)[:, None]
        gy = half(xs)[:, None] / np.diff(ys)[None, :]
        i = np.concatenate([n[:-1].ravel(), n[:, :-1].ravel()])
        j = np.concatenate([n[1:].ravel(), n[:, 1:].ravel()])
        for k, cx in enumerate((-self.sep / 2, self.sep / 2)):
            disc = n[in_disc(xs, ys, cx, 0.0, self.r)]
            i[np.isin(i, disc)] = nx * ny + k
            j[np.isin(j, disc)] = nx * ny + k
        g = np.where(i == j, 0.0, np.concatenate([gx.ravel(), gy.ravel()]))
        size = nx * ny + 2
        adj = sp.coo_matrix((np.r_[g, g], (np.r_[i, j], np.r_[j, i])),
                            (size, size)).tocsr()
        lap = sp.diags(np.asarray(adj.sum(axis=1)).ravel()) - adj
        keep = np.flatnonzero(np.asarray(adj.sum(axis=1)).ravel() > 0)
        near, far = nx * ny, nx * ny + 1
        keep = keep[keep != far]
        rhs = np.zeros(keep.size)
        rhs[keep == near] = 1.0
        x = spsolve(lap.tocsr()[keep][:, keep].tocsc(), rhs)
        return float(MU0_H_PER_MM * self.h * x[keep == near][0] * 1e12)

    def double_sum_ph(self) -> float:
        a, b = self.board
        return rectangular_cavity_loop_l(
            a, b, self.h, (a / 2 - self.sep / 2, b / 2),
            (a / 2 + self.sep / 2, b / 2), self.r) * 1e12

    def fypa_tier2_ph(self) -> float:
        a, b = self.board
        sheet = P.Layer(shape=_multi(box(-a / 2, -b / 2, a / 2, b / 2)),
                        name="cavity", conductance=sheet_coefficient(self.h))
        near = _make_port("near", [(-self.sep / 2, 0.0)], self.r, sheet.shape)
        far = _make_port("far", [(self.sep / 2, 0.0)], self.r, sheet.shape)
        return float(solve_cavity_matrix(sheet, [near], far)[0, 0]) * 1e12

    def fypa_ac_ph(self, freq: float | None = None,
                   accuracy: str = "balanced", t: float = 0.035) -> float:
        """The AC levels' plane solve: static field, with the surface
        impedance of ``t`` thick planes at ``freq`` (left out when None)."""
        a, b = self.board
        phys = Physics(h_mm=self.h, t_rail_mm=t, t_return_mm=t)
        model = build_cavity(
            box(-a / 2, -b / 2, a / 2, b / 2), phys,
            [PortSpec("near", ((-self.sep / 2, 0.0),), self.r),
             PortSpec("far", ((self.sep / 2, 0.0),), self.r)],
            accuracy=accuracy, level="quasi")
        g = model.g0
        loop = float(g[0, 0] + g[1, 1] - 2 * g[0, 1])
        if freq is None:
            per_square = MU0_H_PER_MM * self.h
        else:
            w = 2 * math.pi * freq
            per_square = float(phys.series(np.array([w]))[0].imag) / w
        return per_square * loop * 1e12


def _multi(shape):
    from shapely.geometry import MultiPolygon
    return shape if shape.geom_type == "MultiPolygon" else MultiPolygon([shape])


SPREAD = (
    SpreadCase("small_ports", "0.15 mm ports 10 mm apart", 0.15, 10.0),
    SpreadCase("large_ports", "0.4 mm ports 10 mm apart", 0.40, 10.0),
    SpreadCase("near_ports", "0.15 mm ports 3 mm apart", 0.15, 3.0),
    SpreadCase("thick", "0.15 mm ports 10 mm apart, 0.5 mm dielectric",
               0.15, 10.0, h=0.5),
)

PENETRATION = SpreadCase("penetration", "0.4 mm ports, 35 um copper",
                         0.40, 10.0)
PENETRATION_HZ = (1e4, 1e6, 1e7, 1e8)


def penetration_reference() -> dict:
    """Inductance with 35 um copper over frequency. The grid is coarse; what
    is used is its ratio to the same grid with current on the surface."""
    surface = PENETRATION.model(1.0).inductance(options=ITER)
    out: dict = {"surface_ph": surface * 1e12, "hz": list(PENETRATION_HZ)}
    for name, nh in (("coarse", 4), ("fine", 7)):
        m = PENETRATION.model(1.0, t=0.035, nh=nh)
        z = m.solve(PENETRATION_HZ, ITER)
        out[f"ph_{name}"] = [v.imag / (2 * math.pi * f) * 1e12 for f, v in z]
        out[f"filaments_{name}"] = m.filaments
    return out


# ------------------------------------------------------ capacitor mounting

SHORT_X, SHORT_R = 8.0, 0.4
MOUNT_BOARD = (-6.0, 14.0, -7.0, 7.0)
DRILL_MM, LAND_MM, ANTIPAD_R = 0.3, 0.5, 0.35


@dataclass(frozen=True)
class MountCase:
    """A two-pad capacitor over a plane pair. The rail pad is on the left.
    Its vias stop on the upper plane; the return vias go through a clearance
    in it to the lower one. The planes are shorted ``SHORT_X`` mm away."""
    name: str
    title: str
    pad: tuple[float, float]          # along x, along y
    gap: float                        # between the pads' inner edges
    via_x: float                      # +/- this
    via_y: tuple[float, ...]
    trace: float                      # width; 0 when no trace is needed
    depth: float                      # pads to the upper plane
    h: float = 0.1

    @property
    def r(self) -> float:
        return DRILL_MM / 2

    @property
    def pad_x(self) -> float:
        return self.gap / 2 + self.pad[0] / 2

    def top_copper(self):
        """The right half of the top copper: half of a flat strip standing
        for the capacitor, the pad, the trace and the via land."""
        lp, wp = self.pad
        shapes = [box(0.0, -wp / 2, self.gap / 2, wp / 2),
                  box(self.gap / 2, -wp / 2, self.gap / 2 + lp, wp / 2)]
        for vy in self.via_y:
            shapes.append(box(self.via_x - LAND_MM / 2, vy - LAND_MM / 2,
                              self.via_x + LAND_MM / 2, vy + LAND_MM / 2))
            if self.trace:
                w = self.trace / 2
                if self.via_x > self.gap / 2 + lp:    # off its end
                    shapes.append(box(self.pad_x, vy - w, self.via_x, vy + w))
                elif abs(vy) > 1e-9:      # beside the pad
                    shapes.append(box(self.via_x - w, min(0.0, vy),
                                      self.via_x + w, max(0.0, vy)))
        return shapes

    def top_sheets(self, m: Model, s: float, z: float, tied: bool = False
                   ) -> list[tuple[int, list[list[int]]]]:
        """Both halves of the top copper at height ``z``, left then right:
        a node of the port's face, and the ring of nodes at each via. With
        ``tied`` the grid nodes within a barrel are joined into one."""
        r = self.r
        rects = self.top_copper()
        edges_x = sorted({v for b in rects for v in (b.bounds[0], b.bounds[2])})
        edges_y = sorted({v for b in rects for v in (b.bounds[1], b.bounds[3])})
        off = [r * c for c in (-1, -_COS45, 0, _COS45, 1)]
        h0, growth = 1.4 * s, 2.0 ** s
        tx = graded([*edges_x, *(self.via_x + o for o in off)], 0.0,
                    edges_x[-1], h0 * r, 0.25 * s, growth)
        ty = graded([*edges_y, *(vy + o for vy in self.via_y for o in off)],
                    edges_y[0], edges_y[-1], h0 * r, 0.25 * s, growth)

        def copper(x: float, y: float) -> bool:
            return any(b.bounds[0] < x < b.bounds[2]
                       and b.bounds[1] < y < b.bounds[3] for b in rects)
        out = []
        for sign in (-1, +1):
            # Mirrored copies of one half, joined only through the port.
            gx = np.sort(sign * tx)
            ids = m.sheet(gx, ty, z, lambda x, y, s=sign: copper(s * x, y),
                          discs=[(sign * self.via_x, vy, r)
                                 for vy in self.via_y] if tied else [],
                          end_x=0.0)
            face = int(np.argmin(abs(gx)))
            out.append((next(n for (i, _), n in ids.items() if i == face),
                        [ring_on(ids, gx, ty, sign * self.via_x, vy, r)
                         for vy in self.via_y]))
        return out

    def one_plane_model(self, s: float, tied: bool) -> Model:
        """The top copper and its barrels over one infinite plane: with the
        mirror image in the plane's place, whose inductance is twice that."""
        m = Model()
        top = self.top_sheets(m, s, 0.0, tied)
        image = self.top_sheets(m, s, -2.0 * self.depth, tied)
        for (_, above), (_, below) in zip(top, image):
            for a, b in zip(above, below):
                m.barrel(a, b, self.r)
        m.tie([face for face, _ in image])
        m.port(top[0][0], top[1][0])
        return m

    def one_plane_reference(self) -> dict:
        out: dict = {"grids": list(ONE_PLANE_GRIDS)}
        for name, tied in (("ph_tied", True), ("ph", False)):
            models = [self.one_plane_model(s, tied) for s in ONE_PLANE_GRIDS]
            out[name] = [0.5e12 * m.inductance(options=ITER) for m in models]
            out["filaments"] = [m.filaments for m in models]
        return out

    def model(self, s: float) -> Model:
        r = self.r
        h0, h_max, growth = 1.4 * s, 2.5 * s, 2.0 ** s
        x0, x1, y0, y1 = MOUNT_BOARD
        off = [r * c for c in (-1, -_COS45, 0, _COS45, 1)]
        soff = [SHORT_R * c for c in (-1, -_COS45, 0, _COS45, 1)]
        hole = [-ANTIPAD_R, ANTIPAD_R]
        xs = graded([s * self.via_x + o for s in (-1, 1) for o in off + hole]
                    + [SHORT_X + o for o in soff], x0, x1, h0 * r, h_max,
                    growth)
        ys = graded([vy + o for vy in self.via_y for o in off + hole] + soff,
                    y0, y1, h0 * r, h_max, growth)
        z1, z2 = -self.depth, -self.depth - self.h

        def with_holes(sx: float):
            def copper(x: float, y: float) -> bool:
                return all(math.hypot(x - sx * self.via_x, y - vy) > ANTIPAD_R
                           for vy in self.via_y)
            return copper

        m = Model()
        short = (SHORT_X, 0.0, SHORT_R)
        # Only the far short is tied into a disc. A capacitor's via meets each
        # sheet at the eight points of its ring and the sheet goes on across
        # it: tied, the current would cross the barrel's width for nothing.
        upper = m.sheet(xs, ys, z1, with_holes(+1), discs=[short])
        lower = m.sheet(xs, ys, z2, with_holes(-1), discs=[short])
        m.barrel(ring_on(upper, xs, ys, SHORT_X, 0.0, SHORT_R),
                 ring_on(lower, xs, ys, SHORT_X, 0.0, SHORT_R), SHORT_R)

        halves = self.top_sheets(m, s, 0.0)
        for sign, ids_below, (_, rings) in zip((-1, +1), (upper, lower),
                                               halves):
            for vy, ring in zip(self.via_y, rings):
                m.barrel(ring, ring_on(ids_below, xs, ys, sign * self.via_x,
                                       vy, r), r)
        m.port(halves[0][0], halves[1][0])
        return m

    def reference(self) -> dict:
        out = on_grids(self.model, MOUNT_GRIDS)
        out["ph_body"] = strip_ph_per_mm(self.pad[1], self.depth) * self.gap
        return out

    # --- FYPA

    def instance(self) -> CapInstance:
        """What FYPA's capacitor search records for this layout."""
        lp, wp = self.pad

        def vias(sign: int) -> tuple[EscapeVia, ...]:
            pad = box(self.gap / 2, -wp / 2, self.gap / 2 + lp, wp / 2)
            found = tuple(EscapeVia(
                via_index=k, x_mm=sign * self.via_x, y_mm=vy,
                dist_mm=math.hypot(self.via_x - self.pad_x, vy),
                escape_mm=pad.distance(Point(self.via_x, vy)),
                drill_mm=DRILL_MM, span=(1, 2, 3))
                for k, vy in enumerate(self.via_y))
            # Where each run starts and how wide its copper is, found in the
            # drawn copper as on a real board.
            half = unary_union(self.top_copper())
            if sign < 0:
                half, pad = (shapely.transform(g, lambda c: c * (-1.0, 1.0))
                             for g in (half, pad))
            board: Any = SimpleNamespace(tracks=(), vias=[
                SimpleNamespace(diameter_mm=LAND_MM)] * len(self.via_y))
            return _with_runs(found, [pad], board,
                              _SurfaceCopper(board, {(1, 0): half}), 1, {0})
        return CapInstance(
            component_index=0, designator="C1", source_designator="C1",
            footprint="C_0402", package="0402", center_xy=(0.0, 0.0),
            mount_layer_id=1, rail_net="V", return_net="GND", rail_group="V",
            pads_rail=(0,), pads_return=(1,), pad_width_rail_mm=min(lp, wp),
            pad_width_return_mm=min(lp, wp), vias_rail=vias(-1),
            vias_return=vias(1),
            cavity=CavityRef(2, 3, "V", "GND", self.depth,
                             self.depth + self.h, self.h, self.depth, True),
            capacitance_f=1e-7, voltage_rating_v=None, design_voltage_v=None,
            target_label="U1",
            target_pins=({"x_mm": SHORT_X, "y_mm": 0.0, "layer_id": 1},),
            target_pins_n=(), target_is_override=False, flags=(),
            body_ends=((-self.gap / 2, 0.0), (self.gap / 2, 0.0)),
            body_width_mm=wp, pad_outlines=self.pad_outlines())

    def pad_outlines(self):
        x0, x1, y = self.gap / 2, self.gap / 2 + self.pad[0], self.pad[1] / 2
        return tuple((tuple((s * a, b) for a, b in
                            ((x0, -y), (x1, -y), (x1, y), (x0, y))),)
                     for s in (-1, 1))

    def fypa(self) -> dict:
        cap, settings = self.instance(), CapLoopSettings()
        t1: Tier1Result = mounted_inductance(cap, settings)
        x0, x1, y0, y1 = MOUNT_BOARD
        board = box(x0, y0, x1, y1)
        for v in cap.vias_rail + cap.vias_return:
            board = board.difference(Point(v.x_mm, v.y_mm).buffer(ANTIPAD_R))
        sheet = P.Layer(shape=_multi(board), name="cavity",
                        conductance=sheet_coefficient(self.h))
        all_vias = cap.vias_rail + cap.vias_return
        near = _make_port("C1", [(v.x_mm, v.y_mm) for v in all_vias],
                          _via_radius(all_vias, settings), sheet.shape)
        far = _make_port("U1", [(SHORT_X, 0.0)], SHORT_R, sheet.shape)
        spread = float(solve_cavity_matrix(sheet, [near], far)[0, 0])
        escape = t1.escape_rail_h + t1.escape_return_h
        return {"escape_ph": escape * 1e12, "vias_ph": t1.via_loop_h * 1e12,
                "spread_ph": spread * 1e12,
                "total_ph": (escape + t1.via_loop_h + spread) * 1e12}


    def fypa_one_plane_ph(self) -> float:
        """FYPA's escape and via terms with no plane pair, and the
        capacitor's strip put back."""
        cap = self.instance()
        assert cap.body_ends is not None
        assert cap.pad_outlines is not None
        loop = sheet_loop_h(
            _branches(cap.vias_rail, cap.body_ends[0], cap.pad_width_rail_mm,
                      True),
            _branches(cap.vias_return, cap.body_ends[1],
                      cap.pad_width_return_mm, True),
            cap.pad_outlines, ([v.land_mm for v in cap.vias_rail],
                               [v.land_mm for v in cap.vias_return]),
            cap.body_ends, self.pad[1], self.depth)
        assert loop is not None
        return 1e12 * (loop.total_h + self.gap * microstrip_h_per_mm(
            self.pad[1], self.depth))


def strip_ph_per_mm(width: float, depth: float) -> float:
    """External inductance per millimetre of a flat strip over a wide plane
    (FastHenry): the difference between two lengths."""
    def loop(length: float) -> float:
        m = Model()
        half = max(6 * depth, 2 * width)
        ys = graded([-width / 2, 0.0, width / 2], -half, half, width / 10,
                    width / 2, 1.5)
        inner = ys[(ys > -width / 2 - 1e-9) & (ys < width / 2 + 1e-9)]
        ends = []
        for z, rows in ((0.0, inner), (-depth, ys)):
            near, far = [], []
            mid = np.concatenate([[rows[0]], 0.5 * (rows[1:] + rows[:-1]),
                                  [rows[-1]]])
            for j, y in enumerate(rows):
                a, b = m.node(0, y, z), m.node(length, y, z)
                m.bar(a, b, mid[j + 1] - mid[j], THIN_MM, (0, 1, 0))
                near.append(a)
                far.append(b)
            m.tie(near)
            ends.append((near, far))
        m.tie(ends[0][1] + ends[1][1])
        m.port(ends[0][0][0], ends[1][0][0])
        return m.inductance()
    lo = 60 * max(depth, width)
    return (loop(1.5 * lo) - loop(lo)) / (0.5 * lo) * 1e12


_PAD, _GAP = (0.5, 0.5), 0.5          # an 0402
MOUNT = (
    MountCase("end_0.2", "0402, vias off the pad ends, planes 0.2 mm down",
              pad=_PAD, gap=_GAP, via_x=1.25, via_y=(0.0,), trace=0.5, depth=0.2),
    MountCase("end_0.5", "the same, planes 0.5 mm down",
              pad=_PAD, gap=_GAP, via_x=1.25, via_y=(0.0,), trace=0.5, depth=0.5),
    MountCase("end_1.0", "the same, planes 1.0 mm down",
              pad=_PAD, gap=_GAP, via_x=1.25, via_y=(0.0,), trace=0.5, depth=1.0),
    MountCase("long_0.2", "0402, 1 mm of 0.2 mm trace, planes 0.2 mm down",
              pad=_PAD, gap=_GAP, via_x=1.75, via_y=(0.0,), trace=0.2, depth=0.2),
    MountCase("side_0.2", "0402, vias beside the pads, planes 0.2 mm down",
              pad=_PAD, gap=_GAP, via_x=0.5, via_y=(0.65,), trace=0.5, depth=0.2),
    MountCase("in_pad_0.2", "0402, vias in the pads, planes 0.2 mm down",
              pad=_PAD, gap=_GAP, via_x=0.5, via_y=(0.0,), trace=0.0, depth=0.2),
    MountCase("in_pad_1.0", "the same, planes 1.0 mm down",
              pad=_PAD, gap=_GAP, via_x=0.5, via_y=(0.0,), trace=0.0, depth=1.0),
    MountCase("double_0.2", "0402, a via on both sides of each pad, 0.2 mm",
              pad=_PAD, gap=_GAP, via_x=0.5, via_y=(-0.65, 0.65), trace=0.5, depth=0.2),
    MountCase("double_1.0", "the same, planes 1.0 mm down",
              pad=_PAD, gap=_GAP, via_x=0.5, via_y=(-0.65, 0.65), trace=0.5, depth=1.0),
)
MOUNT_BLIND = (
    MountCase("0201_shallow", "0201, 0.15 mm trace off the pad ends",
              pad=(0.3, 0.3), gap=0.3, via_x=0.95, via_y=(0.0,), trace=0.15,
              depth=0.1, h=0.075),
    MountCase("0603_two_end", "0603, two vias off each pad's end",
              pad=(0.8, 0.95), gap=0.7, via_x=1.6, via_y=(-0.35, 0.35),
              trace=0.25, depth=0.3),
    MountCase("0603_in_pad", "0603, vias in the pads, thick dielectric",
              pad=(0.8, 0.95), gap=0.7, via_x=0.75, via_y=(0.0,), trace=0.0,
              depth=0.4, h=0.5),
    MountCase("0805_beside", "0805, one 0.3 mm trace beside each pad",
              pad=(1.0, 1.4), gap=1.0, via_x=1.0, via_y=(1.2,), trace=0.3,
              depth=0.35, h=0.15),
    MountCase("1206_three", "1206, three vias off each pad's end, deep planes",
              pad=(1.2, 1.8), gap=2.0, via_x=2.6, via_y=(-0.6, 0.0, 0.6),
              trace=0.4, depth=0.7, h=0.2),
    MountCase("0603_both_sides", "0603, a via on both sides of each pad, deep",
              pad=(0.8, 0.95), gap=0.7, via_x=0.75, via_y=(-0.9, 0.9),
              trace=0.4, depth=0.8, h=0.15),
    MountCase("0201_both_sides", "0201, a via on both sides of each pad",
              pad=(0.3, 0.3), gap=0.3, via_x=0.4, via_y=(-0.55, 0.55),
              trace=0.2, depth=0.3, h=0.075),
    MountCase("0201_thick", "0201, vias in the pads, 1.3 mm dielectric",
              pad=(0.3, 0.3), gap=0.3, via_x=0.3, via_y=(0.0,), trace=0.0,
              depth=0.1, h=1.3),
    MountCase("0402_thick", "0402, vias in the pads, 0.6 mm dielectric",
              pad=(0.5, 0.5), gap=0.5, via_x=0.5, via_y=(0.0,), trace=0.0,
              depth=0.12, h=0.6),
)
# Chosen, and FYPA's answers written down, after one net's barrels were taken
# out of the plane gap (December 2026) and before FastHenry was run on them.
# They were known when the current was let spread over the pads.
MOUNT_UNSEEN = (
    MountCase("0402_in_pad_mid", "0402, vias in the pads, 0.25 mm dielectric",
              pad=(0.5, 0.5), gap=0.5, via_x=0.5, via_y=(0.0,), trace=0.0,
              depth=0.15, h=0.25),
    MountCase("0805_two_in_pad", "0805, two vias in each pad",
              pad=(1.0, 1.4), gap=1.0, via_x=1.0, via_y=(-0.4, 0.4), trace=0.0,
              depth=0.5, h=0.3),
    MountCase("0603_end_deep", "0603, 0.8 mm trace off the pad ends, deep",
              pad=(0.8, 0.95), gap=0.7, via_x=1.6, via_y=(0.0,), trace=0.8,
              depth=1.2),
    MountCase("0201_beside", "0201, one 0.2 mm trace beside each pad",
              pad=(0.3, 0.3), gap=0.3, via_x=0.4, via_y=(0.5,), trace=0.2,
              depth=0.25, h=0.2),
    MountCase("1206_beside", "1206, one 0.5 mm trace beside each pad",
              pad=(1.2, 1.8), gap=2.0, via_x=1.6, via_y=(1.4,), trace=0.5,
              depth=0.15, h=0.4),
    MountCase("0402_end_thick", "0402, 0.3 mm trace, 0.9 mm dielectric",
              pad=(0.5, 0.5), gap=0.5, via_x=1.2, via_y=(0.0,), trace=0.3,
              depth=0.1, h=0.9),
)
# The same again after the current was let spread over the pads
# (``fypa/caploop/sheet.py``, December 2026), the last change to the model.
MOUNT_FRESH = (
    MountCase("0603_beside", "0603, one 0.3 mm trace beside each pad",
              pad=(0.8, 0.95), gap=0.7, via_x=0.75, via_y=(0.8,), trace=0.3,
              depth=0.15),
    MountCase("0402_both_shallow", "0402, a via on both sides, shallow planes",
              pad=(0.5, 0.5), gap=0.5, via_x=0.5, via_y=(-0.6, 0.6), trace=0.3,
              depth=0.1, h=0.2),
    MountCase("0805_two_end", "0805, two vias off each pad's end",
              pad=(1.0, 1.4), gap=1.0, via_x=1.9, via_y=(-0.45, 0.45),
              trace=0.3, depth=0.2),
    MountCase("1206_both_sides", "1206, a via on both sides of each pad",
              pad=(1.2, 1.8), gap=2.0, via_x=1.6, via_y=(-1.3, 1.3), trace=0.4,
              depth=0.4),
    MountCase("0201_long", "0201, 0.8 mm of 0.15 mm trace to each via",
              pad=(0.3, 0.3), gap=0.3, via_x=1.4, via_y=(0.0,), trace=0.15,
              depth=0.2),
    MountCase("1206_in_pad", "1206, one via in each pad, shallow planes",
              pad=(1.2, 1.8), gap=2.0, via_x=1.6, via_y=(0.0,), trace=0.0,
              depth=0.1),
)


ONE_PLANE = tuple(c for c in MOUNT if c.name in (
    "in_pad_0.2", "in_pad_1.0", "end_0.2", "end_1.0"))


# --------------------------------------------------------------- the record

def load_reference() -> dict:
    return json.loads(REFERENCE.read_text(encoding="utf-8"))


def lu_check() -> dict:
    """The iterative and the direct solve of the same grids."""
    out = {}
    for name, m in (("spread", SPREAD[1].model(0.7)),
                    ("mount", MOUNT[0].model(1.0))):
        out[name] = {"iterative_ph": m.inductance(options=ITER) * 1e12,
                     "direct_ph": m.inductance(options=LU) * 1e12}
    return out


def run_blind(workers: int = 5) -> dict:
    out: dict = {"parallel_blind": {}, "mount_blind": {}, "mount_unseen": {},
                 "mount_fresh": {}}
    with ThreadPoolExecutor(workers) as pool:
        futures = {(g, c.name): pool.submit(c.reference)
                   for g, cases in (("parallel_blind", PARALLEL_BLIND),
                                    ("mount_blind", MOUNT_BLIND),
                                    ("mount_unseen", MOUNT_UNSEEN),
                                    ("mount_fresh", MOUNT_FRESH))
                   for c in cases}
        for (group, name), fut in futures.items():
            out[group][name] = fut.result()
            print(group, name, out[group][name], flush=True)
    return out


def run_all(workers: int = 8) -> dict:
    jobs: dict[tuple[str, str], Callable[[], dict]] = {}
    for name, (ref, _, _) in CALIBRATION.items():
        jobs["calibration", name] = lambda ref=ref: {"ph": ref() * 1e12}
    for group, cases in (("parallel", PARALLEL), ("spread", SPREAD),
                         ("mount", MOUNT)):
        for case in cases:
            jobs[group, case.name] = case.reference
    for case in ONE_PLANE:
        jobs["one_plane", case.name] = case.one_plane_reference
    jobs["penetration", "all"] = penetration_reference
    jobs["lu_check", "all"] = lu_check
    out: dict = {
        "program": "FastHenry 3.0wr (29Sep96, mod 082514), WRCad branch of "
                   "github.com/ediloren/FastHenry2 at commit 06c2ab71, "
                   "64-bit Windows build",
        "script": "studies/fasthenry_cases.py --run-fasthenry",
        "settings": "-p posdef (iterative, multipole order 2, tolerance 0.001) "
                    "for the grids; -s ludecomp -m direct for lu_check; the "
                    "program's defaults for the bars and barrels",
        "copper": {"conductivity_s_per_m": SIGMA_S_PER_MM * 1e3,
                   "thickness_um": THIN_MM * 1e3,
                   "frequency_hz": F_SURFACE_HZ},
        "note": "Inductances in pH. Grid cases are solved on three grids; "
                "the finest, listed last, is the reference.",
    }
    with ThreadPoolExecutor(workers) as pool:
        futures = {key: pool.submit(fn) for key, fn in jobs.items()}
        for (group, name), fut in futures.items():
            out.setdefault(group, {})[name] = fut.result()
            print(group, name, out[group][name], flush=True)
    out["strip_ph_per_mm"] = {f"{d:g}": strip_ph_per_mm(0.5, d)
                              for d in (0.2, 0.5, 1.0)}
    for group in ("penetration", "lu_check"):
        out[group] = out[group]["all"]
    return out | run_blind()


def main(argv: list[str]) -> int:
    if "--run-fasthenry" in argv:
        ref = (load_reference() | run_blind() if "blind" in argv
               else run_all())
        REFERENCE.write_bytes(
            (json.dumps(ref, indent=1) + "\n").replace("\n", "\r\n")
            .encode("utf-8"))
    ref = load_reference()

    def row(title: str, got: float, want: float, more: str = "") -> None:
        print(f"  {title:58s} {got:9.2f} {want:9.2f} "
              f"{100 * (got / want - 1):+7.1f} % {more}")
    print("Calibration: FastHenry, formula (pH)")
    for name, (_, formula, title) in CALIBRATION.items():
        row(title, ref["calibration"][name]["ph"], formula() * 1e12)
    print("Spreading: FYPA, FastHenry (pH); FastHenry's last change")
    for c in SPREAD:
        r = ref["spread"][c.name]
        conv = f"{100 * (r['ph'][-1] / r['ph'][-2] - 1):+.1f} %"
        row(c.title + ", Tier 2", c.fypa_tier2_ph(), r["ph"][-1], conv)
        row(c.title + ", AC", c.fypa_ac_ph(), r["ph"][-1])
        row("   the finest grid as a flat network, double sum",
            c.flat_network_ph(SPREAD_GRIDS[-1]), c.double_sum_ph())
    print("Penetration: ratio to surface current; FYPA AC, FastHenry")
    p = ref["penetration"]
    for f, a, b in zip(p["hz"], p["ph_coarse"], p["ph_fine"]):
        row(f"{f:.0e} Hz", PENETRATION.fypa_ac_ph(f) / PENETRATION.fypa_ac_ph(),
            b / p["surface_ph"], f"coarse {a / p['surface_ph']:.4f}")
    for title, group, cases in (
            ("Via groups", "parallel", PARALLEL),
            ("Via groups the model was not developed on", "parallel_blind",
             PARALLEL_BLIND)):
        print(f"{title}: FYPA, FastHenry (pH/mm)")
        for c in cases:
            r = ref[group][c.name]
            row(c.title, c.fypa_ph_per_mm(), r["ph_per_mm_fine"],
                f"coarse {r['ph_per_mm_coarse']:.2f}")
    for title, group, cases in (
            ("Mounting", "mount", MOUNT),
            ("Mounting the model was not developed on", "mount_blind",
             MOUNT_BLIND),
            ("Mounting chosen after the plane gap was put right",
             "mount_unseen", MOUNT_UNSEEN),
            ("Mounting chosen after the last change to the model",
             "mount_fresh", MOUNT_FRESH)):
        print(f"{title}: FYPA, FastHenry less the capacitor's strip (pH)")
        for c in cases:
            r, f = ref[group][c.name], c.fypa()
            want = r["ph"][-1] - r["ph_body"]
            row(c.title, f["total_ph"], want,
                "whole loop {:.1f}; last change {:+.1f} %; "
                "esc {:.0f} via {:.0f} spr {:.0f}".format(
                    r["ph"][-1], 100 * (r["ph"][-1] / r["ph"][-2] - 1),
                    f["escape_ph"], f["vias_ph"], f["spread_ph"]))
    print("Over one infinite plane, strip included: FYPA, FastHenry (pH)")
    for c in ONE_PLANE:
        r = ref["one_plane"][c.name]
        row(c.title, c.fypa_one_plane_ph(), r["ph"][-1],
            f"with the barrel's ends tied {r['ph_tied'][-1]:.1f}")
    print("Escape run per mm: FYPA, FastHenry (pH)")
    for depth, ph in ref["strip_ph_per_mm"].items():
        row(f"0.5 mm wide, {depth} mm over the plane",
            microstrip_h_per_mm(0.5, float(depth)) * 1e12, ph)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
