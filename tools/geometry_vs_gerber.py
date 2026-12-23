"""Compare the copper FYPA builds from an Altium board with Altium's own Gerbers.

Validation item 6 ("the copper FYPA solves is the copper the CAD tool
makes"). The reference is a set of Gerbers Altium wrote for the Sandbox
example board, kept with the board revision they were made from in
``tests/fixtures/sandbox_gerbers/`` (see ``manifest.json`` there).

Two comparisons, printed as Markdown:

1. **Geometry, layer by layer.** FYPA's per-net copper (the shapes the FEM
   meshes), unioned per layer, against the Gerber film for that layer:
   both areas, the area of the symmetric difference, and the worst edge
   distance (the largest outward or inward buffer either shape needs to
   cover the other). Arcs and round ends are polygonised on both sides, so
   every layer is compared twice: at FYPA's normal tessellation, and with
   both sides tessellated finely enough that chord error is below 0.1 um,
   which leaves only real differences.
2. **Resistance, two routes.** For each two-pad test net, the resistance
   between the same two pad patches on FYPA's Altium-route copper and on
   the copper FYPA's Gerber importer builds from the same Gerbers, with the
   same solver, mesh settings and via model.

    uv run python tools/geometry_vs_gerber.py

The same checks are asserted in tests/test_validation_geometry.py.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import sys
import tempfile
import warnings
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import shapely
import shapely.affinity
import shapely.geometry as sg

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "sandbox_gerbers"
MANIFEST_PATH = FIXTURE_DIR / "manifest.json"
EXAMPLE_PCBDOC = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PcbDoc"

# Tessellation used for the "true geometry" comparison: chord error of an
# arc below 0.5 um, and 1024 segments on a full circle (0.002 % of the
# radius, under 0.02 um on any round feature of this board).
FINE_CHORD_MM = 0.0005
FINE_CIRCLE_SEGMENTS = 1024

# Pass marks from docs/roadmap-validation.md, item 6.
AREA_PASS_PCT = 0.1
EDGE_PASS_MM = 0.010
RESISTANCE_PASS_PCT = 0.5

# Two Gerber strokes are "the same stroke" when their ends and widths agree
# to this, in mm (the files carry 0.1 um resolution).
_STROKE_MATCH_MM = 1e-4


# --------------------------------------------------------------------------
# Fixture


def sha256_of(path: Path) -> str:
    """SHA-256 of a file with CRLF read as LF, so a Gerber checked out with
    either line ending hashes the same (a binary PcbDoc is never converted
    by git, and the mapping is deterministic for it too)."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def fixture_pcbdoc(manifest: dict[str, Any]) -> Path:
    return FIXTURE_DIR / manifest["pcbdoc"]


def fixture_problems(manifest: dict[str, Any]) -> list[str]:
    """Files missing from the fixture or not matching their recorded hash."""
    problems = []
    for name, digest in manifest["sha256"].items():
        p = FIXTURE_DIR / name
        if not p.exists():
            problems.append(f"{name} is missing")
        elif sha256_of(p) != digest:
            problems.append(f"{name} does not match its recorded SHA-256")
    return problems


# --------------------------------------------------------------------------
# Tessellation


@contextlib.contextmanager
def tessellation(chord_mm: float | None = None,
                 circle_segments: int | None = None) -> Iterator[None]:
    """Temporarily change the arc chord tolerance and circle resolution that
    FYPA's Altium geometry and its Gerber renderer read at call time.
    ``None`` keeps FYPA's normal value."""
    import fypa.altium_geometry as ag
    import fypa.gerber.extract as gx

    saved = (ag.ARC_CHORD_TOLERANCE_MM, ag.CIRCLE_RESOLUTION,
             gx.ARC_CHORD_TOLERANCE_MM)
    try:
        if chord_mm is not None:
            ag.ARC_CHORD_TOLERANCE_MM = chord_mm
            gx.ARC_CHORD_TOLERANCE_MM = chord_mm
        if circle_segments is not None:
            ag.CIRCLE_RESOLUTION = circle_segments
        yield
    finally:
        (ag.ARC_CHORD_TOLERANCE_MM, ag.CIRCLE_RESOLUTION,
         gx.ARC_CHORD_TOLERANCE_MM) = saved


