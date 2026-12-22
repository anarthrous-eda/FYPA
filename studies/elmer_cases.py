"""FYPA against Elmer, a 3D finite element program, where copper is truly 3D.

Elmer FEM (CSC, Finland, elmerfem.org) is a free general finite element
program. FYPA makes three simplifications that only a 3D solve can test:
each copper layer is a sheet, each via is a lumped barrel between layer
centres that lands on the sheet as an equipotential circle, and each
component pad is at one voltage. This study builds the same copper as a
solid, solves it in Elmer and compares.

The cases:

* **Calibration**: a plain bar and a right-angle bend (exact answers), and
  three single vias whose answer FEMM has already given.
* **Via arrays**: 3 x 3 and 5 x 5, plane to plane and under a pad.
* **The via ladder** of ``fypa/validation/via_current.py`` as a solid.
* **A pad under a component lead**, with solder and a gull-wing lead.
* **A layer change in a narrow trace**, 1 oz to 4 oz.

How the solid is meshed: every case is a stack of flat shapes, so gmsh
meshes the plan view in triangles and this script extrudes them to 15-node
(quadratic) wedges, one set of thin slices per layer. Neither the mesher nor
the element is one that FYPA uses. Each case is solved on three meshes, each
1.5 times finer than the last.

Neither Elmer nor gmsh is needed to run the tests or to print the tables:
the answers are stored in ``studies/elmer_reference.json`` with the
versions, mesh sizes and element counts, and this script made them:

    uv run python studies/elmer_cases.py              # FYPA against the stored answers
    uv run python studies/elmer_cases.py --run-elmer  # solve again in Elmer and store

``--run-elmer`` needs ElmerSolver (under ``C:\\elmer``, or the path in the
environment variable ``ELMER_EXE``) and an importable ``gmsh`` package.
"""
from __future__ import annotations

import importlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402
import shapely  # noqa: E402
from shapely.geometry import Point, Polygon, box  # noqa: E402

from fypa.altium import loader as L  # noqa: E402
from fypa.validation.core import SIGMA_S_PER_MM, drive, layer, solve  # noqa: E402
from fypa.validation.shapes import _edge_contact  # noqa: E402
from studies.via_3d_axisymmetric import via_model  # noqa: E402

REFERENCE = Path(__file__).with_name("elmer_reference.json")
FEMM_REFERENCE = Path(__file__).with_name("femm_reference.json")
FINENESS = (0.7, 1.05, 1.575)
PLATING = 0.025
TOP, BOTTOM = 1, 32

# Conductivities other than copper, S/mm. Handbook figures: SAC305 solder at
# 13 µΩ cm, and a copper alloy lead (C194) at 62 % IACS.
SIGMA_SOLDER = 7.7e3
SIGMA_LEAD = 3.6e4
SIGMA_PLUG = 1e4 * SIGMA_S_PER_MM


# -------------------------------------------------------------------- shapes

def circle(x: float, y: float, r: float, sides: int) -> Polygon:
    """A polygon with the area of the circle, a corner on each axis."""
    a = 2 * math.pi / sides
    r_poly = r * math.sqrt(a / math.sin(a))
    k = np.arange(sides) * a
    return Polygon(np.column_stack([x + r_poly * np.cos(k),
                                    y + r_poly * np.sin(k)]))


def graded(a: float, b: float, ha: float, hb: float, growth: float,
           biggest: float) -> np.ndarray:
    """Slice levels from a to b: ``ha`` thick at a, ``hb`` at b, growing
    towards the middle and never thicker than ``biggest``."""
    left, right = [a], [b]
    while True:
        gap = right[-1] - left[-1]
        if ha + hb >= gap:
            break
        if ha <= hb:
            left.append(left[-1] + ha)
            ha = min(ha * growth, biggest)
        else:
            right.append(right[-1] - hb)
            hb = min(hb * growth, biggest)
    if gap > 0.6 * (ha + hb):
        left.append(0.5 * (left[-1] + right[-1]))
    return np.asarray(left + right[::-1])


# --------------------------------------------------------------------- solid

@dataclass
class Part:
    """Copper (or solder, or a hole) of one outline between two heights.
    A later part replaces an earlier one where they overlap."""

    shape: Polygon
    z0: float
    z1: float
    body: str | None          # None cuts a hole


