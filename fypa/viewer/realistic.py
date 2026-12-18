# Adapted from FYTA fyta/viewer/realistic.py at be1b92b for FYPA display and controls;
# designators and seamless pad bevels from FYTA at 2ce16fb.
# AGPL-3.0-or-later. See NOTICE.
# FYTA's own. The colour choices and the order the layers are laid down in follow
# VisualGerber's Realistic style (github.com/WeSpeakEnglish/VisualGerber, index.html:
# MASKS, FINISH, composeSide), Copyright (c) 2026 Aleksei Tertychnyi, MIT License;
# see NOTICE. AGPL-3.0-or-later; see NOTICE.
"""The realistic board: the board view drawn as the manufactured board looks.

The board is solder mask over laminate. Copper under the mask shows through
it as a lighter, slightly raised trace; where the mask is open the copper is
bare in its surface finish (ENIG gold, HASL silver or bare copper) and the
laminate shows where no copper is; the silkscreen is printed on the mask and
cut back from the openings; and the drilled holes are dark (a tented via's,
under the mask, a mask-coloured dimple). In 3D the board is one solid of its
true thickness, its edges laminate, each face drawn so.

Drawing is the GL viewer's lit pass (:mod:`fypa.viewer.lit_surface`), so the
gold catches the light as the board turns. Each face, back to front:

1. the face of the board, in the mask colour (the solid, in 3D);
2. the outer layer's copper (the viewer's own copper buffer) and its edges'
   bevels, in the mask-over-copper colour;
3. the silkscreen (its overlay text included), then the designators;
4. the mask openings, in the laminate's colour;
5. the copper in the openings and its bevels, in the finish;
6. the drilled holes.

:class:`RealisticLook` holds the choices (mask, finish, silkscreen), as
VisualGerber offers them; :class:`RealisticBoard` builds and keeps one
design's geometry.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

from fypa.viewer.features import DEFAULT_COLOURS, ON, FeatureStyle
from fypa.viewer.lit_surface import (
    STRIDE,
    SurfaceDraw,
    bevel_strips,
    flat_vertices,
    wall_vertices,
)

log = logging.getLogger(__name__)

TOP = "top"
BOTTOM = "bottom"

#: ``(key, label, colour)`` choices, VisualGerber's.
MASK_COLOURS: list[tuple[str, str, str]] = [
    ("green", "Green", "#1d5a2c"), ("red", "Red", "#8f1f1f"), ("blue", "Blue", "#1d3f8f"),
    ("black", "Black", "#151515"), ("white", "White", "#efefef"),
    ("purple", "Purple", "#4b2a73"), ("yellow", "Yellow", "#d7b81c")]
FINISHES: list[tuple[str, str, str]] = [
    ("enig", "ENIG (gold)", "#d1a85a"), ("hasl", "HASL (silver)", "#c9ccd1"),
    ("copper", "Bare copper", "#c27a45")]
SILK_COLOURS: list[tuple[str, str, str]] = [
    ("white", "White", "#f4f4f2"), ("black", "Black", "#1b1b1b"),
    ("yellow", "Yellow", "#f1d23a")]
COPPER_RAW = "#c27a45"
LAMINATE = "#b8a46e"
HOLE = "#16181c"

#: How each finish takes the light: ``(gloss, highlight)``.
_FINISH_SHINE = {"enig": (0.72, 1.0), "hasl": (0.62, 0.9), "copper": (0.55, 0.8)}


def _hex(h: str) -> np.ndarray:
    h = h.lstrip("#")
    return np.array([int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)])


def _mix(a: np.ndarray, b: np.ndarray, t: float) -> np.ndarray:
    return a * (1 - t) + b * t


def _rgba(c: np.ndarray, a: float = 1.0) -> tuple[float, float, float, float]:
    c = np.clip(c, 0.0, 1.0)
    return float(c[0]), float(c[1]), float(c[2]), float(a)


def _choice(table: list[tuple[str, str, str]], key: str) -> str:
    return next((c for k, _l, c in table if k == key), table[0][2])


@dataclass(frozen=True)
class RealisticLook:
    """The realistic board's colours: the mask, the finish of bare copper
    and the silkscreen (keys of :data:`MASK_COLOURS`, :data:`FINISHES`,
    :data:`SILK_COLOURS`)."""
    mask: str = "green"
    finish: str = "enig"
    silk: str = "white"

    @property
    def light_mask(self) -> bool:
        return self.mask in ("white", "yellow")

    def feature_colour(self, key: str, default: tuple[float, float, float]
                       ) -> tuple[float, float, float]:
        """The row's material colour before lighting, unless the project overrides it."""
        if key == "soldermask":
            rgb = _hex(_choice(MASK_COLOURS, self.mask))
        elif key == "pads":
            rgb = self.finish_rgb()
        elif key in ("silkscreen", "designators"):
            rgb = self.silk_rgb()
        elif key in ("vias", "pths", "npth"):
            rgb = _hex(HOLE)
        else:
            return default
        return float(rgb[0]), float(rgb[1]), float(rgb[2])

    def mask_rgb(self, colour: np.ndarray | None = None) -> np.ndarray:
        """The mask over bare laminate (VisualGerber darkens all but the
        light masks a little: the laminate under it is dark)."""
        c = _hex(_choice(MASK_COLOURS, self.mask)) if colour is None else colour
        return c if self.light_mask else _mix(c, np.zeros(3), 0.25)

    def relief_rgb(self, colour: np.ndarray | None = None) -> np.ndarray:
        """The mask over copper: lighter, a little warm (the copper shows
        through)."""
        base = _hex(_choice(MASK_COLOURS, self.mask)) if colour is None else colour
        if self.light_mask:
            return _mix(base, _hex(COPPER_RAW), 0.12)
        # A little lighter (VisualGerber's 7 % toward white) and a trace of the
        # copper's warmth, which on a dark mask alone would read as brown.
        lit = _mix(_mix(base, np.ones(3), 0.08), _hex(COPPER_RAW), 0.06)
        return np.clip(lit * 1.12, 0, 1)

    def finish_rgb(self) -> np.ndarray:
        return _hex(_choice(FINISHES, self.finish))

    def silk_rgb(self) -> np.ndarray:
        return _hex(_choice(SILK_COLOURS, self.silk))

    def silk_hex(self) -> str:
        return _choice(SILK_COLOURS, self.silk)

    def tent_rgb(self, colour: np.ndarray | None = None) -> np.ndarray:
        """A tented hole: the mask sunk into it, in shadow."""
        return self.mask_rgb(colour) * 0.55