def tessellation_note() -> str:
    """How each side polygonises curves at FYPA's normal settings."""
    import fypa.altium_geometry as ag
    import fypa.gerber.extract as gx
    seg = ag.CIRCLE_RESOLUTION
    return (
        f"FYPA (Altium route): arcs to a {ag.ARC_CHORD_TOLERANCE_MM * 1e3:g} um "
        f"chord tolerance on the centreline, round pads, vias and track ends as "
        f"{seg}-segment circles (chord error {100 * (1 - math.cos(math.pi / seg)):.2f} % "
        f"of the radius). Gerber renderer: arcs and region arcs to "
        f"{gx.ARC_CHORD_TOLERANCE_MM * 1e3:g} um, round flashes to "
        f"{gx.ARC_CHORD_TOLERANCE_MM * 1e3:g} um (at most 256 segments), round "
        f"stroke ends and joins as 32-segment circles (fixed, not changed by the "
        f"fine pass)."
    )


# --------------------------------------------------------------------------
# FYPA's copper from the Altium board


@dataclass
class FypaBoard:
    extracted: Any
    # {layer_id: {net name: shape}} - the per-net copper the FEM meshes.
    by_layer: dict[int, dict[str, Any]]
    layer_names: dict[int, str]


def fypa_board(pcbdoc: Path) -> FypaBoard:
    """Extract the board on its own (no schematic) and build FYPA's per-net
    copper exactly as a solve does."""
    from fypa.altium.extract import extract_project
    from fypa.altium_geometry import build_per_net_geometry_layers

    ex = extract_project(pcbdoc, read_cache=False)
    by_layer: dict[int, dict[str, Any]] = {}
    names: dict[int, str] = {}
    for gl in build_per_net_geometry_layers(ex):
        net = gl.name.split("|", 1)[1] if "|" in gl.name else gl.name
        layer = by_layer.setdefault(gl.layer_id, {})
        layer[net] = shapely.union(layer[net], gl.shape) if net in layer else gl.shape
        names[gl.layer_id] = gl.name.split("|", 1)[0]
    return FypaBoard(ex, by_layer, names)


# --------------------------------------------------------------------------
# Altium's Gerber film


def _stroke_key(x1: float, y1: float, x2: float, y2: float,
                width: float) -> tuple[int, ...]:
    q = 1.0 / _STROKE_MATCH_MM
    a = (round(x1 * q), round(y1 * q))
    b = (round(x2 * q), round(y2 * q))
    return (*min(a, b), *max(a, b), round(width * q))


def _object_stroke_key(obj: Any) -> tuple[int, ...] | None:
    from gerbonara.utils import MM
    import gerbonara.graphic_objects as go

    if not isinstance(obj, go.Line):
        return None
    x1, y1, x2, y2 = (MM(v, obj.unit) for v in (obj.x1, obj.y1, obj.x2, obj.y2))
    width = obj.aperture.equivalent_width(MM)
    return _stroke_key(x1, y1, x2, y2, width)


def board_strokes(outline_gerber: Path) -> set[tuple[int, ...]]:
    """The straight strokes drawn on the board-outline film. Altium's
    "Board" layer, when it is added to every plot, draws these same strokes
    on the copper films; they are not copper."""
    from gerbonara import GerberFile

    keys = set()
    for obj in GerberFile.open(str(outline_gerber)).objects:
        k = _object_stroke_key(obj)
        if k is not None:
            keys.add(k)
    return keys


@dataclass
class GerberFilm:
    shape: Any
    removed_strokes: int