@dataclass
class Solid:
    """A stack of flat parts, its terminals and what to read from it."""

    fineness: float
    sigma: dict[str, float] = field(default_factory=lambda: {"copper": SIGMA_S_PER_MM})
    parts: list[Part] = field(default_factory=list)
    # name -> (volts, predicate(x, y) on side faces, z0, z1)
    sides: dict[str, tuple[float, Callable, float, float]] = field(default_factory=dict)
    # name -> (volts or None, outline, z): None only reads what crosses it
    flats: dict[str, tuple[float | None, Polygon, float]] = field(default_factory=dict)
    # (x, y, r, h): elements of size h on the circle, growing away from it
    rings: list[tuple[float, float, float, float]] = field(default_factory=list)
    # (outline, h): elements of size h along it, growing away from it
    lines: list[tuple[object, float]] = field(default_factory=list)
    z_first: float = 0.008    # slice next to every change of height
    h_max: float = 0.5
    z_max: float = 0.25
    symmetry: float = 1.0     # how many times the solid repeats
    clip: Polygon | None = None

    def add(self, shape, z0: float, z1: float, body: str | None = "copper") -> None:
        self.parts.append(Part(shape, z0, z1, body))

    def barrel(self, x: float, y: float, drill: float, plating: float,
               z0: float, z1: float) -> None:
        """A plated barrel, hollow, through everything between z0 and z1."""
        sides = 4 * round(8 * self.fineness)
        self.add(circle(x, y, drill / 2, sides), z0, z1)
        self.add(circle(x, y, drill / 2 - plating, sides), z0, z1, None)
        self.rings.append((x, y, drill / 2, 0.6 * plating))
        self.rings.append((x, y, drill / 2 - plating, 0.6 * plating))

    # -- meshing
    def _plan(self):
        """Triangles of the plan view, every outline an edge of the mesh."""
        gmsh = importlib.import_module("gmsh")
        parts = self.parts
        if self.clip is not None:
            parts = [Part(p.shape.intersection(self.clip), p.z0, p.z1, p.body)
                     for p in parts]
        parts = [p for p in parts if not p.shape.is_empty]
        extra = [f[1] if self.clip is None else f[1].intersection(self.clip)
                 for f in self.flats.values()]
        lines = shapely.union_all(
            shapely.set_precision([p.shape.boundary for p in parts]
                                  + [e.boundary for e in extra if not e.is_empty],
                                  1e-7))
        faces = [f for f in shapely.get_parts(shapely.polygonize(
            list(shapely.get_parts(lines))))
            if any(p.body and p.shape.contains(f.representative_point())
                   for p in parts)]
        rings = np.asarray(self.rings or [(1e9, 0.0, 0.0, 1.0)])
        f = self.fineness

        def size(_dim, _tag, x, y, _z, _lc):
            d = np.abs(np.hypot(rings[:, 0] - x, rings[:, 1] - y) - rings[:, 2])
            h = float(np.min(rings[:, 3] + 0.35 * d))
            for g, h0 in self.lines:
                h = min(h, h0 + 0.35 * shapely.distance(g, Point(x, y)))
            return min(h, self.h_max) / f

        gmsh.initialize(interruptible=False)
        try:
            gmsh.option.setNumber("General.Terminal", 0)
            gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)
            gmsh.option.setNumber("Mesh.MeshSizeFromPoints", 0)
            gmsh.option.setNumber("Mesh.Algorithm", 6)
            geo = gmsh.model.geo
            points: dict[tuple[float, float], int] = {}
            segments: dict[tuple[int, int], int] = {}

            def pt(c) -> int:
                key = (round(c[0], 7), round(c[1], 7))
                if key not in points:
                    points[key] = geo.addPoint(c[0], c[1], 0.0)
                return points[key]

            def loop(ring) -> int:
                ids = [pt(c) for c in ring.coords[:-1]]
                signed = []
                for a, b in zip(ids, ids[1:] + ids[:1]):
                    if (b, a) in segments:
                        signed.append(-segments[b, a])
                    else:
                        if (a, b) not in segments:
                            segments[a, b] = geo.addLine(a, b)
                        signed.append(segments[a, b])
                return geo.addCurveLoop(signed)

            for face in faces:
                geo.addPlaneSurface([loop(face.exterior)]
                                    + [loop(r) for r in face.interiors])
            geo.synchronize()
            gmsh.model.mesh.setSizeCallback(size)
            gmsh.model.mesh.generate(2)
            tags, xyz, _ = gmsh.model.mesh.getNodes()
            xy = xyz.reshape(-1, 3)[:, :2]
            index = np.zeros(int(tags.max()) + 1, dtype=np.int64)
            index[tags.astype(np.int64)] = np.arange(tags.size)
            _, conn = gmsh.model.mesh.getElementsByType(2)
            tris = index[conn.astype(np.int64)].reshape(-1, 3)
        finally:
            gmsh.finalize()
        e1, e2 = xy[tris[:, 1]] - xy[tris[:, 0]], xy[tris[:, 2]] - xy[tris[:, 0]]
        flip = e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0] < 0
        tris[flip] = tris[flip][:, [0, 2, 1]]
        return xy, tris, parts

    def write_mesh(self, folder: Path) -> dict:
        """The solid as an Elmer mesh. Returns body and boundary numbers."""
        xy, tris, parts = self._plan()
        cent = xy[tris].mean(axis=1)
        f = self.fineness
        marks = sorted({round(z, 9) for p in parts for z in (p.z0, p.z1)}
                       | {round(v[2], 9) for v in self.flats.values()})
        levels = [np.asarray(marks[:1])]
        for a, b in zip(marks, marks[1:]):
            h0 = self.z_first / f
            levels.append(graded(a, b, h0, h0, 1.0 + 0.7 / f, self.z_max / f)[1:])
        z = np.concatenate(levels)
        zc = 0.5 * (z[1:] + z[:-1])
        bodies = list(self.sigma)
        mat = np.zeros((len(tris), zc.size), dtype=np.int64)
        for p in parts:
            inside = shapely.contains_xy(p.shape, cent[:, 0], cent[:, 1])
            slab = (zc > p.z0) & (zc < p.z1)
            mat[np.ix_(inside, slab)] = bodies.index(p.body) + 1 if p.body else 0

        # Plan edges: the mid-side nodes of the quadratic wedge.
        pairs = np.sort(np.concatenate(
            [tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]]), axis=1)
        edges, inv = np.unique(pairs, axis=0, return_inverse=True)
        te = inv.reshape(3, -1).T
        nv, ne, nl = len(xy), len(edges), z.size

        def corner(v, k):
            return k * nv + v

        def mid(e, k):
            return nl * nv + k * ne + e

        def upright(v, k):
            return nl * (nv + ne) + k * nv + v

        t, k = np.nonzero(mat)
        wedge = np.column_stack(
            [corner(tris[t, i], k) for i in range(3)]
            + [corner(tris[t, i], k + 1) for i in range(3)]
            + [mid(te[t, i], k) for i in range(3)]
            + [mid(te[t, i], k + 1) for i in range(3)]
            + [upright(tris[t, i], k) for i in range(3)])
        cell = np.zeros(mat.shape, dtype=np.int64)
        cell[t, k] = np.arange(1, t.size + 1)

        faces: list[tuple[int, np.ndarray, int]] = []   # tag, rows, type
        tags: dict[str, int] = {}
        # Side faces: plan edges with material on one side only are found
        # by predicate, so a terminal must lie on the outside.
        owner_t = np.tile(np.arange(len(tris)), 3)
        for name, (_volts, on, z0, z1) in self.sides.items():
            tags[name] = len(tags) + 1
            ea, eb = xy[edges[:, 0]], xy[edges[:, 1]]
            hit = np.asarray(on(ea[:, 0], ea[:, 1])) & np.asarray(on(eb[:, 0], eb[:, 1]))
            rows = []
            for i in np.nonzero(hit[inv])[0]:
                tri, e = owner_t[i], inv[i]
                a, b = edges[e]
                for kk in np.nonzero((zc > z0) & (zc < z1) & (mat[tri] > 0))[0]:
                    rows.append([cell[tri, kk], 0,
                                 corner(a, kk), corner(b, kk),
                                 corner(b, kk + 1), corner(a, kk + 1),
                                 mid(e, kk), upright(b, kk),
                                 mid(e, kk + 1), upright(a, kk)])
            if not rows:
                raise ValueError(f"terminal {name} touches no copper")
            faces.append((tags[name], np.asarray(rows), 408))
        for name, (_volts, shape, height) in self.flats.items():
            tags[name] = len(tags) + 1
            lev = int(np.argmin(np.abs(z - height)))
            inside = shapely.contains_xy(shape, cent[:, 0], cent[:, 1])
            below = cell[:, lev - 1] if lev > 0 else np.zeros(len(tris), np.int64)
            above = cell[:, lev] if lev < nl - 1 else np.zeros(len(tris), np.int64)
            tt = np.nonzero(inside & ((below > 0) | (above > 0)))[0]
            if tt.size == 0:
                raise ValueError(f"face {name} touches no copper")
            p1 = np.where(below[tt] > 0, below[tt], above[tt])
            p2 = np.where(below[tt] > 0, above[tt], 0)
            faces.append((tags[name], np.column_stack(
                [p1, p2] + [corner(tris[tt, i], lev) for i in range(3)]
                + [mid(te[tt, i], lev) for i in range(3)]), 306))

        used = np.unique(wedge)
        number = np.zeros(nl * (nv + ne) + (nl - 1) * nv, dtype=np.int64)
        number[used] = np.arange(1, used.size + 1)
        emid = 0.5 * (xy[edges[:, 0]] + xy[edges[:, 1]])
        coords = np.concatenate([
            np.column_stack([np.tile(xy, (nl, 1)), np.repeat(z, nv)]),
            np.column_stack([np.tile(emid, (nl, 1)), np.repeat(z, ne)]),
            np.column_stack([np.tile(xy, (nl - 1, 1)), np.repeat(zc, nv)])])[used]

        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / "mesh.nodes", "wb") as fh:
            np.savetxt(fh, np.column_stack([np.arange(1, used.size + 1),
                                            np.full(used.size, -1), coords]),
                       fmt="%d %d %.12g %.12g %.12g")
        with open(folder / "mesh.elements", "wb") as fh:
            np.savetxt(fh, np.column_stack([
                np.arange(1, t.size + 1), mat[t, k], np.full(t.size, 715),
                number[wedge]]), fmt="%d")
        count, kinds = 0, {715: t.size}
        with open(folder / "mesh.boundary", "wb") as fh:
            for tag, rows, kind in faces:
                n = len(rows)
                np.savetxt(fh, np.column_stack([
                    np.arange(count + 1, count + n + 1), np.full(n, tag),
                    rows[:, :2], np.full(n, kind), number[rows[:, 2:]]]), fmt="%d")
                count += n
                kinds[kind] = kinds.get(kind, 0) + n
        with open(folder / "mesh.header", "w", encoding="ascii") as fh:
            fh.write(f"{used.size} {t.size} {count}\n{len(kinds)}\n")
            fh.writelines(f"{a} {b}\n" for a, b in kinds.items())
        return {"tags": tags, "bodies": bodies, "elements": int(t.size),
                "nodes": int(used.size)}