def look_from_dict(d) -> RealisticLook:
    """A :class:`RealisticLook` from saved settings, unknown keys dropped."""
    if not isinstance(d, dict):
        return RealisticLook()
    ok = {"mask": {k for k, _l, _c in MASK_COLOURS}, "finish": {k for k, _l, _c in FINISHES},
          "silk": {k for k, _l, _c in SILK_COLOURS}}
    return RealisticLook(**{k: str(d[k]) for k in ok if str(d.get(k)) in ok[k]})


class RealisticBoard:
    """One design's realistic geometry, built once (the bare copper takes
    the copper and the mask openings' overlap, a second or so on a large
    board) and handed to the viewer's lit pass.

    *board_tris* is the board's face, ``(3k, 2)``; *outline* its shape;
    *shapes* the copper by ``(layer id, net)``; *features* the Board
    Features geometry (:class:`fypa.viewer.features.BoardFeatures`); *outer*
    the top and bottom copper layer ids; *copper_tris* (optional) each face's
    copper already triangulated, ``{side: (3k, 2)}``, which spares
    triangulating a large pour again."""

    def __init__(self, board_tris: np.ndarray, outline, shapes, features,
                 outer: dict[str, int],
                 copper_tris: dict[str, np.ndarray] | None = None) -> None:
        self.verts: dict[str, np.ndarray] = {}
        self.verts["board"] = flat_vertices(board_tris)
        self.drills: dict[str, dict[str, tuple[str, str, bool]]] = {TOP: {}, BOTTOM: {}}

        def build(side):
            """One face's buffers and drill groups (GEOS work, which releases
            the GIL: the two faces are built at once)."""
            verts: dict[str, np.ndarray] = {}
            drills: dict[str, tuple[str, str, bool]] = {}
            lid = outer.get(side)
            copper = _layer_copper(shapes, lid)
            if copper is not None:
                done = (copper_tris or {}).get(side)
                verts[f"trace:{side}"] = flat_vertices(
                    done if done is not None else _tris(copper))
                verts[f"bevel:{side}"] = bevel_strips(copper, inset=True)
            for key, name in (("silkscreen", "silk"), ("designators", "desig")):
                ink = features.meshes.get((key, side)) if features else None
                verts[f"{name}:{side}"] = flat_vertices(ink.tris if ink is not None
                                                        else np.zeros((0, 2)))
            openings = (features.mask_openings.get(side) if features is not None
                        and getattr(features, "mask_openings", None) else None)
            bare, laminate = _bare_copper(copper, openings, outline)
            verts[f"open:{side}"] = flat_vertices(_tris(laminate))
            pads = features.pad_shapes.get(side, []) if features else []
            footprints, pad_metal, other = _split_finish(bare, pads, outline)
            if footprints is not None:
                verts[f"pads:{side}"] = flat_vertices(_tris(footprints))
            for prefix, geom in (("cu", pad_metal), ("exposed", other)):
                if geom is not None and not geom.is_empty:
                    verts[f"{prefix}:{side}"] = flat_vertices(_tris(geom))
            if bare is not None and not bare.is_empty:
                # The raised edge follows the bare copper as one piece, so a
                # track running into a pad shows no seam where the two meet;
                # its strips are then sorted by which side of the split they
                # border, for the pads' own colour and visibility.
                strips = bevel_strips(bare)
                on_pad = _strips_on(strips, pad_metal)
                verts[f"cubevel:{side}"] = strips.reshape(-1, 6, STRIDE)[on_pad] \
                    .reshape(-1, STRIDE)
                verts[f"exposedbevel:{side}"] = strips.reshape(-1, 6, STRIDE)[~on_pad] \
                    .reshape(-1, STRIDE)
            if features is None:
                return verts, drills
            for (at, key, kind, tented), mesh in features.drills.items():
                if side == at:
                    prefix = "tented" if tented else "holes"
                    name = f"{prefix}:{side}:{key}:{kind}"
                    drills[name] = (key, kind, tented)
                    verts[name] = flat_vertices(mesh.tris)
            return verts, drills

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(2) as pool:
            built = list(pool.map(build, (TOP, BOTTOM)))
        for side, (verts, drills) in zip((TOP, BOTTOM), built, strict=True):
            self.verts.update(verts)
            self.drills[side] = drills
        self.outline = outline
        self.walls: dict[float, np.ndarray] = {}

    def wall_verts(self, thickness: float) -> np.ndarray:
        """The board's edge walls for a board *thickness* thick (z from
        -thickness to 0), kept per thickness."""
        key = round(float(thickness), 6)
        if key not in self.walls:
            self.walls = {key: wall_vertices(self.outline, 0.0, -key)}
        return self.walls[key]

    def push(self, viewer, token, thickness: float | None) -> list:
        """Hand the buffers to *viewer* (only those it lacks at *token*)."""
        keys = []
        for name, v in self.verts.items():
            key = ("rl", name)
            keys.append(key)
            if len(v) and not viewer.has_surface_geometry(key, token):
                viewer.set_surface_geometry(key, v, token)
        if thickness is not None:
            key = ("rl", "walls")
            keys.append(key)
            stamp = (token, round(float(thickness), 6))
            if not viewer.has_surface_geometry(key, stamp):
                viewer.set_surface_geometry(key, self.wall_verts(thickness), stamp)
        return keys

    def has(self, name: str) -> bool:
        v = self.verts.get(name)
        return v is not None and len(v) > 0

    def draws(self, look: RealisticLook, sides: list[tuple[str, int | None, float]],
              *, three_d: bool,
              styles: dict[tuple[str, str], FeatureStyle] | None = None) -> list[SurfaceDraw]:
        """Compose each face independently. Only the solid and its walls write depth."""
        gloss, shine = _FINISH_SHINE.get(look.finish, (0.6, 0.9))
        laminate = _hex(LAMINATE)
        out: list[SurfaceDraw] = []
        decals: list[SurfaceDraw] = []

        def style(key, variant):
            if styles is not None and (key, variant) in styles:
                return styles[key, variant]
            return FeatureStyle(ON, look.feature_colour(key, DEFAULT_COLOURS[key]))

        for side, k, z in sides:
            nz = 1.0 if side == TOP else -1.0
            mask = style("soldermask", side)
            coat = _opacity(mask)
            ink = np.asarray(mask.rgb)
            face = _mix(laminate, look.mask_rgb(ink), coat)
            # Thin the coating over the laminate and traces together. The board
            # itself stays opaque, so its far face never bleeds through in 3D.
            trace = _mix(_hex(COPPER_RAW), look.relief_rgb(ink), coat)
            surface = SurfaceDraw(("rl", "board"), _rgba(face), z=z, nz=nz,
                                  gloss=0.15 + 0.55 * coat, spec=0.15 + 0.3 * coat, base=three_d)
            out.append(surface)

            def add(name, rgb, alpha=1.0, *, z=z, nz=nz, **material):
                if alpha > 0 and self.has(name):
                    decals.append(SurfaceDraw(("rl", name), _rgba(rgb, alpha),
                                              z=z, nz=nz, **material))

            add(f"trace:{side}", trace, metal=not coat, gloss=0.7, spec=0.5)
            add(f"bevel:{side}", trace, metal=not coat, gloss=0.6, spec=0.6)

            silk = style("silkscreen", side)
            add(f"silk:{side}", silk.rgb, _opacity(silk), gloss=0.1, spec=0.1)
            refs = style("designators", side)
            add(f"desig:{side}", refs.rgb, _opacity(refs), gloss=0.1, spec=0.1)
            add(f"open:{side}", laminate, coat, gloss=0.15, spec=0.15)
            # The copper buffer and the openings both contain the pads. Cover their
            # footprints when hidden, leaving tracks and non-pad openings alone.
            pads = style("pads", side)
            pad_alpha = _opacity(pads)
            add(f"pads:{side}", face, 1 - pad_alpha, gloss=surface.gloss, spec=surface.spec)
            # Apply a custom colour once across the entire footprint, even under mask.
            fill = "cu" if np.array_equal(pads.rgb, look.finish_rgb()) else "pads"
            # Both fills before either bevel, so neither covers the other's edge.
            for name, rgb, alpha in ((fill, pads.rgb, pad_alpha),
                                     ("exposed", look.finish_rgb(), 1.0),
                                     ("cubevel", pads.rgb, pad_alpha),
                                     ("exposedbevel", look.finish_rgb(), 1.0)):
                add(f"{name}:{side}", rgb, alpha, metal=True, gloss=gloss, spec=shine)

            for name, (key, kind, tented) in self.drills[side].items():
                hole = style(key, kind)
                rgb = np.asarray(hole.rgb)
                if tented and np.array_equal(rgb, _hex(HOLE)):
                    # A tented drill is a dimple unless explicitly recoloured.
                    rgb = _mix(rgb, look.tent_rgb(ink), coat)
                add(name, rgb, _opacity(hole), gloss=0.4 if tented else 0.0,
                    spec=0.3 * coat if tented else 0.0)
        if three_d:
            out.append(SurfaceDraw(("rl", "walls"), _rgba(laminate), gloss=0.15,
                                   spec=0.15, base=True))
        return out + decals