def gerber_film(path: Path, *, polarity: str, outline_gerber: Path,
                drop: set[tuple[int, ...]]) -> GerberFilm:
    """Render one copper film with FYPA's Gerber renderer (gerbonara parse),
    after removing the strokes that duplicate the board-outline film.

    A negative film (an internal plane plotted as artwork to remove) is
    rendered unfiltered and clipped to the board outline: there the outline
    stroke is a real pull-back, not an overlay."""
    from gerbonara import GerberFile

    from fypa.gerber.extract import render_gerber_to_shapely, render_outline_to_shapely

    if polarity == "negative":
        shape = render_gerber_to_shapely(path)
        board = max(_polygons(render_outline_to_shapely(outline_gerber)),
                    key=lambda p: p.area)
        return GerberFilm(shape.intersection(sg.Polygon(board.exterior)), 0)

    gf = GerberFile.open(str(path))
    kept = [o for o in gf.objects if _object_stroke_key(o) not in drop]
    removed = len(gf.objects) - len(kept)
    if not removed:
        return GerberFilm(render_gerber_to_shapely(path), 0)
    gf.objects = kept
    with tempfile.TemporaryDirectory() as tmp, warnings.catch_warnings():
        # gerbonara's own rewrite omits the G75 statement and then warns about
        # it when read back; the arcs are written with full centre offsets and
        # read back unchanged (film_filter_error checks this).
        warnings.simplefilter("ignore", SyntaxWarning)
        out = Path(tmp) / path.name
        gf.save(str(out))
        return GerberFilm(render_gerber_to_shapely(out), removed)


def film_filter_error(manifest: dict[str, Any], copper_file: str) -> float:
    """Area (mm²) by which the filtered film plus the outline film differs
    from the unfiltered film: zero if removing the outline strokes, and
    gerbonara's rewrite of the file, changed nothing else."""
    from fypa.gerber.extract import render_gerber_to_shapely

    outline = FIXTURE_DIR / manifest["outline"]
    path = FIXTURE_DIR / copper_file
    film = gerber_film(path, polarity="positive", outline_gerber=outline,
                       drop=board_strokes(outline))
    rebuilt = shapely.union(film.shape, render_gerber_to_shapely(outline))
    return float(shapely.symmetric_difference(
        rebuilt, render_gerber_to_shapely(path)).area)


def _polygons(geom: Any) -> list[Any]:
    return [g for g in shapely.get_parts(geom)
            if g.geom_type == "Polygon" and not g.is_empty]


# --------------------------------------------------------------------------
# Layer comparison


@dataclass
class LayerRow:
    layer_id: int
    name: str
    fypa_area: float
    gerber_area: float
    symdiff_area: float
    worst_edge_mm: float
    worst_edge_xy: tuple[float, float] | None
    # Symmetric-difference area (mm^2) by the FYPA net it lies against.
    by_net: dict[str, float] = field(default_factory=dict)
    removed_strokes: int = 0

    @property
    def symdiff_pct(self) -> float:
        return 100.0 * self.symdiff_area / self.fypa_area if self.fypa_area else math.inf

    @property
    def passes(self) -> bool:
        return self.symdiff_pct < AREA_PASS_PCT and self.worst_edge_mm <= EDGE_PASS_MM


def _worst_outside(pieces: Any, other: Any) -> tuple[float, tuple[float, float] | None]:
    """Largest distance from a point of ``pieces`` to ``other``: how far
    ``other`` must grow to cover them. Boundaries are densified to 5 um."""
    worst, where = 0.0, None
    shapely.prepare(other)    # same distances, found through an index
    for poly in _polygons(pieces):
        pts = shapely.get_coordinates(shapely.segmentize(poly.boundary, 0.005))
        if not len(pts):
            continue
        d = shapely.distance(other, shapely.points(pts))
        i = int(d.argmax())
        if d[i] > worst:
            worst, where = float(d[i]), (float(pts[i][0]), float(pts[i][1]))
    return worst, where