# --------------------------------------------------------------------- Elmer

def elmer_exe() -> Path | None:
    """Where ElmerSolver is, or ``None`` when it is not installed."""
    cand = os.environ.get("ELMER_EXE")
    if cand and Path(cand).is_file():
        return Path(cand)
    return next(iter(sorted(Path(r"C:\elmer").glob("*/bin/ElmerSolver.exe"))), None)


def _sif(solid: Solid, info: dict) -> str:
    out = ["""Header
  Mesh DB "." "mesh"
End
Simulation
  Max Output Level = 5
  Coordinate System = Cartesian
  Coordinate Scaling = 1.0e-3
  Simulation Type = Steady State
  Steady State Max Iterations = 1
End
Equation 1
  Active Solvers(2) = 1 2
End
Solver 1
  Equation = "Current"
  Procedure = "StatCurrentSolve" "StatCurrentSolver"
  Variable = Potential
  Calculate Loads = True
  Linear System Solver = Iterative
  Linear System Iterative Method = CG
  Linear System Symmetric = True
  Linear System Preconditioning = ILU2
  Linear System Max Iterations = 5000
  Linear System Convergence Tolerance = 1.0e-10
  Linear System Abort Not Converged = True
  Linear System Residual Output = 100
End"""]
    ops = ['  Equation = "Save"', '  Procedure = "SaveData" "SaveScalars"',
           '  Filename = "out.dat"', '  Save Flux Range = Logical False']
    n = 0

    def op(operator: str, variable: str, mask: str, coefficient: bool = False,
           scope: str = "") -> None:
        nonlocal n
        n += 1
        ops.append(f"  Variable {n} = {variable}")
        ops.append(f'  Operator {n} = "{operator}"')
        ops.append(f'  Mask Name {n} = "{mask}"')
        if coefficient:
            ops.append(f'  Coefficient {n} = "Electric Conductivity"')

    bodies = info["bodies"]
    for name in info["tags"]:
        held = name in solid.sides or solid.flats[name][0] is not None
        if held:
            op("boundary sum", "Potential Loads", f"Read {name}")
        else:
            op("diffusive flux", "Potential", f"Read {name}", True)
            op("boundary min", "Potential", f"Read {name}")
            op("boundary max", "Potential", f"Read {name}")
    for name in bodies:
        op("body diffusive energy", "Potential", f"Power {name}", True)
    out.append("Solver 2\n" + "\n".join(ops) + "\nEnd")
    for i, name in enumerate(bodies, start=1):
        out.append(f"Body {i}\n  Equation = 1\n  Material = {i}\n"
                   f"  Power {name} = Logical True\nEnd")
        out.append(f"Material {i}\n  Electric Conductivity = "
                   f"{solid.sigma[name] * 1e3!r}\nEnd")
    for name, tag in info["tags"].items():
        volts = (solid.sides[name][0] if name in solid.sides
                 else solid.flats[name][0])
        line = "" if volts is None else f"  Potential = {volts!r}\n"
        out.append(f"Boundary Condition {tag}\n  Target Boundaries(1) = {tag}\n"
                   f"{line}  Read {name} = Logical True\nEnd")
    return "\n".join(out) + "\n"