def _opacity(style: FeatureStyle) -> float:
    return style.alpha if style.vis is not None and style.solid else 0.0


def _strips_on(strips: np.ndarray, region) -> np.ndarray:
    """For each edge's strip of :func:`bevel_strips` (six vertices, the
    first two the edge's ends): whether the copper just inside the edge's
    middle lies in *region*."""
    import shapely
    e = strips.reshape(-1, 6, STRIDE)
    if region is None or region.is_empty or not len(e):
        return np.zeros(len(e), bool)
    a, b = e[:, 0, :2].astype(float), e[:, 1, :2].astype(float)
    d = b - a
    ln = np.maximum(np.hypot(d[:, 0], d[:, 1]), 1e-12)
    # The copper lies left of a -> b; step a hair's breadth into it, off the
    # line the pad and the other metal were cut along.
    inward = np.stack([-d[:, 1], d[:, 0]], axis=1) / ln[:, None]
    points = shapely.points((a + b) / 2 + inward * np.minimum(1e-3, ln / 4)[:, None])
    parts = _polygons([region])
    hit, _ = shapely.STRtree(parts).query(points, predicate="intersects")
    out = np.zeros(len(e), bool)
    out[hit] = True
    return out


def _split_finish(bare, pads, outline):
    """Clip pad footprints to the board and separate their finish from other metal."""
    import shapely
    if not pads:
        return None, None, bare
    footprints = _merge(_polygons(pads))
    if footprints is not None and outline is not None and not outline.is_empty:
        footprints = shapely.intersection(footprints, outline)
    if bare is None or bare.is_empty:
        return footprints, None, None
    b_parts, f_parts = _polygons([bare]), _polygons([footprints])
    if not len(f_parts):
        return footprints, None, bare
    # A piece of bare copper inside one footprint is all pad metal, one clear
    # of them all is all other metal: only those across a footprint's edge
    # are cut, each against just the footprints it meets.
    tree = shapely.STRtree(f_parts)
    bi, fi = tree.query(b_parts, predicate="intersects")
    wb, _ = tree.query(b_parts, predicate="within")
    inside = np.zeros(len(b_parts), bool)
    inside[wb] = True
    touched = np.zeros(len(b_parts), bool)
    touched[bi] = True
    cross = ~inside[bi]
    bi, fi = bi[cross], fi[cross]
    metal = np.concatenate([b_parts[inside],
                            _cut_each(shapely.intersection, b_parts, bi, f_parts, fi)])
    other = np.concatenate([b_parts[~touched],
                            _cut_each(shapely.difference, b_parts, bi, f_parts, fi)])
    return footprints, _merge(metal), _merge(other)