def compare_layer(layer_id: int, name: str, nets: dict[str, Any], film: GerberFilm,
                  *, min_piece_mm2: float = 0.0) -> LayerRow:
    fypa = shapely.union_all(list(nets.values()))
    gerber = film.shape
    extra = shapely.difference(fypa, gerber)    # FYPA copper Altium did not plot
    missing = shapely.difference(gerber, fypa)  # plotted copper FYPA lacks
    w_extra, at_extra = _worst_outside(extra, gerber)
    w_missing, at_missing = _worst_outside(missing, fypa)
    worst, at = (w_extra, at_extra) if w_extra >= w_missing else (w_missing, at_missing)
    by_net: dict[str, float] = {}
    pieces = [p for p in _polygons(shapely.union(extra, missing)) if p.area > min_piece_mm2]
    # The first net each piece touches; the few that touch none are measured.
    names = list(nets)
    touches: dict[int, int] = {}
    if pieces and names:
        found = shapely.STRtree([nets[n] for n in names]).query(pieces, predicate="intersects")
        for i, n in zip(*found.tolist()):
            touches[i] = min(n, touches.get(i, n))
    for i, piece in enumerate(pieces):
        if i in touches:
            near = names[touches[i]]
        else:
            near = min(nets, key=lambda n: nets[n].distance(piece))
            if nets[near].distance(piece) > 0.1:
                near = "(no FYPA copper nearby)"
        by_net[near] = by_net.get(near, 0.0) + piece.area
    return LayerRow(layer_id, name, fypa.area, gerber.area,
                    extra.area + missing.area, worst, at, by_net,
                    film.removed_strokes)


def compare_geometry(manifest: dict[str, Any], *, fine: bool) -> list[LayerRow]:
    chord = FINE_CHORD_MM if fine else None
    segs = FINE_CIRCLE_SEGMENTS if fine else None
    outline = FIXTURE_DIR / manifest["outline"]
    drop = board_strokes(outline)
    with tessellation(chord, segs):
        board = fypa_board(fixture_pcbdoc(manifest))
        rows = []
        for spec in manifest["copper"]:
            lid = int(spec["layer_id"])
            film = gerber_film(FIXTURE_DIR / spec["file"], polarity=spec["polarity"],
                               outline_gerber=outline, drop=drop)
            rows.append(compare_layer(lid, board.layer_names.get(lid, spec["name"]),
                                      board.by_layer.get(lid, {}), film))
    return rows


def geometry_table(rows: list[LayerRow]) -> str:
    out = ["| Layer | FYPA area | Gerber area | Symmetric difference | Worst edge | At (mm) | Pass |",
           "|---|---|---|---|---|---|---|"]
    for r in rows:
        at = "-" if r.worst_edge_xy is None else (
            f"{r.worst_edge_xy[0]:.3f}, {r.worst_edge_xy[1]:.3f}")
        out.append(
            f"| {r.name} | {r.fypa_area:.4f} mm² | {r.gerber_area:.4f} mm² | "
            f"{r.symdiff_area:.4f} mm² ({r.symdiff_pct:.4f} %) | "
            f"{r.worst_edge_mm * 1e3:.2f} µm | {at} | {'pass' if r.passes else 'FAIL'} |")
    return "\n".join(out)


def localisation_table(rows: list[LayerRow], top: int = 6) -> str:
    out = ["| Layer | Net | Difference area | Share of layer's difference |",
           "|---|---|---|---|"]
    for r in rows:
        for net, area in sorted(r.by_net.items(), key=lambda kv: -kv[1])[:top]:
            share = 100.0 * area / r.symdiff_area if r.symdiff_area else 0.0
            out.append(f"| {r.name} | {net} | {area:.5f} mm² | {share:.1f} % |")
    return "\n".join(out)


# --------------------------------------------------------------------------
# Gerber-route copper (FYPA's Gerber importer)