def run_elmer(solid: Solid, keep: Path | None = None) -> dict:
    """Solve a solid in Elmer. Returns currents out of each terminal and
    through each read face, the potential range on each read face and the
    power in each body, all for the whole (un-halved) solid."""
    exe = elmer_exe()
    if exe is None:
        raise RuntimeError("ElmerSolver is not installed (set ELMER_EXE)")
    with tempfile.TemporaryDirectory(prefix="fypa_elmer_") as tmp:
        work = keep or Path(tmp)
        t0 = time.perf_counter()
        info = solid.write_mesh(work / "mesh")
        t1 = time.perf_counter()
        (work / "case.sif").write_text(_sif(solid, info), encoding="ascii")
        env = dict(os.environ, ELMER_HOME=str(exe.parent.parent),
                   OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
        env["PATH"] = str(exe.parent) + os.pathsep + env.get("PATH", "")
        done = subprocess.run([str(exe), "case.sif"], cwd=work, env=env,
                              capture_output=True, text=True, timeout=7200)
        (work / "log.txt").write_text(done.stdout + done.stderr, encoding="utf-8")
        if done.returncode or not (work / "out.dat").is_file():
            raise RuntimeError("Elmer failed:\n" + done.stdout[-3000:] + done.stderr)
        values = [float(v) for v in (work / "out.dat").read_text().split()]
        names = re.findall(r"^\s*\d+:\s*(.*)$",
                           (work / "out.dat.names").read_text(), re.M)
        took = time.perf_counter() - t1
    if len(names) != len(values):
        raise RuntimeError(f"{len(values)} values for {len(names)} names")
    k = solid.symmetry
    result = {"elements": info["elements"], "nodes": info["nodes"]}
    it = iter(zip(names, values))
    for name in info["tags"]:
        held = name in solid.sides or solid.flats[name][0] is not None
        if held:
            result[f"i:{name}"] = k * abs(next(it)[1])
        else:
            result[f"i:{name}"] = k * abs(next(it)[1])
            result[f"lo:{name}"] = next(it)[1]
            result[f"hi:{name}"] = next(it)[1]
    for name in info["bodies"]:
        # Elmer's "diffusive energy" is half of the integral of sigma |E|^2.
        result[f"p:{name}"] = 2.0 * k * next(it)[1]
    # Every watt put in at the terminals (1 V apart) is lost in a body.
    lost = sum(v for key, v in result.items() if key.startswith("p:"))
    if abs(lost / result["i:hi"] - 1.0) > 1e-5:
        raise RuntimeError(f"{lost} W lost, {result['i:hi']} W put in")
    print(f"    {info['elements']} wedges, {info['nodes']} nodes, mesh "
          f"{t1 - t0:.0f} s, solve {took:.0f} s", flush=True)
    return result


# --------------------------------------------------------------------- FYPA

def fypa_two_layer(top_shape, bottom_shape, t_cu: float, dielectric: float,
                   vias, drill: float, terminal_a, terminal_b,
                   mesh_size: float | None, solid: bool = False,
                   ) -> tuple[float, list[float]]:
    """FYPA's own model of two layers joined by vias: (ohms between the
    terminals, current in each via per amp). A terminal is a list of (layer
    id, region, attach point); vias go through the loader a real design uses.
    ``solid``: barrels with a pin soldered in, whose drill circle FYPA holds
    at one voltage, instead of plain vias."""
    layers = {TOP: layer(top_shape, "Top", t_cu),
              BOTTOM: layer(bottom_shape, "Bottom", t_cu)}
    z = {TOP: 0.5 * t_cu, BOTTOM: 1.5 * t_cu + dielectric}
    sites = [L._ViaSite(x_mm=x, y_mm=y, span=(TOP, BOTTOM), net_index=0,
                        drill_diameter_mm=drill, kind="pth" if solid else "through")
             for x, y in vias]
    nets, records = L._coupling_networks(
        sites, {(lid, 0): lay for lid, lay in layers.items()}, z,
        plating_thickness_mm=PLATING)
    ends = [[(layers[lid], region, at) for lid, region, at in terminal]
            for terminal in (terminal_a, terminal_b)]
    sol = solve([layers[TOP], layers[BOTTOM]],
                nets + [drive(ends[0], ends[1], 1.0)], mesh_size)
    index = {TOP: 0, BOTTOM: 1}
    (la, _, a), (lb, _, b) = terminal_a[0], terminal_b[0]
    drop = sol.v_at(index[la], a.x, a.y) - sol.v_at(index[lb], b.x, b.y)
    amps = [(sol.v_at(0, x, y) - sol.v_at(1, x, y)) / rec["resistance_ohm"]
            for (x, y), rec in zip(vias, records)]
    return abs(drop), amps


# --------------------------------------------------------------------- cases

class Case:
    """One case: the solid for Elmer, the board for FYPA, and the figures
    both give (resistance in ohms, currents in A per amp)."""

    name = ""
    title = ""

    def solid(self, fineness: float) -> Solid:
        raise NotImplementedError

    def read(self, got: dict) -> dict[str, float]:
        """Figures from Elmer's raw numbers (terminals at 1 V and 0 V)."""
        return {"ohm": 1.0 / got["i:hi"]}

    def fypa(self, mesh_size: float | None = None) -> dict[str, float]:
        raise NotImplementedError

    def elmer(self, fineness: float) -> dict[str, float]:
        got = run_elmer(self.solid(fineness))
        return {"elements": got["elements"], "nodes": got["nodes"],
                **self.read(got),
                "balance": got["i:hi"] / got["i:lo"] - 1.0}


def _at_x(x0: float):
    return lambda x, y: np.abs(x - x0) < 1e-6


def _at_y(y0: float):
    return lambda x, y: np.abs(y - y0) < 1e-6


class Bar(Case):
    """A plain bar. Exact: L / (sigma W t)."""

    name = "bar"
    title = "Plain bar, 10 x 1 mm, 35 µm"

    def solid(self, fineness):
        s = Solid(fineness, h_max=0.4)
        s.add(box(0, 0, 10, 1), 0, 0.035)
        s.sides = {"hi": (1.0, _at_x(0), 0, 1), "lo": (0.0, _at_x(10), 0, 1)}
        return s

    def exact(self) -> float:
        return 10 / (SIGMA_S_PER_MM * 0.035)

    def fypa(self, mesh_size=None):
        a, ra, pa = _edge_contact((0, 1), (0, 0))
        b, rb, pb = _edge_contact((10, 0), (10, 1))
        lay = layer(shapely.union_all([box(0, 0, 10, 1), a, b]))
        sol = solve([lay], [drive([(lay, ra, pa)], [(lay, rb, pb)])], mesh_size)
        return {"ohm": abs(sol.v_at(0, pa.x, pa.y) - sol.v_at(0, pb.x, pb.y))}


class Bend(Case):
    """A square bend in copper two thirds as thick as it is wide. The
    current does not vary through the thickness, so the sheet model is
    exact: arms plus ``1 - 2 ln2/pi`` squares for the corner."""

    name = "bend"
    title = "Square bend, 0.2 mm trace in 4 oz (140 µm) copper, 2 mm arms"
    W, ARM, T = 0.2, 2.0, 0.140

    def shape(self) -> Polygon:
        w, n = self.W, self.W + self.ARM
        return Polygon([(0, 0), (n, 0), (n, w), (w, w), (w, n), (0, n)])

    def solid(self, fineness):
        s = Solid(fineness, h_max=0.05)
        s.add(self.shape(), 0, self.T)
        s.rings = [(self.W, self.W, 0.0, 0.002)]
        n = self.W + self.ARM
        s.sides = {"hi": (1.0, _at_y(n), 0, 1), "lo": (0.0, _at_x(n), 0, 1)}
        return s

    def exact(self) -> float:
        return (2 * self.ARM / self.W + 1 - 2 * math.log(2) / math.pi
                ) / (SIGMA_S_PER_MM * self.T)

    def fypa(self, mesh_size=None):
        n, w = self.W + self.ARM, self.W
        a, ra, pa = _edge_contact((w, n), (0, n))
        b, rb, pb = _edge_contact((n, 0), (n, w))
        lay = layer(shapely.union_all([self.shape(), a, b]), "Top", self.T)
        sol = solve([lay], [drive([(lay, ra, pa)], [(lay, rb, pb)])], mesh_size)
        return {"ohm": abs(sol.v_at(0, pa.x, pa.y) - sol.v_at(0, pb.x, pb.y))}


def _rim(r: float, sides: int):
    """On the outside of a disc drawn with this many sides."""
    edge = circle(0, 0, r, sides).exterior
    return lambda x, y: shapely.distance(edge, shapely.points(x, y)) < 1e-5


RIM_SIDES = 128


class OneVia(Case):
    """The via of ``studies/via_3d_axisymmetric.py``, a quarter of it."""

    R_OUT = 5.0

    def __init__(self, t_cu, drill, plating, dielectric):
        self.args = (t_cu, drill, plating, dielectric)
        self.name = (f"via_cu{t_cu * 1e3:g}_drill{drill:g}_plate{plating * 1e3:g}"
                     f"_diel{dielectric:g}")
        self.title = (f"One via: {t_cu * 1e3:g} µm copper, {drill:g} mm drill, "
                      f"{plating * 1e3:g} µm plating, {dielectric:g} mm dielectric")

    def solid(self, fineness):
        t, drill, plating, d = self.args
        s = Solid(fineness, symmetry=4.0, clip=box(0, 0, 99, 99),
                  z_first=0.3 * min(t, plating))
        plane = circle(0, 0, self.R_OUT, RIM_SIDES)
        s.add(plane, 0, t)
        s.add(plane, t + d, 2 * t + d)
        s.barrel(0, 0, drill, plating, 0, 2 * t + d)
        rim = _rim(self.R_OUT, RIM_SIDES)
        s.sides = {"hi": (1.0, rim, 0, t), "lo": (0.0, rim, t + d, 2 * t + d)}
        return s

    def femm(self) -> float:
        t, drill, plating, d = self.args
        rows = json.loads(FEMM_REFERENCE.read_text(encoding="utf-8"))["via"]
        return next(r["femm_ohm_extrapolated"] for r in rows
                    if (r["copper_mm"], r["drill_mm"], r["plating_mm"],
                        r["dielectric_mm"]) == (t, drill, plating, d))

    def fypa(self, mesh_size=None):
        return {"ohm": via_model(*self.args)[0]}


class ViaArray(Case):
    """``n`` x ``n`` vias at a 1 mm pitch between a copper area on top and a
    plane below. ``pad``: the top is only the pad, and its whole upper face
    is held at one voltage, as by a soldered slug. Otherwise the top is a
    plane like the one below, fed at its rim. The lower plane is always
    collected at its rim, so by symmetry a quarter is solved.

    ``sheet``: a control. The solid is given the sheet model's own version of
    a barrel filled solid: the drill circle is a near-perfect conductor
    through each copper layer, and the barrel between is one copper thickness
    longer, so it runs from layer centre to layer centre. Elmer must then
    agree with FYPA given barrels of that kind (a pin soldered in)."""

    PITCH, DRILL, R_OUT = 1.0, 0.3, 8.0

    def __init__(self, n: int, pad: bool, t_cu: float, dielectric: float,
                 sheet: bool = False):
        self.n, self.pad, self.t, self.d = n, pad, t_cu, dielectric
        self.sheet = sheet
        self.name = (f"array{n}x{n}_{'pad' if pad else 'planes'}"
                     f"_cu{t_cu * 1e3:g}_diel{dielectric:g}"
                     + ("_sheet" if sheet else ""))
        self.title = (f"{n} x {n} vias, {'pad to plane' if pad else 'plane to plane'}, "
                      f"{t_cu * 1e3:g} µm copper, {dielectric:g} mm dielectric"
                      + (", vias as the sheet model has them" if sheet else ""))

    def centres(self) -> list[tuple[float, float]]:
        c = (self.n - 1) / 2
        return [((i - c) * self.PITCH, (j - c) * self.PITCH)
                for j in range(self.n) for i in range(self.n)]

    def classes(self) -> dict[str, list[tuple[float, float]]]:
        """Vias alike by symmetry, named by |column| and |row| from the
        centre, the larger first: '2,2' is the corner of a 5 x 5."""
        out: dict[str, list[tuple[float, float]]] = {}
        for x, y in self.centres():
            a, b = sorted((abs(x), abs(y)), reverse=True)
            out.setdefault(f"{a:g},{b:g}", []).append((x, y))
        return out

    def pad_shape(self) -> Polygon:
        h = self.n * self.PITCH / 2
        return box(-h, -h, h, h)

    def solid(self, fineness):
        t, d = self.t, self.d + (self.t if self.sheet else 0.0)
        s = Solid(fineness, symmetry=4.0, clip=box(0, 0, 99, 99),
                  z_first=0.012)
        plane = circle(0, 0, self.R_OUT, RIM_SIDES)
        s.add(self.pad_shape() if self.pad else plane, 0, t)
        s.add(plane, t + d, 2 * t + d)
        rim = _rim(self.R_OUT, RIM_SIDES)
        zm = t + d / 2
        for key, members in self.classes().items():
            x, y = max(members)
            x, y = max(abs(x), abs(y)), min(abs(x), abs(y))
            for xx, yy in {(x, y), (y, x)}:
                s.barrel(xx, yy, self.DRILL, PLATING, 0, 2 * t + d)
                if self.sheet:
                    s.sigma["plug"] = SIGMA_PLUG
                    whole = circle(xx, yy, self.DRILL / 2, 4 * round(8 * fineness))
                    s.add(whole, 0, t, "plug")
                    s.add(whole, t + d, 2 * t + d, "plug")
            s.flats[f"via {key}"] = (None, circle(x, y, 0.2, 32), zm)
        s.sides["lo"] = (0.0, rim, t + d, 2 * t + d)
        if self.pad:
            s.flats["hi"] = (1.0, self.pad_shape(), 0.0)
        else:
            s.sides["hi"] = (1.0, rim, 0, t)
        return s

    def read(self, got):
        amps = got["i:lo"]
        out = {"ohm": 1.0 / got["i:hi"]}
        for key, members in self.classes().items():
            x, y = (float(v) for v in key.split(","))
            # The part of this via inside the quarter that was solved.
            share = (0.5 if x == 0 else 1.0) * (0.5 if y == 0 else 1.0)
            # run_elmer has already multiplied by the four quarters.
            out[f"via:{key}"] = got[f"i:via {key}"] / 4.0 / share / amps
        return out

    def fypa(self, mesh_size=None):
        disc = Point(0, 0).buffer(self.R_OUT + 0.5, quad_segs=64)
        rim = disc.difference(Point(0, 0).buffer(self.R_OUT, quad_segs=64))
        at = Point(self.R_OUT + 0.25, 0.0)
        xy = self.centres()
        if self.pad:
            top, a = self.pad_shape(), [(TOP, self.pad_shape(), Point(0.45, 0.45))]
        else:
            top, a = disc, [(TOP, rim, at)]
        ohm, amps = fypa_two_layer(top, disc, self.t, self.d, xy, self.DRILL,
                                   a, [(BOTTOM, rim, at)], mesh_size,
                                   solid=self.sheet)
        out = {"ohm": ohm}
        for key, members in self.classes().items():
            out[f"via:{key}"] = float(np.mean([amps[xy.index(m)] for m in members]))
        return out

    def spread_feed(self) -> dict[str, float]:
        """A sheet model with one change: each via's current enters the sheet
        spread evenly round the drill circle and the via takes the mean
        potential there, so the circle does not short current going past.
        In closed form, from the Green's function of a disc with its rim at
        one potential (plane to plane only). FYPA solves the same model with
        finite elements, so it must give these figures."""
        if self.pad:
            raise ValueError("closed form for plane to plane only")
        xy, r0 = self.centres(), self.R_OUT
        n = len(xy)
        g = np.zeros((n, n))
        for i, p in enumerate(xy):
            for j, q in enumerate(xy):
                if i == j:
                    g[i, j] = math.log((r0 ** 2 - p[0] ** 2 - p[1] ** 2)
                                       / (r0 * self.DRILL / 2))
                else:
                    # Written without the image point, which is at infinity
                    # for a via at the centre.
                    pq = p[0] * q[0] + p[1] * q[1]
                    p2, q2 = p[0] ** 2 + p[1] ** 2, q[0] ** 2 + q[1] ** 2
                    g[i, j] = 0.5 * math.log((r0 ** 4 - 2 * r0 ** 2 * pq + p2 * q2)
                                             / (r0 ** 2 * (p2 + q2 - 2 * pq)))
        barrel = (self.t + self.d) / (SIGMA_S_PER_MM * math.pi * (
            self.DRILL * PLATING - PLATING ** 2))
        m = g / (math.pi * SIGMA_S_PER_MM * self.t) + barrel * np.eye(n)
        amps = np.linalg.solve(m, np.ones(n))
        out = {"ohm": 1.0 / float(amps.sum())}
        for key, members in self.classes().items():
            out[f"via:{key}"] = float(amps[xy.index(members[0])] / amps.sum())
        return out


class Ladder(Case):
    """The ladder of ``fypa/validation/via_current.py``: two strips 1 mm
    wide joined by eight vias along them, fed at opposite ends. Half is
    solved, cut along the middle of the strips."""

    N, PITCH, W, DRILL, LEAD, PAD = 8, 2.5, 1.0, 0.3, 5.0, 1.0

    def __init__(self, t_cu: float, dielectric: float):
        self.t, self.d = t_cu, dielectric
        self.name = f"ladder_cu{t_cu * 1e3:g}_diel{dielectric:g}"
        self.title = (f"Ladder of eight vias, {t_cu * 1e3:g} µm copper, "
                      f"{dielectric:g} mm dielectric")

    def centres(self):
        return [(self.LEAD + k * self.PITCH, self.W / 2) for k in range(self.N)]

    def strips(self) -> tuple[Polygon, Polygon, float]:
        last = self.LEAD + (self.N - 1) * self.PITCH
        total = last + self.LEAD
        return (box(0, 0, last + self.PITCH, self.W),
                box(self.LEAD - self.PITCH, 0, total, self.W), total)

    def solid(self, fineness):
        t, d = self.t, self.d
        top, bottom, total = self.strips()
        s = Solid(fineness, symmetry=2.0, clip=box(-9, 0, 99, self.W / 2),
                  z_first=0.012, h_max=0.3)
        s.add(top.intersection(box(self.PAD, 0, 99, 9)), 0, t)
        s.add(bottom.intersection(box(0, 0, total - self.PAD, 9)), t + d, 2 * t + d)
        for k, (x, y) in enumerate(self.centres(), start=1):
            s.barrel(x, y, self.DRILL, PLATING, 0, 2 * t + d)
            s.flats[f"via {k}"] = (None, circle(x, y, 0.2, 32), t + d / 2)
        s.sides = {"hi": (1.0, _at_x(self.PAD), 0, t),
                   "lo": (0.0, _at_x(total - self.PAD), t + d, 2 * t + d)}
        return s

    def read(self, got):
        return {"ohm": 1.0 / got["i:hi"],
                **{f"via:{k}": got[f"i:via {k}"] / got["i:lo"]
                   for k in range(1, self.N + 1)}}

    def fypa(self, mesh_size=None):
        top, bottom, total = self.strips()
        ra = box(0, 0, self.PAD, self.W)
        rb = box(total - self.PAD, 0, total, self.W)
        ohm, amps = fypa_two_layer(top, bottom, self.t, self.d, self.centres(),
                                   self.DRILL, [(TOP, ra, ra.centroid)],
                                   [(BOTTOM, rb, rb.centroid)], mesh_size)
        return {"ohm": ohm, **{f"via:{k}": a for k, a in enumerate(amps, start=1)}}


class ViaField(Case):
    """Current passing along two planes through a field of vias that join
    them. Both planes are fed alike, so no current changes layer: the case
    asks only what a via does to current going past it. One row of the field
    is solved, cut half way to the rows beside it and along its middle."""

    N, DRILL = 10, 0.3

    def __init__(self, pitch: float, t_cu: float = 0.035, dielectric: float = 1.5):
        self.p, self.t, self.d = pitch, t_cu, dielectric
        self.length = self.N * pitch
        self.name = f"via_field_pitch{pitch:g}_cu{t_cu * 1e3:g}_diel{dielectric:g}"
        self.title = (f"Current along two planes past a field of vias, "
                      f"{pitch:g} mm pitch, {t_cu * 1e3:g} µm copper, "
                      f"{dielectric:g} mm dielectric")

    def centres(self):
        return [((k + 0.5) * self.p, 0.0) for k in range(self.N)]

    def solid(self, fineness):
        t, d, h = self.t, self.d, self.p / 2
        s = Solid(fineness, symmetry=2.0, clip=box(-9, 0, 99, 9), z_first=0.012,
                  h_max=0.2)
        for z in (0.0, t + d):
            s.add(box(0, -h, self.length, h), z, z + t)
        for x, y in self.centres():
            s.barrel(x, y, self.DRILL, PLATING, 0, 2 * t + d)
        s.sides = {"hi": (1.0, _at_x(0), 0, 2 * t + d),
                   "lo": (0.0, _at_x(self.length), 0, 2 * t + d)}
        return s

    def bare(self) -> float:
        """The same planes with no vias in them."""
        return self.length / self.p / (2 * SIGMA_S_PER_MM * self.t)

    def fypa(self, mesh_size=None):
        h, x1 = self.p / 2, self.length
        ea, ra, pa = _edge_contact((0, h), (0, -h))
        eb, rb, pb = _edge_contact((x1, -h), (x1, h))
        strip = shapely.union_all([box(0, -h, x1, h), ea, eb])
        ohm, _ = fypa_two_layer(
            strip, strip, self.t, self.d, self.centres(), self.DRILL,
            [(TOP, ra, pa), (BOTTOM, ra, pa)], [(TOP, rb, pb), (BOTTOM, rb, pb)],
            mesh_size)
        return {"ohm": ohm}


class LayerChange(Case):
    """A narrow trace that changes layer through one via with a round pad
    on each layer. ``back``: the lower trace returns under the upper one,
    otherwise it goes straight on. Half is solved."""

    DRILL, PAD_D, RUN = 0.3, 0.6, 2.0

    def __init__(self, w: float, t_cu: float, dielectric: float, back: bool = False):
        self.w, self.t, self.d, self.back = w, t_cu, dielectric, back
        self.name = (f"layer_change_w{w:g}_cu{t_cu * 1e3:g}_diel{dielectric:g}"
                     + ("_back" if back else ""))
        self.title = (f"Layer change, {w:g} mm trace, {t_cu * 1e3:g} µm copper, "
                      f"{dielectric:g} mm dielectric, "
                      + ("lower trace turns back" if back else "straight on"))

    def _arm(self, side: int, sides: int) -> Polygon:
        x = side * self.RUN
        return shapely.union_all([
            box(min(0, x), -self.w / 2, max(0, x), self.w / 2),
            circle(0, 0, self.PAD_D / 2, sides)])

    def solid(self, fineness):
        t, d = self.t, self.d
        lower = -1 if self.back else 1
        s = Solid(fineness, symmetry=2.0, clip=box(-9, 0, 9, 9), z_first=0.010,
                  h_max=0.08)
        sides = 4 * round(12 * fineness)
        s.add(self._arm(-1, sides), 0, t)
        s.add(self._arm(lower, sides), t + d, 2 * t + d)
        s.barrel(0, 0, self.DRILL, PLATING, 0, 2 * t + d)
        s.sides = {"hi": (1.0, _at_x(-self.RUN), 0, t),
                   "lo": (0.0, _at_x(lower * self.RUN), t + d, 2 * t + d)}
        return s

    def fypa(self, mesh_size=None):
        def end(side):
            x, h = side * self.RUN, self.w / 2
            return _edge_contact((x, -side * h), (x, side * h))
        lower = -1 if self.back else 1
        ea, ra, pa = end(-1)
        eb, rb, pb = end(lower)
        ohm, _ = fypa_two_layer(
            shapely.union_all([self._arm(-1, 128), ea]),
            shapely.union_all([self._arm(lower, 128), eb]), self.t, self.d,
            [(0.0, 0.0)], self.DRILL, [(TOP, ra, pa)], [(BOTTOM, rb, pb)], mesh_size)
        return {"ohm": ohm}


class LeadPad(Case):
    """A gull-wing lead soldered to a pad at the end of a trace.

    Pad 1.5 x 0.6 mm; lead 0.4 mm wide and 0.2 mm thick with a 0.8 mm foot
    0.3 mm in from the pad's outer end; 50 µm of solder. ``fillet``: solder
    wets the whole pad and climbs the lead's sides in three steps to 0.15
    mm; otherwise it lies only under the foot. ``through``: the current
    does not leave by the lead but goes on into a second trace at the far
    end of the pad. The lead leaves the board at the pad's inner end."""

    PAD, PAD_W, FOOT0, FOOT1, LEAD_W, LEAD_T = 1.5, 0.6, 0.3, 1.1, 0.4, 0.2
    SOLDER, RISE, RUN = 0.05, 0.6, 2.0

    def __init__(self, w: float, t_cu: float, fillet: bool, through: bool = False):
        self.w, self.t, self.fillet, self.through = w, t_cu, fillet, through
        self.name = (f"lead_w{w:g}_cu{t_cu * 1e3:g}"
                     f"_{'fillet' if fillet else 'thin'}"
                     + ("_through" if through else ""))
        self.title = (f"Lead on a pad, {w:g} mm trace, {t_cu * 1e3:g} µm copper, "
                      + ("solder fillets" if fillet else "solder under the foot only")
                      + (", current passing through the pad" if through else ""))

    def copper(self) -> Polygon:
        pad = box(0, -self.PAD_W / 2, self.PAD, self.PAD_W / 2)
        end = self.PAD + (self.RUN if self.through else 0.0)
        return shapely.union_all([pad, box(-self.RUN, -self.w / 2,
                                           end if self.through else 0.1, self.w / 2)])

    def solid(self, fineness):
        t = self.t
        s = Solid(fineness, symmetry=2.0, clip=box(-9, 0, 99, 9), z_first=0.010,
                  h_max=0.08, z_max=0.1,
                  sigma={"copper": SIGMA_S_PER_MM, "solder": SIGMA_SOLDER,
                         "lead": SIGMA_LEAD})
        pad = box(0, -self.PAD_W / 2, self.PAD, self.PAD_W / 2)
        foot = box(self.FOOT0, -self.LEAD_W / 2, self.FOOT1, self.LEAD_W / 2)
        s.add(self.copper(), 0, t)
        z = t
        if self.fillet:
            step = 0.05
            for i in range(3):
                g = [0.0, 0.10, 0.05][i]
                shape = pad if i == 0 else foot.buffer(g, join_style="mitre")
                s.add(shape.intersection(pad), z + i * step, z + (i + 1) * step,
                      "solder")
        else:
            s.add(foot, z, z + self.SOLDER, "solder")
        z += self.SOLDER
        s.add(foot, z, z + self.LEAD_T, "lead")
        leg = box(self.FOOT1 - self.LEAD_T, -self.LEAD_W / 2, self.FOOT1,
                  self.LEAD_W / 2)
        s.add(leg, z + self.LEAD_T, z + self.LEAD_T + self.RISE, "lead")
        s.lines = [(foot.exterior, 0.012), (box(-0.01, -self.w / 2, 0.01, self.w / 2), 0.02)]
        s.sides = {"hi": (1.0, _at_x(-self.RUN), 0, t)}
        if self.through:
            s.sides["lo"] = (0.0, _at_x(self.PAD + self.RUN), 0, t)
        else:
            s.flats["lo"] = (0.0, leg, z + self.LEAD_T + self.RISE)
        # The board side of the pad: how far it is from one voltage.
        s.flats["pad"] = (None, pad, 0.0)
        return s

    def read(self, got):
        amps = got["i:hi"]
        copper = got["p:copper"] / amps ** 2
        # FYPA has no solder and no lead, so where the current leaves by the
        # lead it is compared with the resistance of the board's copper.
        # Current that only passes the pad comes back to the copper, and
        # FYPA's answer stands for the whole of it.
        return {"ohm": 1.0 / amps if self.through else copper,
                "copper_ohm": copper,
                "total_ohm": 1.0 / amps,
                "solder_ohm": got["p:solder"] / amps ** 2,
                "lead_ohm": got["p:lead"] / amps ** 2,
                "pad_spread_ohm": (got["hi:pad"] - got["lo:pad"]) / amps}

    def fypa(self, mesh_size=None):
        h = self.w / 2
        pad = box(0, -self.PAD_W / 2, self.PAD, self.PAD_W / 2)
        ea, ra, pa = _edge_contact((-self.RUN, h), (-self.RUN, -h))
        shapes = [self.copper(), ea]
        x1 = self.PAD + self.RUN
        if self.through:
            eb, rb, pb = _edge_contact((x1, -h), (x1, h))
            shapes.append(eb)
        lay = layer(shapely.union_all(shapes), "Top", self.t)
        if not self.through:
            sol = solve([lay], [drive([(lay, ra, pa)], [(lay, pad)])], mesh_size)
            pb = pad.centroid
        else:
            # A pin that takes no current still ties its pad together: a
            # second, zero-amp source puts the pad patch in the solve.
            sol = solve([lay], [drive([(lay, ra, pa)], [(lay, rb, pb)]),
                                drive([(lay, ra, pa)], [(lay, pad)], 0.0)],
                        mesh_size)
        return {"ohm": abs(sol.v_at(0, pa.x, pa.y) - sol.v_at(0, pb.x, pb.y))}


CALIBRATION: list[Case] = [
    Bar(), Bend(), OneVia(0.035, 0.3, 0.025, 1.5), OneVia(0.140, 0.3, 0.025, 1.5),
    OneVia(0.070, 0.3, 0.025, 0.2), OneVia(0.035, 0.1, 0.012, 0.1)]
ARRAYS: list[Case] = [
    ViaArray(n, pad, t, d) for n in (3, 5) for pad in (False, True)
    for t, d in ((0.035, 1.5), (0.035, 0.2), (0.070, 0.2))
] + [ViaArray(3, False, 0.035, 1.5, sheet=True)]
FIELDS: list[Case] = [ViaField(1.0), ViaField(0.6), ViaField(1.0, 0.070, 0.2)]
LADDERS: list[Case] = [Ladder(0.035, 1.5), Ladder(0.070, 1.5), Ladder(0.070, 0.2)]
LEADS: list[Case] = [
    LeadPad(0.3, 0.035, True), LeadPad(0.3, 0.035, False),
    LeadPad(0.6, 0.035, True), LeadPad(0.3, 0.140, True),
    LeadPad(0.3, 0.035, True, through=True)]
CHANGES: list[Case] = [
    LayerChange(0.3, 0.035, 1.5), LayerChange(0.3, 0.070, 1.5),
    LayerChange(0.3, 0.140, 1.5), LayerChange(0.3, 0.140, 1.5, back=True),
    LayerChange(0.2, 0.140, 1.5), LayerChange(0.3, 0.070, 0.2),
    LayerChange(0.3, 0.140, 0.2)]
CASES: list[Case] = [*CALIBRATION, *ARRAYS, *FIELDS, *LADDERS, *LEADS, *CHANGES]


# ------------------------------------------------------------ reference file

def run_elmer_all(only: str = "", workers: int = 4) -> dict:
    """Solve every case (or those whose name contains ``only``) in Elmer."""
    ref = load_reference() if only and REFERENCE.is_file() else {"cases": {}}
    ref = {
        "program": "Elmer FEM 26.1 (ElmerSolver 9.0, compiled 2026-01-20), "
                   "StatCurrentSolve",
        "source": "https://www.nic.funet.fi/pub/sci/physics/elmer/bin/windows/"
                  "rel26.1/ElmerFEM-nogui-nompi-Windows-AMD64-rel26.1.zip",
        "sha256": "8ce866cc6ff16a842f01edc1dc56c9a801cdd758210ec02cf1353398e6839455",
        "mesher": f"gmsh {importlib.import_module('gmsh').__version__} in plan, "
                  "extruded to 15-node wedges by the script",
        "script": "studies/elmer_cases.py --run-elmer",
        "conductivity_s_per_mm": {"copper": SIGMA_S_PER_MM,
                                  "solder": SIGMA_SOLDER, "lead": SIGMA_LEAD},
        "fineness": list(FINENESS),
        "note": ("Each case on three meshes, every element size divided by "
                 "the fineness. Resistances in ohms, via currents in A per "
                 "amp. 'balance' is current in over current out, less one."),
        "cases": ref["cases"],
    }
    # gmsh is one per process and not thread safe, so each solve is its own
    # process and the threads here only wait.
    jobs = [(c, f) for c in CASES if only in c.name for f in FINENESS]

    def one(job):
        case, f = job
        done = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--one", case.name, repr(f)],
            capture_output=True, text=True, cwd=REPO_ROOT)
        if done.returncode:
            raise RuntimeError(f"{case.name} at {f}:\n{done.stdout}{done.stderr}")
        got = json.loads(done.stdout.splitlines()[-1])
        print(f"{case.name} x{f:g}: {got['ohm'] * 1e3:.6f} mOhm, "
              f"{got['elements']} wedges, balance {got['balance']:+.1e}", flush=True)
        return got

    with ThreadPoolExecutor(workers) as pool:
        answers = list(pool.map(one, jobs))
    for (case, _f), got in zip(jobs, answers):
        ref["cases"].setdefault(case.name, {})
        entry = ref["cases"][case.name]
        if entry.get("title") != case.title or len(entry.get("meshes", [])) >= len(FINENESS):
            entry.clear()
            entry.update(title=case.title, meshes=[])
        entry["meshes"].append(got)
    ref["cases"] = {c.name: ref["cases"][c.name] for c in CASES
                    if c.name in ref["cases"]}
    return ref