def _polygons(geoms) -> np.ndarray:
    """The non-empty polygons in *geoms* (geometries of any kind)."""
    import shapely
    parts = shapely.get_parts(np.asarray(geoms, dtype=object))
    parts = parts[~shapely.is_empty(parts)]
    return parts[shapely.get_type_id(parts) == 3]


def _merge(parts: np.ndarray):
    """*parts* (polygons) as one geometry, None if none: only those that meet
    another are unioned (a union of a whole face's pieces takes seconds, and
    most meet nothing)."""
    import shapely
    if not len(parts):
        return None
    a, b = shapely.STRtree(parts).query(parts, predicate="intersects")
    meets = np.zeros(len(parts), bool)
    meets[a[a != b]] = True
    alone = parts[~meets]
    bad = ~shapely.is_valid(alone)
    if bad.any():
        alone = np.concatenate([alone[~bad], _polygons(shapely.make_valid(alone[bad]))])
    joined = _polygons([shapely.union_all(parts[meets])]) if meets.any() else alone[:0]
    out = np.concatenate([alone, joined])
    if not len(out):
        return None
    return shapely.MultiPolygon(list(out)) if len(out) > 1 else out[0]


def _cut_each(op, a_parts: np.ndarray, ai: np.ndarray, b_parts: np.ndarray,
              bi: np.ndarray) -> np.ndarray:
    """``op(a, the b's it meets)`` for each *a* named in *ai*, *ai* and *bi*
    the pairs that meet; the *b_parts* must not overlap. The polygons."""
    import shapely
    if not len(ai):
        return a_parts[:0]
    order = np.argsort(ai, kind="stable")
    ai, bi = ai[order], bi[order]
    first, group = np.unique(ai, return_inverse=True)
    others = shapely.multipolygons(b_parts[bi], indices=group)
    return _polygons(op(a_parts[first], others))