def gerber_route_project(manifest: dict[str, Any],
                         extracted_altium: Any = None) -> tuple[Any, list[str]]:
    """``extract_gerber_project`` on the fixture films, as the Gerber import
    runs it: the outline film mapped, the board's own stackup when
    ``extracted_altium`` is given (1 oz and 1.5 mm otherwise). Returns the
    project and the importer's messages."""
    from fypa.gerber.extract import GerberStackupLayer, extract_gerber_project

    by_id = ({s.layer_id: s for s in extracted_altium.stackup}
             if extracted_altium is not None else {})
    copper = {int(s["layer_id"]): FIXTURE_DIR / s["file"] for s in manifest["copper"]}
    stack = []
    for spec in manifest["copper"]:
        lid = int(spec["layer_id"])
        s = by_id.get(lid)
        stack.append(GerberStackupLayer(
            layer_id=lid, name=s.name if s else spec["name"],
            copper_thickness_mm=s.copper_thickness_mm if s else 0.035,
            dielectric_thickness_mm=s.dielectric_thickness_mm if s else 1.5))
    drills = [FIXTURE_DIR / d for d in manifest.get("drill", [])]
    return extract_gerber_project(
        copper_files=copper, drill_files=drills,
        outline_file=FIXTURE_DIR / manifest["outline"], stackup=stack,
        pseudo_prjpcb_path=FIXTURE_DIR / "Sandbox.fypa-gerber")


def gerber_route_board(manifest: dict[str, Any], extracted_altium: Any) -> dict[int, Any]:
    """Copper as FYPA's Gerber importer builds it from the fixture films,
    one unioned shape per layer, with the board's own stackup."""
    from fypa.altium_geometry import build_per_net_geometry_layers

    ex, _warnings = gerber_route_project(manifest, extracted_altium)
    out: dict[int, Any] = {}
    for gl in build_per_net_geometry_layers(ex):
        out[gl.layer_id] = (shapely.union(out[gl.layer_id], gl.shape)
                            if gl.layer_id in out else gl.shape)
    return out


def _pieces_touching(shape: Any, net_shape: Any) -> Any:
    """The connected pieces of ``shape`` that overlap ``net_shape``."""
    keep = [p for p in _polygons(shape) if p.intersection(net_shape).area > 1e-3]
    return sg.MultiPolygon(keep)


# --------------------------------------------------------------------------
# Resistance on both routes


@dataclass
class RouteCase:
    net: str
    layers: list[int]
    resistance_altium: float
    resistance_gerber: float
    via_current_altium: list[float]
    via_current_gerber: list[float]

    @property
    def diff_pct(self) -> float:
        return 100.0 * (self.resistance_gerber - self.resistance_altium) / self.resistance_altium


def _pad_region(pad: Any) -> Any:
    from fypa.altium_geometry import PAD_SHAPE_CIRCLE

    c = sg.Point(pad.center.x, pad.center.y)
    if pad.shape == PAD_SHAPE_CIRCLE and abs(pad.width_mm - pad.height_mm) < 1e-6:
        return c.buffer(pad.width_mm / 2.0, quad_segs=16)
    half_w, half_h = pad.width_mm / 2.0, pad.height_mm / 2.0
    box = sg.box(c.x - half_w, c.y - half_h, c.x + half_w, c.y + half_h)
    return shapely.affinity.rotate(box, pad.rotation_deg, origin=c)


def _pad_layer(pad: Any, layers: list[int]) -> int:
    return layers[0] if pad.is_through_hole or pad.layer_id not in layers else pad.layer_id


def two_pad_nets(extracted: Any) -> dict[str, list[Any]]:
    """Nets with exactly two pads: each Sandbox test structure is fed at one
    pad and loaded at the other."""
    pads: dict[str, list[Any]] = {}
    for p in extracted.pads:
        if p.net_index < 0:
            continue
        pads.setdefault(extracted.nets[p.net_index].name, []).append(p)
    return {n: ps for n, ps in pads.items() if len(ps) == 2}


