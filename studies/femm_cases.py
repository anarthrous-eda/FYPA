"""FYPA against FEMM on shapes that have no formula.

FEMM (Finite Element Method Magnetics, by David Meeker, femm.info) is a free
two-dimensional and axisymmetric field solver in wide use. Its current-flow
solver shares no code with FYPA. This study gives both programs the same
copper and the same terminals and compares what they return:

* **One via as a solid of revolution** (axisymmetric): two planes with real
  thickness joined by a plated barrel. Compared with the study's own 3D
  solve (``studies/via_3d_axisymmetric.py``) and with FYPA's model of a via.
* **A neck-down**: a wide strip narrowing to a fifth of its width.
* **A thermal relief**: a pad joined to a plane by four spokes, off centre,
  so the spokes share unequally.
* **A hatched pour**: a strip of square-hatched copper between two solid
  ends.
* **A via array**: nine vias under a pad in a plane fed from one edge. FEMM
  gives the conductance matrix of the sheet between the ten equipotentials
  (ten solves); the barrels are then added as lumped resistors, which is
  exact because the problem is linear.

What it does and does not show: FEMM also uses first-order triangles, and
its mesh comes from the same mesh generator (Triangle), so this is an
independent program, not an independent method. It checks FYPA's assembly,
terminals, via coupling and current density on shapes no formula covers.

FEMM is not needed to run the tests. Its answers are stored, with its
version, mesh sizes and element counts, in ``studies/femm_reference.json``,
and this file is the script that made them:

    uv run python studies/femm_cases.py            # FYPA against the stored answers
    uv run python studies/femm_cases.py --run-femm # solve again in FEMM and store

``--run-femm`` needs FEMM 4.2 (``C:\\femm42\\bin\\femm.exe``, or the path in
the environment variable ``FEMM_EXE``).
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402
import shapely  # noqa: E402
from shapely.geometry import Point, Polygon, box  # noqa: E402

from fypa.validation.core import (  # noqa: E402
    FINE_DENSITY_MESH_MM,
    FINE_MESH_MM,
    RS_1OZ,
    SIGMA_S_PER_MM,
    T_1OZ_MM,
    drive,
    j_near,
    layer,
    solve,
)
from fypa.validation.shapes import _edge_contact  # noqa: E402
from pdnsolver import problem as P  # noqa: E402
from studies.via_3d_axisymmetric import CASES as VIA_CASES  # noqa: E402
from studies.via_3d_axisymmetric import via_3d, via_model  # noqa: E402

REFERENCE = Path(__file__).with_name("femm_reference.json")
SIGMA_S_PER_M = SIGMA_S_PER_MM * 1e3
CIRCLE_QUAD_SEGS = 32          # a circle is drawn with 128 sides in both programs


# --------------------------------------------------------------------- FEMM

def femm_exe() -> Path | None:
    """Where FEMM is, or ``None`` when it is not installed."""
    for cand in (os.environ.get("FEMM_EXE"), r"C:\femm42\bin\femm.exe"):
        if cand and Path(cand).is_file():
            return Path(cand)
    return None


def _lua_path(path: Path) -> str:
    return str(path).replace("\\", "\\\\")


class FemmScript:
    """One FEMM current-flow problem as a Lua script."""

    def __init__(self, axisymmetric: bool = False,
                 depth_mm: float = T_1OZ_MM) -> None:
        kind = "axi" if axisymmetric else "planar"
        self.lines = [
            "newdocument(3)",
            f'ci_probdef("millimeters","{kind}",0,1e-10,{depth_mm!r},30)',
            f'ci_addmaterial("cu",{SIGMA_S_PER_M!r},{SIGMA_S_PER_M!r},1,1,0,0)',
        ]
        self.conductors: list[str] = []
        self._segments: list[tuple[tuple[float, float], tuple[float, float]]] = []

    def add(self, line: str) -> None:
        self.lines.append(line)

    def ring(self, coords) -> None:
        pts = [(float(x), float(y)) for x, y in coords]
        if pts[0] == pts[-1]:
            pts = pts[:-1]
        for x, y in pts:
            self.add(f"ci_addnode({x!r},{y!r})")
        for i, a in enumerate(pts):
            b = pts[(i + 1) % len(pts)]
            self.add(f"ci_addsegment({a[0]!r},{a[1]!r},{b[0]!r},{b[1]!r})")
            self._segments.append((a, b))

    def copper(self, shape: Polygon, size_mm: float) -> None:
        """The copper: its outline, its holes (left unmeshed) and one block
        label with the largest element allowed."""
        self.ring(shape.exterior.coords)
        for hole in shape.interiors:
            self.ring(hole.coords)
            p = Polygon(hole).representative_point()
            self.add(f"ci_addblocklabel({p.x!r},{p.y!r})")
            self.add(f"ci_selectlabel({p.x!r},{p.y!r})")
            self.add('ci_setblockprop("<No Mesh>",1,0,0) ci_clearselected()')
        self.label(shape.representative_point(), size_mm)

    def label(self, point, size_mm: float) -> None:
        self.add(f"ci_addblocklabel({point.x!r},{point.y!r})")
        self.add(f"ci_selectlabel({point.x!r},{point.y!r})")
        self.add(f'ci_setblockprop("cu",0,{size_mm!r},0) ci_clearselected()')

    def conductor(self, name: str, on, volts: float = 0.0) -> None:
        """Hold every boundary segment for which ``on(a, b)`` is true (both
        end points) at one potential."""
        self.add(f'ci_addconductorprop("{name}",{volts!r},0,1)')
        self.conductors.append(name)
        hits = [(a, b) for a, b in self._segments if on(a, b)]
        if not hits:
            raise ValueError(f"conductor {name}: no boundary segment matches")
        for a, b in hits:
            mx, my = 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
            self.add(f"ci_selectsegment({mx!r},{my!r})")
        self.add(f'ci_setsegmentprop("<None>",0,1,0,0,"{name}") '
                 "ci_clearselected()")

    def set_volts(self, name: str, volts: float) -> None:
        self.add(f'ci_modifyconductorprop("{name}",1,{volts!r})')

    def solve(self, fec: Path) -> None:
        self.add(f'ci_saveas("{_lua_path(fec)}")')
        self.add("ci_analyze(1)")
        self.add("ci_loadsolution()")

    def text(self) -> str:
        return "\n".join(self.lines) + "\nquit()\n"


def run_femm(script: FemmScript, name: str) -> dict[str, list[float]]:
    """Run a script whose ``write`` lines put ``key v1 v2 ...`` in the
    output file. Returns ``{key: [values]}``."""
    exe = femm_exe()
    if exe is None:
        raise RuntimeError("FEMM is not installed (set FEMM_EXE)")
    with tempfile.TemporaryDirectory(prefix="fypa_femm_") as tmp:
        work = Path(tmp)
        out = work / f"{name}.out"
        text = script.text().replace("@OUT@", _lua_path(out)).replace(
            "@FEC@", _lua_path(work / f"{name}.fec"))
        lua = work / f"{name}.lua"
        lua.write_text(text, encoding="ascii")
        subprocess.run([str(exe), f"-lua-script={lua}", "-windowhide"],
                       check=True, timeout=3600)
        if not out.is_file():
            raise RuntimeError(f"FEMM wrote no result for {name}")
        result: dict[str, list[float]] = {}
        for line in out.read_text().splitlines():
            key, *vals = line.split()
            result[key] = [float(v) for v in vals]
        return result


def _open_out(script: FemmScript) -> None:
    script.add('h = openfile("@OUT@","w")')


def _write(script: FemmScript, key: str, *exprs: str) -> None:
    fmt = " ".join(["%.12g"] * len(exprs))
    script.add(f'write(h, format("{key} {fmt}\\n", {", ".join(exprs)}))')


def _close_out(script: FemmScript) -> None:
    script.add("closefile(h)")


def _write_currents(script: FemmScript, key: str) -> None:
    """One line: the current out of every conductor, in order."""
    names = []
    for i, name in enumerate(script.conductors):
        script.add(f'vv{i},ii{i} = co_getconductorproperties("{name}")')
        names.append(f"ii{i}")
    _write(script, key, *names)


def _on_segment(p0, p1, tol: float = 1e-9):
    """Predicate: a boundary segment lying on the straight edge p0 -> p1."""
    (x0, y0), (x1, y1) = p0, p1
    length = math.hypot(x1 - x0, y1 - y0)

    def on(a, b) -> bool:
        for x, y in (a, b):
            cross = (x - x0) * (y1 - y0) - (y - y0) * (x1 - x0)
            along = ((x - x0) * (x1 - x0) + (y - y0) * (y1 - y0)) / length
            if abs(cross) / length > tol or not -tol <= along <= length + tol:
                return False
        return True
    return on


def _on_circle(cx: float, cy: float, r: float, tol: float = 1e-6):
    def on(a, b) -> bool:
        return all(abs(math.hypot(x - cx, y - cy) - r) < tol for x, y in (a, b))
    return on


def _extended(a, b, by: float):
    """The segment a -> b made ``by`` longer at each end."""
    length = math.hypot(b[0] - a[0], b[1] - a[1])
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    return ((a[0] - by * ux, a[1] - by * uy), (b[0] + by * ux, b[1] + by * uy))


def _disc(x: float, y: float, r: float) -> Polygon:
    return Point(x, y).buffer(r, quad_segs=CIRCLE_QUAD_SEGS)


# ------------------------------------------------------- 1. the via in 3D

def femm_via(t_cu: float, drill: float, plating: float, dielectric: float,
             divide: float, r_out: float = 5.0) -> tuple[float, int]:
    """(ohms, elements): the via of ``studies/via_3d_axisymmetric.py`` in
    FEMM's axisymmetric solver, elements ``1/divide`` of the copper and
    plating thickness."""
    r_d = drill / 2
    r_in = r_d - plating
    z1, z2, z3 = t_cu, t_cu + dielectric, 2 * t_cu + dielectric
    s = FemmScript(axisymmetric=True)
    s.add("ci_smartmesh(0)")
    s.ring([(r_in, 0), (r_d, 0), (r_out, 0), (r_out, z1), (r_d, z1),
            (r_d, z2), (r_out, z2), (r_out, z3), (r_d, z3), (r_in, z3)])
    # The barrel and the two planes are three blocks, each with its own size.
    s.add(f"ci_addsegment({r_d!r},0,{r_d!r},{z1!r})")
    s.add(f"ci_addsegment({r_d!r},{z2!r},{r_d!r},{z3!r})")
    s.conductor("hi", _on_segment((r_out, 0), (r_out, z1)), 1.0)
    s.conductor("lo", _on_segment((r_out, z2), (r_out, z3)), 0.0)
    s.label(Point(r_in + plating / 2, (z1 + z2) / 2), plating / divide)
    s.label(Point(0.5 * (r_d + r_out), z1 / 2), t_cu / divide)
    s.label(Point(0.5 * (r_d + r_out), (z2 + z3) / 2), t_cu / divide)
    s.solve(Path("@FEC@"))
    _open_out(s)
    _write_currents(s, "i")
    _write(s, "n", "co_numelements()")
    _close_out(s)
    got = run_femm(s, "via")
    return 1.0 / got["i"][0], int(got["n"][0])


def run_via_cases() -> list[dict]:
    rows = []
    for t_cu, drill, plating, dielectric in VIA_CASES:
        coarse, n1 = femm_via(t_cu, drill, plating, dielectric, 6.0)
        fine, n2 = femm_via(t_cu, drill, plating, dielectric, 12.0)
        rows.append({
            "copper_mm": t_cu, "drill_mm": drill, "plating_mm": plating,
            "dielectric_mm": dielectric,
            "femm_ohm_coarse": coarse, "elements_coarse": n1,
            "femm_ohm_fine": fine, "elements_fine": n2,
            # Second-order convergence of the resistance: one more step.
            "femm_ohm_extrapolated": fine + (fine - coarse) / 3.0,
        })
        print(f"via {t_cu} {drill} {plating} {dielectric}: "
              f"{coarse * 1e3:.5f} -> {fine * 1e3:.5f} mOhm", flush=True)
    return rows


# ------------------------------------------------------- planar cases

class Planar:
    """One planar case: the copper, two edge contacts, and what to read."""

    name = ""
    title = ""
    femm_sizes = (0.1, 0.05)      # largest element, coarse and fine, mm

    def shape(self) -> Polygon:
        raise NotImplementedError

    def edges(self):
        """((p0, p1), (p0, p1)): the edge current enters by and the edge it
        leaves by, each with the copper on the left of p0 -> p1."""
        raise NotImplementedError

    def points(self) -> dict[str, tuple[float, float]]:
        """Named points at which current density is compared."""
        return {}

    def cuts(self) -> dict[str, tuple[tuple[float, float], tuple[float, float]]]:
        """Named cut lines through which current is compared."""
        return {}

    # -- FEMM
    def femm(self, size: float) -> dict[str, float]:
        s = FemmScript()
        s.copper(self.shape(), size)
        e_in, e_out = self.edges()
        s.conductor("hi", _on_segment(*e_in), 1.0)
        s.conductor("lo", _on_segment(*e_out), 0.0)
        s.solve(Path("@FEC@"))
        _open_out(s)
        _write_currents(s, "i")
        _write(s, "n", "co_numelements()")
        self._femm_reads(s)
        _close_out(s)
        return self._femm_result(run_femm(s, self.name))

    def _femm_reads(self, s: FemmScript) -> None:
        for i, (x, y) in enumerate(self.points().values()):
            s.add(f"pv,pjx,pjy = co_getpointvalues({x!r},{y!r})")
            _write(s, f"j{i}", "pjx", "pjy")
        for i, (a, b) in enumerate(self.cuts().values()):
            s.add("co_clearcontour()")
            s.add(f"co_addcontour({a[0]!r},{a[1]!r})")
            s.add(f"co_addcontour({b[0]!r},{b[1]!r})")
            # FEMM returns the integral as a complex number whose real part
            # is the current through the contour (the imaginary part is the
            # tangential integral).
            s.add("ci1 = co_lineintegral(1)")
            _write(s, f"cut{i}", "re(ci1)")

    def _femm_result(self, got: dict[str, list[float]]) -> dict[str, float]:
        amps = got["i"][0]                 # at 1 V
        out = {"squares": 1.0 / amps / RS_1OZ, "elements": got["n"][0]}
        for i, key in enumerate(self.points()):
            jx, jy = got[f"j{i}"]          # A/m^2 at 1 V; scale to 1 A
            out[f"j:{key}"] = math.hypot(jx, jy) * 1e-6 / amps
        for i, key in enumerate(self.cuts()):
            out[f"cut:{key}"] = abs(got[f"cut{i}"][0]) / amps
        return out

    # -- FYPA
    def fypa(self, mesh_size: float | None) -> dict[str, float]:
        (a0, a1), (b0, b1) = self.edges()
        ext_a, reg_a, pt_a = _edge_contact(a0, a1)
        ext_b, reg_b, pt_b = _edge_contact(b0, b1)
        lay = layer(shapely.union_all([self.shape(), ext_a, ext_b]))
        sol = solve([lay], [drive([(lay, reg_a, pt_a)], [(lay, reg_b, pt_b)],
                                  1.0)], mesh_size)
        drop = abs(sol.v_at(0, pt_a.x, pt_a.y) - sol.v_at(0, pt_b.x, pt_b.y))
        out = {"squares": drop / RS_1OZ}
        if self.points():
            faces = sol.faces(0)
            for key, (x, y) in self.points().items():
                out[f"j:{key}"] = j_near(faces, x, y)[0]
        for key, (a, b) in self.cuts().items():
            # Drawn past the copper at both ends, as a user draws a cut.
            out[f"cut:{key}"] = abs(sol.cut(0, *_extended(a, b, 0.2)))
        return out


class NeckDown(Planar):
    """A 10 mm strip narrowing to 2 mm for 5 mm."""

    name = "neck_down"
    title = "Neck-down: 10 mm strip narrowing to 2 mm for 5 mm"

    def shape(self) -> Polygon:
        return Polygon([(0, -5), (10, -5), (10, -1), (15, -1), (15, -5),
                        (25, -5), (25, 5), (15, 5), (15, 1), (10, 1), (10, 5),
                        (0, 5)])

    def edges(self):
        return ((0, 5), (0, -5)), ((25, -5), (25, 5))

    def points(self):
        return {"middle of the neck": (12.5, 0.0),
                "neck, 1 mm in from its mouth, on the axis": (11.0, 0.0),
                "wide part, 2 mm before the neck, on the axis": (8.0, 0.0),
                "wide part, in the dead corner": (9.0, 4.0)}


class ThermalRelief(Planar):
    """A round pad in a plane, joined by four spokes, nearer one edge."""

    name = "thermal_relief"
    title = ("Thermal relief: 2 mm pad, 0.5 mm gap, four 0.5 mm spokes, "
             "in a 20 x 12 mm plane")
    PAD = (6.0, 5.0)
    R_PAD, R_GAP, SPOKE = 1.0, 1.5, 0.5
    R_DRILL = 0.4
    femm_sizes = (0.08, 0.04)

    def _plane(self) -> Polygon:
        cx, cy = self.PAD
        gap = _disc(cx, cy, self.R_GAP).difference(_disc(cx, cy, self.R_PAD))
        half = self.SPOKE / 2
        spokes = shapely.union_all([
            box(cx - self.R_GAP - 0.2, cy - half, cx + self.R_GAP + 0.2, cy + half),
            box(cx - half, cy - self.R_GAP - 0.2, cx + half, cy + self.R_GAP + 0.2)])
        return box(0, 0, 20, 12).difference(gap.difference(spokes))

    def shape(self) -> Polygon:
        # For FEMM the pad's drill circle is a hole whose rim is the terminal.
        return self._plane().difference(_disc(*self.PAD, self.R_DRILL))

    def cuts(self):
        cx, cy = self.PAD
        r = 0.5 * (self.R_PAD + self.R_GAP)
        w = self.SPOKE / 2         # each cut spans its spoke exactly
        return {"spoke towards the far edge": ((cx + r, cy - w), (cx + r, cy + w)),
                "spoke away from it": ((cx - r, cy - w), (cx - r, cy + w)),
                "spoke towards the near side": ((cx - w, cy - r), (cx + w, cy - r)),
                "spoke towards the far side": ((cx - w, cy + r), (cx + w, cy + r))}

    def femm(self, size: float) -> dict[str, float]:
        s = FemmScript()
        s.copper(self.shape(), size)
        s.conductor("hi", _on_circle(*self.PAD, self.R_DRILL), 1.0)
        s.conductor("lo", _on_segment((20, 0), (20, 12)), 0.0)
        s.solve(Path("@FEC@"))
        _open_out(s)
        _write_currents(s, "i")
        _write(s, "n", "co_numelements()")
        self._femm_reads(s)
        _close_out(s)
        return self._femm_result(run_femm(s, self.name))

    def fypa(self, mesh_size: float | None) -> dict[str, float]:
        ext, reg, pt = _edge_contact((20, 0), (20, 12))
        lay = layer(shapely.union_all([self._plane(), ext]))
        pad = _disc(*self.PAD, self.R_DRILL)
        sol = solve([lay], [drive([(lay, pad)], [(lay, reg, pt)], 1.0)],
                    mesh_size)
        drop = abs(sol.v_at(0, *self.PAD) - sol.v_at(0, pt.x, pt.y))
        out = {"squares": drop / RS_1OZ}
        for key, (a, b) in self.cuts().items():
            # Drawn past the copper at both ends, as a user draws a cut.
            out[f"cut:{key}"] = abs(sol.cut(0, *_extended(a, b, 0.2)))
        return out


class HatchedPour(Planar):
    """Square hatch, 0.2 mm tracks on a 0.6 mm pitch, between solid ends."""

    name = "hatched_pour"
    title = ("Hatched pour: 0.2 mm tracks on a 0.6 mm pitch, 7.8 x 4.8 mm, "
             "between solid ends")
    TRACK, PITCH = 0.2, 0.6
    NX, NY = 13, 8
    femm_sizes = (0.04, 0.02)

    def shape(self) -> Polygon:
        gap = self.PITCH - self.TRACK
        x0, width = 2.0, self.NY * self.PITCH
        length = self.NX * self.PITCH
        holes = [box(x0 + i * self.PITCH + self.TRACK / 2,
                     j * self.PITCH + self.TRACK / 2,
                     x0 + i * self.PITCH + self.TRACK / 2 + gap,
                     j * self.PITCH + self.TRACK / 2 + gap)
                 for i in range(self.NX) for j in range(self.NY)]
        return box(0, 0, x0 + length + 2.0, width).difference(
            shapely.union_all(holes))

    def edges(self):
        x1 = 2.0 + self.NX * self.PITCH + 2.0
        w = self.NY * self.PITCH
        return ((0, w), (0, 0)), ((x1, 0), (x1, w))

    def points(self):
        # The middle of a track running along the current, half way between
        # two crossings, in the middle of the hatch.
        x = 2.0 + 6 * self.PITCH + self.PITCH / 2
        return {"middle of a track along the current": (x, 4 * self.PITCH)}


PLANAR: list[Planar] = [NeckDown(), ThermalRelief(), HatchedPour()]


# ------------------------------------------------------- the via array

class ViaArray:
    """Nine vias under a pad, in a plane fed from one edge."""

    name = "via_array"
    title = ("Nine vias (0.3 mm drill, 1 mm pitch) in a 20 x 12 mm plane fed "
             "from one edge, joined below by an ideal pad")
    CENTRE = (15.0, 5.0)
    PITCH, R_DRILL = 1.0, 0.15
    PLATING, LENGTH = 0.025, 1.535
    femm_sizes = (0.16, 0.08)     # ten solves each; 0.08 and 0.04 agree to 1e-5

    def centres(self) -> list[tuple[float, float]]:
        cx, cy = self.CENTRE
        return [(cx + i * self.PITCH, cy + j * self.PITCH)
                for j in (-1, 0, 1) for i in (-1, 0, 1)]

    def labels(self) -> list[str]:
        col = {-1: "nearest the feed", 0: "middle column", 1: "furthest from the feed"}
        row = {-1: "row nearest the plane edge", 0: "middle row", 1: "row furthest from the plane edge"}
        return [f"{row[j]}, {col[i]}" for j in (-1, 0, 1) for i in (-1, 0, 1)]

    def barrel_ohm(self) -> float:
        d, p = 2 * self.R_DRILL, self.PLATING
        return self.LENGTH / (SIGMA_S_PER_MM * math.pi * (d * p - p * p))

    def plane(self) -> Polygon:
        return box(0, 0, 20, 12)

    def femm(self, size: float) -> dict[str, float]:
        """The sheet's conductance matrix between the feed edge and the nine
        drill circles, then the barrels as lumped resistors to one node."""
        shape = self.plane().difference(shapely.union_all(
            [_disc(x, y, self.R_DRILL) for x, y in self.centres()]))
        s = FemmScript()
        s.copper(shape, size)
        s.conductor("c0", _on_segment((0, 12), (0, 0)), 0.0)
        for k, (x, y) in enumerate(self.centres(), start=1):
            s.conductor(f"c{k}", _on_circle(x, y, self.R_DRILL), 0.0)
        _open_out(s)
        n = len(s.conductors)
        for k in range(n):
            if k:
                s.set_volts(f"c{k - 1}", 0.0)
                s.add("co_close()")
            s.set_volts(f"c{k}", 1.0)
            s.solve(Path("@FEC@"))
            _write_currents(s, f"g{k}")
        _write(s, "n", "co_numelements()")
        _close_out(s)
        got = run_femm(s, self.name)
        g = np.array([got[f"g{k}"] for k in range(n)])   # g[k][m]: current out
        g = 0.5 * (g + g.T)                              # of m with k at 1 V
        return {"elements": got["n"][0], **self._network(g)}

    def _network(self, g: np.ndarray) -> dict[str, float]:
        """1 A into the feed edge, out through the barrels to one node."""
        n = g.shape[0]
        gb = 1.0 / self.barrel_ohm()
        # Unknowns: the ten sheet terminals, then the common node (held at 0).
        a = g.copy()
        rhs = np.zeros(n)
        rhs[0] = 1.0
        for k in range(1, n):
            a[k, k] += gb
        v = np.linalg.solve(a, rhs)
        out = {"squares": v[0] / RS_1OZ}
        for label, vk in zip(self.labels(), v[1:]):
            out[f"via:{label}"] = vk * gb
        return out

    def fypa(self, mesh_size: float | None) -> dict[str, float]:
        ext, reg, pt = _edge_contact((0, 12), (0, 0))
        lay = layer(shapely.union_all([self.plane(), ext]))
        feed, common = P.NodeID(), P.NodeID()
        conns = [P.Connection(layer=lay, point=pt, node_id=feed, region=reg)]
        elements: list[P.BaseLumped] = []
        for x, y in self.centres():
            node = P.NodeID()
            conns.append(P.Connection(layer=lay, point=Point(x, y),
                                      node_id=node,
                                      region=_disc(x, y, self.R_DRILL)))
            elements.append(P.Resistor(a=node, b=common,
                                       resistance=self.barrel_ohm()))
        elements.append(P.CurrentSource(f=common, t=feed, current=1.0))
        sol = solve([lay], [P.Network(connections=conns, elements=elements)],
                    mesh_size)
        v_feed = sol.v_at(0, pt.x, pt.y)
        gb = 1.0 / self.barrel_ohm()
        v_vias = [sol.v_at(0, x, y) for x, y in self.centres()]
        # The common node: the barrels together carry the whole amp.
        v_common = (sum(v_vias) * gb - 1.0) / (len(v_vias) * gb)
        out = {"squares": (v_feed - v_common) / RS_1OZ}
        for label, (x, y), vk in zip(self.labels(), self.centres(), v_vias):
            out[f"via:{label}"] = (vk - v_common) * gb
            # The same current as the Current Cut tool reads it: what enters
            # a square drawn round the via.
            out[f"cutvia:{label}"] = -sol.loop(0, x, y, 0.4)
        return out


VIA_ARRAY = ViaArray()


# ------------------------------------------------------- reference file

def run_femm_all() -> dict:
    """Solve every case in FEMM. Slow (several minutes)."""
    ref: dict = {
        "program": "FEMM 4.2, 22 Oct 2023, 64-bit (femm.info), current flow",
        "script": "studies/femm_cases.py --run-femm",
        "copper": {"conductivity_s_per_m": SIGMA_S_PER_M,
                   "thickness_mm": T_1OZ_MM},
        "note": ("Each case is solved at two element sizes. Resistances are "
                 "in squares of one-ounce copper; current density in A/mm^2 "
                 "and currents in A, per amp through the shape."),
        "via": run_via_cases(),
        "planar": {},
    }
    for case in [*PLANAR, VIA_ARRAY]:
        sizes = case.femm_sizes
        coarse = case.femm(sizes[0])
        fine = case.femm(sizes[1])
        ref["planar"][case.name] = {
            "title": case.title,
            "element_mm": list(sizes),
            "coarse": coarse, "fine": fine}
        print(f"{case.name}: {coarse['squares']:.6f} -> {fine['squares']:.6f} "
              f"squares ({fine['elements']:.0f} elements)", flush=True)
    return ref


def save_reference(ref: dict) -> None:
    text = json.dumps(ref, indent=1) + "\n"
    REFERENCE.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))


def load_reference() -> dict:
    return json.loads(REFERENCE.read_text(encoding="utf-8"))


# ------------------------------------------------------- comparison tables

def via_rows(ref: dict) -> list[dict]:
    """The via in FEMM beside the study's own 3D solve and FYPA's model."""
    rows = []
    for r in ref["via"]:
        args = (r["copper_mm"], r["drill_mm"], r["plating_mm"],
                r["dielectric_mm"])
        femm = r["femm_ohm_extrapolated"]
        rows.append({**r, "own_ohm": via_3d(*args),
                     "model_ohm": via_model(*args)[0], "femm_ohm": femm})
    return rows


def planar_rows(ref: dict, mesh_size: float | None) -> list[dict]:
    """One row per compared figure: FYPA at ``mesh_size`` beside FEMM at its
    two element sizes."""
    rows = []
    for case in [*PLANAR, VIA_ARRAY]:
        stored = ref["planar"][case.name]
        got = case.fypa(mesh_size)
        for key, value in got.items():
            if key.startswith("cutvia:"):
                ref_key = "via:" + key.split(":", 1)[1]
            else:
                ref_key = key
            rows.append({"case": case.name, "title": stored["title"],
                         "figure": key, "fypa": value,
                         "femm_coarse": stored["coarse"][ref_key],
                         "femm": stored["fine"][ref_key]})
    return rows


def _figure_label(key: str) -> tuple[str, str]:
    if key == "squares":
        return "Resistance", "squares"
    kind, name = key.split(":", 1)
    if kind == "j":
        return f"Current density, {name}", "A/mm²"
    if kind == "cut":
        return f"Current in the {name}", "A"
    if kind == "via":
        return f"Via current, {name}", "A"
    return f"Via current by a cut round it, {name}", "A"


def markdown(ref: dict) -> str:
    out = ["### One via in 3D: FEMM, the study's own solve and FYPA's model", "",
           "| Copper | Drill | Plating | Dielectric | FEMM | Own 3D solve | "
           "Own against FEMM | FYPA's model | Model against FEMM |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in via_rows(ref):
        f = r["femm_ohm"]
        out.append(
            f"| {r['copper_mm'] * 1e3:g} µm | {r['drill_mm']:g} mm | "
            f"{r['plating_mm'] * 1e3:g} µm | {r['dielectric_mm']:g} mm | "
            f"{f * 1e3:.4f} mΩ | {r['own_ohm'] * 1e3:.4f} mΩ | "
            f"{(r['own_ohm'] - f) / f:+.2%} | {r['model_ohm'] * 1e3:.4f} mΩ | "
            f"{(r['model_ohm'] - f) / f:+.2%} |")
    default = planar_rows(ref, None)
    fine_v = planar_rows(ref, FINE_MESH_MM)
    fine_j = planar_rows(ref, FINE_DENSITY_MESH_MM)
    title = None
    for d, fv, fj in zip(default, fine_v, fine_j):
        if d["title"] != title:
            title = d["title"]
            out += ["", f"### {title}", "",
                    "| Figure | FEMM | FEMM, elements twice the size | FYPA, "
                    "default mesh | Error | FYPA, fine mesh | Error |",
                    "|---|---|---|---|---|---|---|"]
        label, unit = _figure_label(d["figure"])
        fine = fj if d["figure"].startswith("j:") else fv
        size = FINE_DENSITY_MESH_MM if d["figure"].startswith("j:") else FINE_MESH_MM
        ref_v = d["femm"]
        out.append(
            f"| {label} | {ref_v:.5f} {unit} | {d['femm_coarse']:.5f} {unit} | "
            f"{d['fypa']:.5f} {unit} | {(d['fypa'] - ref_v) / ref_v:+.2%} | "
            f"{fine['fypa']:.5f} {unit} ({size:g} mm) | "
            f"{(fine['fypa'] - ref_v) / ref_v:+.2%} |")
    return "\n".join(out) + "\n"


def main() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8")
    if "--run-femm" in sys.argv:
        save_reference(run_femm_all())
    print(markdown(load_reference()))


if __name__ == "__main__":
    main()