def _layer_copper(shapes, layer_id):
    """The copper on *layer_id* (every net's), as one array of polygons."""
    import shapely
    if layer_id is None or not shapes:
        return None
    geoms = [g for (lid, _net), g in shapes.items() if lid == layer_id and g is not None]
    if not geoms:
        return None
    parts = shapely.get_parts(np.asarray(geoms, dtype=object))
    parts = parts[~shapely.is_empty(parts)]
    parts = parts[shapely.get_type_id(parts) == 3]            # polygons
    if not len(parts):
        return None
    return shapely.MultiPolygon(list(parts)) if len(parts) > 1 else parts[0]


def _bare_copper(copper, openings, outline):
    """``(bare copper, bare laminate)``: the copper in the mask openings,
    and the openings on the board where no copper is."""
    import shapely
    if openings is None or openings.is_empty:
        return None, None
    if outline is not None and not outline.is_empty:
        openings = shapely.intersection(openings, outline)
    if openings.is_empty:
        return None, None
    if copper is None:
        return None, openings
    o_parts = _polygons([openings])
    c_parts = _polygons([copper])
    # An opening inside one copper polygon is bare copper as it is; only the
    # rest are cut, each copper polygon once against all the openings it
    # meets (cutting a large pour once per opening took most of the time).
    # The openings are one union (fypa.viewer.features.mask_openings), so
    # they do not overlap.
    tree = shapely.STRtree(o_parts)
    ci, oi = tree.query(c_parts, predicate="intersects")
    if not len(ci):
        return None, openings
    _, oc = tree.query(c_parts, predicate="contains")
    whole = np.zeros(len(o_parts), bool)
    whole[oc] = True
    cut = ~whole[oi]
    bare = _merge(np.concatenate([o_parts[whole], _cut_each(shapely.intersection, c_parts,
                                                            ci[cut], o_parts, oi[cut])]))
    # The laminate is drawn under the bare copper, so the openings themselves
    # serve: no difference to take.
    return bare, openings