def save_reference(ref: dict) -> None:
    text = json.dumps(ref, indent=1) + "\n"
    REFERENCE.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))


def load_reference() -> dict:
    return json.loads(REFERENCE.read_text(encoding="utf-8"))


def finest(ref: dict, name: str) -> dict:
    return ref["cases"][name]["meshes"][-1]


def change(ref: dict, name: str, key: str) -> list[float]:
    """Relative change of one figure at each refinement."""
    v = [m[key] for m in ref["cases"][name]["meshes"]]
    return [b / a - 1.0 for a, b in zip(v, v[1:])]


# ------------------------------------------------------------------- tables

def markdown(ref: dict, mesh_size: float | None = None) -> str:
    out = ["| Case | Figure | Elmer | Last two refinements | FYPA | Difference |",
           "|---|---|---|---|---|---|"]
    for case in CASES:
        if case.name not in ref["cases"]:
            continue
        got, best = case.fypa(mesh_size), finest(ref, case.name)
        for key, value in got.items():
            unit, k = ("mΩ", 1e3) if key == "ohm" else ("A", 1.0)
            steps = ", ".join(f"{c:+.3%}" for c in change(ref, case.name, key))
            out.append(
                f"| {case.title} | {key} | {best[key] * k:.5f} {unit} | {steps} | "
                f"{value * k:.5f} {unit} | {value / best[key] - 1:+.2%} |")
        for key in ("total_ohm", "copper_ohm", "solder_ohm", "lead_ohm", "pad_spread_ohm"):
            if key in best:
                steps = ", ".join(f"{c:+.3%}" for c in change(ref, case.name, key))
                out.append(f"| {case.title} | {key} | {best[key] * 1e3:.5f} mΩ | "
                           f"{steps} | - | - |")
    return "\n".join(out) + "\n"


def main() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8")
    if "--one" in sys.argv:
        name, f = sys.argv[sys.argv.index("--one") + 1:][:2]
        case = next(c for c in CASES if c.name == name)
        print(json.dumps(case.elmer(float(f))))
        return
    if "--run-elmer" in sys.argv:
        rest = sys.argv[sys.argv.index("--run-elmer") + 1:]
        save_reference(run_elmer_all(rest[0] if rest else ""))
    print(markdown(load_reference()))


if __name__ == "__main__":
    main()