def _solve_resistance(extracted: Any, shapes: dict[int, Any], pads: list[Any],
                      vias: list[Any]) -> tuple[float, list[float]]:
    """Resistance between two pad patches, 1 A forced, and each via's
    current (from the potentials across its barrel resistor)."""
    import numpy as np

    from fypa.altium import loader as L
    from fypa.altium_geometry import _layer_conductance
    from pdnsolver import problem as P
    from pdnsolver import solver as S

    stack = {s.layer_id: s for s in extracted.stackup}
    order = [lid for lid in extracted.enabled_copper_layer_ids() if lid in shapes]
    layers = {lid: P.Layer(shape=shapes[lid], name=stack[lid].name,
                           conductance=_layer_conductance(stack[lid]))
              for lid in order}
    nets: list[Any] = []
    records: list[dict] = []
    if len(order) > 1 and vias:
        z = L._layer_z_centers_mm(extracted, extracted.enabled_copper_layer_ids())
        sites = [L._ViaSite(x_mm=v.center.x, y_mm=v.center.y,
                            span=tuple(order), net_index=0,
                            drill_diameter_mm=v.hole_diameter_mm) for v in vias]
        nets, records = L._coupling_networks(
            sites, {(lid, 0): layers[lid] for lid in order}, z)
    a, b = P.NodeID(), P.NodeID()
    terms = []
    for pad, node in zip(pads, (a, b)):
        lid = _pad_layer(pad, order)
        region = _pad_region(pad)
        terms.append(P.Connection(layer=layers[lid], point=region.centroid,
                                  node_id=node, region=region))
    nets.append(P.Network(connections=terms,
                          elements=[P.CurrentSource(f=b, t=a, current=1.0)]))
    S.free_mesh_assembly_cache()
    try:
        sol = S.solve(P.Problem(layers=[layers[lid] for lid in order],
                                networks=nets, project_name="geometry_vs_gerber"))
    finally:
        S.free_mesh_assembly_cache()

    def v_at(lid: int, x: float, y: float) -> float:
        ls = sol.layer_solutions[order.index(lid)]
        best_d, best_v = math.inf, math.nan
        for msh, pot in zip(ls.meshes, ls.potentials):
            xy = np.asarray(msh._source_xys, dtype=np.float64)
            d = np.hypot(xy[:, 0] - x, xy[:, 1] - y)
            i = int(np.argmin(d))
            if d[i] < best_d:
                best_d, best_v = float(d[i]), float(np.asarray(pot.values)[i])
        return best_v

    p0, p1 = pads
    r = abs(v_at(_pad_layer(p1, order), p1.center.x, p1.center.y)
            - v_at(_pad_layer(p0, order), p0.center.x, p0.center.y))
    currents = []
    for rec in records:
        la, lb = int(rec["layer_a"]), int(rec["layer_b"])
        x, y = float(rec["x_mm"]), float(rec["y_mm"])
        currents.append(abs(v_at(la, x, y) - v_at(lb, x, y)) / float(rec["resistance_ohm"]))
    return r, currents


def _widest_pad_pair(pads: list[Any]) -> list[Any]:
    best = max(((a, b) for i, a in enumerate(pads) for b in pads[i + 1:]),
               key=lambda ab: math.hypot(ab[0].center.x - ab[1].center.x,
                                         ab[0].center.y - ab[1].center.y))
    return list(best)


def compare_routes(manifest: dict[str, Any], *, pour_net: str = "GND") -> list[RouteCase]:
    """Resistance pad to pad on both routes' copper: every two-pad net (with
    its vias, if it changes layer), and ``pour_net`` across its largest
    single-layer pour between its two farthest-apart through pads."""
    board = fypa_board(fixture_pcbdoc(manifest))
    ex = board.extracted
    gerber = gerber_route_board(manifest, ex)
    jobs: list[tuple[str, dict[int, Any], list[Any], list[Any]]] = []
    for net, pads in sorted(two_pad_nets(ex).items()):
        altium = {lid: board.by_layer[lid][net]
                  for lid in board.by_layer if net in board.by_layer[lid]}
        via_list = [v for v in ex.vias if v.net_index >= 0
                    and ex.nets[v.net_index].name == net]
        if len(altium) > 1 and not via_list:
            continue
        jobs.append((net, altium, pads, via_list))
    pour_layers = {lid: nets[pour_net] for lid, nets in board.by_layer.items()
                   if pour_net in nets}
    if pour_layers:
        lid = max(pour_layers, key=lambda k: pour_layers[k].area)
        through = [p for p in ex.pads if p.net_index >= 0 and p.is_through_hole
                   and ex.nets[p.net_index].name == pour_net]
        if len(through) >= 2:
            jobs.append((pour_net, {lid: pour_layers[lid]},
                         _widest_pad_pair(through), []))
    cases = []
    for net, altium, pads, via_list in jobs:
        gerb = {lid: _pieces_touching(gerber.get(lid, sg.MultiPolygon()), shape)
                for lid, shape in altium.items()}
        r_a, i_a = _solve_resistance(ex, altium, pads, via_list)
        r_g, i_g = _solve_resistance(ex, gerb, pads, via_list)
        cases.append(RouteCase(net, sorted(altium), r_a, r_g, i_a, i_g))
    return cases