#: Polygons with at least this many vertices are triangulated by Triangle
#: (:func:`fypa.viewer.copper_tris.triangulate_rings`): GEOS's constrained
#: Delaunay takes seconds on a large pour with thousands of clearances.
_TRIANGLE_MIN_VERTS = 2000


def _tris(geom) -> np.ndarray:
    """``(3k, 2)`` triangles filling *geom*'s polygons."""
    import shapely
    if geom is None or geom.is_empty:
        return np.zeros((0, 2))
    polys = np.asarray([p for p in shapely.get_parts(geom)
                        if p.geom_type == "Polygon" and not p.is_empty], dtype=object)
    if not len(polys):
        return np.zeros((0, 2))
    big = shapely.get_num_coordinates(polys) >= _TRIANGLE_MIN_VERTS
    out = []
    if big.any():
        from fypa.viewer.copper_tris import triangulate_rings
        for p in polys[big]:
            t = triangulate_rings(shapely.get_coordinates(p.exterior),
                                  [shapely.get_coordinates(h) for h in p.interiors])
            out.append(t if len(t) else _cdt(np.asarray([p], dtype=object)))
    out.append(_cdt(polys[~big]))
    return np.concatenate([np.asarray(t, np.float64).reshape(-1, 2) for t in out])


def _cdt(polys: np.ndarray) -> np.ndarray:
    """GEOS's constrained Delaunay triangles of *polys*, ``(3k, 2)``."""
    import shapely
    if not len(polys):
        return np.zeros((0, 2))
    t = shapely.get_parts(shapely.constrained_delaunay_triangles(polys))
    if not len(t):
        return np.zeros((0, 2))
    return shapely.get_coordinates(shapely.get_exterior_ring(t)).reshape(-1, 4, 2)[:, :3, :] \
        .reshape(-1, 2)