def compare_importer(manifest: dict[str, Any]) -> list[LayerRow]:
    """FYPA's Altium-route copper against the copper FYPA's Gerber importer
    builds from the same films (its own outline-stroke rule, not this
    file's filter): what a Gerber-route solve meshes."""
    board = fypa_board(fixture_pcbdoc(manifest))
    gerber = gerber_route_board(manifest, board.extracted)
    return [compare_layer(lid, board.layer_names.get(lid, str(lid)),
                          board.by_layer.get(lid, {}),
                          GerberFilm(gerber.get(lid, sg.MultiPolygon()), 0))
            for lid in (int(s["layer_id"]) for s in manifest["copper"])]


def routes_table(cases: list[RouteCase]) -> str:
    out = ["| Net | Layers | Altium route | Gerber route | Difference | Via currents (A), Altium / Gerber |",
           "|---|---|---|---|---|---|"]
    for c in cases:
        vias = ("-" if not c.via_current_altium else
                ", ".join(f"{a:.4f} / {g:.4f}"
                          for a, g in zip(c.via_current_altium, c.via_current_gerber)))
        out.append(f"| `{c.net}` | {len(c.layers)} | {c.resistance_altium * 1e3:.4f} mΩ | "
                   f"{c.resistance_gerber * 1e3:.4f} mΩ | {c.diff_pct:+.3f} % | {vias} |")
    return "\n".join(out)


# --------------------------------------------------------------------------


def main() -> int:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8")
    manifest = load_manifest()
    problems = fixture_problems(manifest)
    if problems:
        print("Fixture problem: " + "; ".join(problems))
        return 1
    current = sha256_of(EXAMPLE_PCBDOC) if EXAMPLE_PCBDOC.exists() else None
    print(f"Reference: {manifest['source']}\n")
    if current != manifest["sha256"][manifest["pcbdoc"]]:
        print("Note: the fixture's board is an earlier revision than "
              "ExampleDesigns/Sandbox/Sandbox.PcbDoc, so these figures cover "
              "that revision only. " + manifest["regenerate"] + "\n")
    print("### Normal tessellation\n")
    normal = compare_geometry(manifest, fine=False)
    print(geometry_table(normal))
    print()
    print(tessellation_note())
    print("\n### Fine tessellation (chord error below 0.1 um on both sides)\n")
    fine = compare_geometry(manifest, fine=True)
    print(geometry_table(fine))
    print("\nWhere the differences are (normal tessellation):\n")
    print(localisation_table(normal))
    print("\nWhere the differences are (fine tessellation):\n")
    print(localisation_table(fine))
    removed = ", ".join(f"{r.name} {r.removed_strokes}" for r in normal)
    print(f"\nBoard-outline strokes removed from the copper films before comparing: {removed}.")
    print("\n### FYPA's Gerber importer against the Altium route\n")
    importer = compare_importer(manifest)
    print(geometry_table(importer))
    print()
    print(localisation_table(importer))
    print("\n### Resistance pad to pad, Altium route against Gerber route\n")
    print(routes_table(compare_routes(manifest)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
