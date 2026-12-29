# Adapted from FYTA fyta/viewer/lit_surface.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
# FYTA's own, written to go to FYPA's GL viewer with it. AGPL-3.0-or-later; see NOTICE.
"""Lit surfaces for the GL mesh viewer: the realistic board's pass.

Everything else the viewer draws is flat colour. This pass shades what it
draws, as a manufactured board reads: a diffuse and a specular term from a key
light that travels with the camera (a little up and to its left), a soft fill
from all round, and for metals a studio reflection (a bright softbox above, a
dark floor) seen in the camera's frame, so a gold pad glints as the board is
turned and reads as metal even flat on in 2D.

Geometry is triangles in buffers of 8 floats a vertex: position (x, y, z),
normal (x, y, z) and a bevel offset (x, y). The offset is a direction in the
board's plane, scaled by the bevel width at draw time, so the strips that
give copper its raised edge (:func:`bevel_strips`) stay about a pixel or two
wide at every zoom. A draw (:class:`SurfaceDraw`) names a buffer, its colour
and its material, a z added to its vertices and a sign for its normals' z (one
flat buffer serves the board's top face and, turned over, its bottom one).

A buffer may instead be :data:`COLOUR_STRIDE` wide: the same 8 floats, then a
colour (r, g, b) and a weight (0..1) giving how much of it replaces the draw's
own colour. Component bodies use this for their STEP models' colours; a face
the model leaves uncoloured has weight 0 and takes the draw's colour. A draw
with ``own_colours`` off ignores the extra columns, so the colours switch on
and off without uploading again.

A draw can also name one of the viewer's per-layer copper buffers
(:meth:`GLMeshViewer.set_copper_geometry`), which hold bare xy: it is lit as
a flat face, so the copper already on the GPU is drawn again without a copy.

Order and depth. In 3D the opaque solids (``base``) draw first, writing depth;
every other draw is a decal over them: depth-tested with a small pull toward
the camera and writing none, in list order, so later decals lie over earlier
ones and the board still hides what is behind it. In 2D nothing is
depth-tested: list order is the picture.

Speed. Each draw costs the processor far more than its triangles cost the
graphics card, so many small meshes in one material share a buffer and a draw
(``ranges``). A buffer whose vertices differ only in x and y, as every flat
face's do, is kept as just those. In 3D a decal on a face turned away from the
camera is skipped: the solid it lies on hides it, unless the camera is inside.
"""
from __future__ import annotations

import ctypes
import math
from dataclasses import dataclass

import numpy as np

#: Floats a vertex: position, normal, bevel offset.
STRIDE = 8
#: Floats a vertex of a buffer with its own colours: the above, then colour
#: (r, g, b) and its weight.
COLOUR_STRIDE = STRIDE + 4
#: The tilt of a bevel strip's normal from the face's (degrees): how steep the
#: copper's edge is lit as.
BEVEL_TILT_DEG = 50.0
#: The bevel strips' width on screen (pixels), and its bounds in the world (mm).
BEVEL_PX = 2.2
BEVEL_MIN_MM = 0.004
BEVEL_MAX_MM = 0.12
#: Edges meeting at a turn under this (degrees) share a normal there, so an
#: arc or a circle (many short edges) shades smoothly; a sharper corner keeps
#: its crease.
SMOOTH_DEG = 35.0
#: The longest a strip's mitred corner may grow, in strip widths.
MITRE_MAX = 2.0

VERTEX_SRC = """
#version 330 core
layout(location = 0) in vec3 a_pos;
layout(location = 1) in vec3 a_nrm;
layout(location = 2) in vec2 a_off;
layout(location = 3) in vec4 a_col;
uniform mat4 u_mvp;
uniform float u_z;
uniform float u_zscale;
uniform float u_nz;
uniform float u_bevel;
out vec3 v_pos;
out vec3 v_nrm;
out vec4 v_col;
void main() {
    vec3 p = a_pos;
    v_col = a_col;
    p.xy += a_off * u_bevel;
    p.z = p.z * u_zscale + u_z;
    v_pos = p;
    v_nrm = vec3(a_nrm.xy, a_nrm.z * u_nz);
    gl_Position = u_mvp * vec4(p, 1.0);
}
"""

FRAGMENT_SRC = """
#version 330 core
in vec3 v_pos;
in vec3 v_nrm;
in vec4 v_col;
uniform vec4 u_color;
uniform float u_metal;
uniform float u_gloss;
uniform float u_spec;
uniform vec3 u_eye;
uniform vec3 u_light;
uniform vec3 u_right;
uniform vec3 u_up;
uniform vec3 u_back;
uniform int u_ortho;
out vec4 frag_color;

// The studio a metal reflects, in the camera's frame: a bright softbox
// overhead and a little behind the camera, a mid grey horizon, a dark floor.
vec3 studio(vec3 r) {
    float up = r.y;
    vec3 c = up > 0.0 ? mix(vec3(0.55), vec3(1.05), smoothstep(0.0, 0.85, up))
                      : mix(vec3(0.55), vec3(0.16), smoothstep(0.0, 0.6, -up));
    float box = smoothstep(0.55, 0.95, dot(r, normalize(vec3(-0.35, 0.55, 0.75))));
    return c + vec3(0.35) * box;
}

void main() {
    vec3 n = normalize(v_nrm);
    vec3 v = u_ortho == 1 ? normalize(u_back) : normalize(u_eye - v_pos);
    if (dot(n, v) < 0.0) n = -n;               // two-sided
    vec3 l = normalize(u_light - v_pos);
    vec3 h = normalize(l + v);
    float ndl = max(dot(n, l), 0.0);
    float ndh = max(dot(n, h), 0.0);
    float shin = mix(6.0, 220.0, u_gloss * u_gloss);
    float lobe = pow(ndh, shin) * (shin + 8.0) / 40.0;
    // A vertex's own colour (a STEP model's) over the draw's, by its weight.
    vec3 base = mix(u_color.rgb, v_col.rgb, clamp(v_col.a, 0.0, 1.0));
    // The normal and the reflection in the camera's frame (for the studio).
    vec3 nc = vec3(dot(n, u_right), dot(n, u_up), dot(n, u_back));
    vec3 vc = vec3(dot(v, u_right), dot(v, u_up), dot(v, u_back));
    vec3 rc = reflect(-vc, nc);
    float fill = 0.42;                         // the room's light, all round
    vec3 rgb;
    if (u_metal > 0.5) {
        vec3 env = studio(rc);
        rgb = base * (0.30 + 0.55 * env + 0.35 * ndl) + base * lobe * 0.55 * u_spec
              + vec3(0.10) * lobe * u_spec;
    } else {
        float fres = 0.04 + 0.30 * pow(1.0 - max(dot(n, v), 0.0), 5.0);
        rgb = base * (fill + 0.62 * ndl) + vec3(u_spec * lobe * 0.14)
              + studio(rc) * fres * u_spec;
    }
    frag_color = vec4(rgb, u_color.a);
}
"""


@dataclass
class SurfaceDraw:
    """One lit draw: buffer *key* in colour *rgba* with a material.

    *key* is a buffer given to :meth:`LitSurfacePass.set_geometry`, or
    ``("copper", k)`` for the viewer's copper buffer *k* (bare xy, lit as a
    face whose normal is +z times *nz*). *metal* draws it as a metal (its
    colour the reflection's tint); *gloss* 0 is matte, 1 polished; *spec*
    scales the highlight. *base*: an opaque solid that writes depth (3D).
    *own_colours*: draw a :data:`COLOUR_STRIDE` buffer's own vertex colours
    (off: all in *rgba*). *ranges*: draw only these runs of the buffer's
    vertices, ``(firsts, counts)``. *z_scale* multiplies the buffer's own z,
    before *z* is added."""
    key: object
    rgba: tuple[float, float, float, float]
    z: float = 0.0
    nz: float = 1.0
    metal: bool = False
    gloss: float = 0.4
    spec: float = 0.5
    base: bool = False
    own_colours: bool = True
    ranges: tuple[np.ndarray, np.ndarray] | None = None
    z_scale: float = 1.0


def flat_vertices(tris_xy: np.ndarray, z: float = 0.0) -> np.ndarray:
    """``(3k, 2)`` triangle corners as lit vertices on the plane *z*, facing +z."""
    xy = np.asarray(tris_xy, np.float32).reshape(-1, 2)
    out = np.zeros((len(xy), STRIDE), np.float32)
    out[:, :2] = xy
    out[:, 2] = z
    out[:, 5] = 1.0
    return out


def with_colours(verts: np.ndarray, rgb: np.ndarray | None = None) -> np.ndarray:
    """*verts* (``(n, STRIDE)``) widened to :data:`COLOUR_STRIDE`, with a
    colour per vertex from *rgb* (``(n, 3)``; NaN rows, or None, for none:
    those take the draw's colour)."""
    v = np.asarray(verts, np.float32).reshape(-1, STRIDE)
    out = np.zeros((len(v), COLOUR_STRIDE), np.float32)
    out[:, :STRIDE] = v
    if rgb is not None:
        rgb = np.asarray(rgb, np.float32).reshape(-1, 3)
        own = np.isfinite(rgb).all(axis=1)
        out[own, STRIDE:STRIDE + 3] = np.clip(rgb[own], 0.0, 1.0)
        out[own, STRIDE + 3] = 1.0
    return out


def merge_ranges(first: np.ndarray, count: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Runs of vertices in rising order, those that touch joined into one."""
    first, count = np.asarray(first, np.int32), np.asarray(count, np.int32)
    if not len(first):
        return first, count
    end = first + count
    new = np.r_[True, first[1:] != end[:-1]]
    first = first[new]
    return first, end[np.r_[new[1:], True]] - first


def ring_segments_outward(geom) -> tuple[np.ndarray, np.ndarray]:
    """Every boundary segment of *geom*'s polygons, ``(a, b)`` each ``(m, 2)``,
    run so the polygon lies to the left: its outward side is the right."""
    import shapely
    polys = [p for p in shapely.get_parts(geom) if p.geom_type == "Polygon" and not p.is_empty]
    if not polys:
        z = np.zeros((0, 2))
        return z, z
    polys = shapely.orient_polygons(np.asarray(polys, dtype=object))
    rings = shapely.get_rings(polys)
    xy, idx = shapely.get_coordinates(rings, return_index=True)
    same = idx[:-1] == idx[1:]
    return xy[:-1][same], xy[1:][same]


@dataclass
class _Edges:
    """Boundary edges ``a -> b`` of a geometry (outward to the right), with
    per-end normals (*na*, *nb*: shared with the neighbouring edge where the
    turn is gentle, so curves shade smoothly) and per-end mitre offsets (*ma*,
    *mb*: the same point for both edges meeting at a corner, so strips built
    on them close up)."""
    a: np.ndarray
    b: np.ndarray
    na: np.ndarray
    nb: np.ndarray
    ma: np.ndarray
    mb: np.ndarray


def _ring_edges(geom) -> _Edges | None:
    import shapely
    polys = [p for p in shapely.get_parts(geom) if p.geom_type == "Polygon" and not p.is_empty]
    if not polys:
        return None
    polys = shapely.orient_polygons(np.asarray(polys, dtype=object))
    xy, idx = shapely.get_coordinates(shapely.get_rings(polys), return_index=True)
    same = idx[:-1] == idx[1:]
    a, b, ring = xy[:-1][same], xy[1:][same], idx[:-1][same]
    d = b - a
    ln = np.hypot(d[:, 0], d[:, 1])
    keep = ln > 1e-9
    a, b, d, ln, ring = a[keep], b[keep], d[keep], ln[keep], ring[keep]
    m = len(a)
    if not m:
        return None
    n = np.stack([d[:, 1], -d[:, 0]], axis=1) / ln[:, None]     # outward
    # Each edge's neighbours on its own (closed) ring.
    i = np.arange(m)
    first = np.r_[True, ring[1:] != ring[:-1]]
    last = np.r_[ring[1:] != ring[:-1], True]
    start = np.maximum.accumulate(np.where(first, i, 0))
    end = np.minimum.accumulate(np.where(last, i, m - 1)[::-1])[::-1]
    prev = np.where(first, end, i - 1)
    nxt = np.where(last, start, i + 1)

    def corner(n0, n1):
        """At the corner from edge normal *n0* to *n1*: its bisector, the
        mitre offset and whether the turn is gentle enough to smooth."""
        s = n0 + n1
        sl = np.hypot(s[:, 0], s[:, 1])
        bis = np.where(sl[:, None] > 1e-6, s / np.maximum(sl, 1e-12)[:, None], n1)
        half = np.clip((bis * n1).sum(axis=1), 1.0 / MITRE_MAX, None)
        smooth = (n0 * n1).sum(axis=1) > math.cos(math.radians(SMOOTH_DEG))
        return bis, bis / half[:, None], smooth

    bis_a, ma, sm_a = corner(n[prev], n)
    bis_b, mb, sm_b = corner(n, n[nxt])
    na = np.where(sm_a[:, None], bis_a, n)
    nb = np.where(sm_b[:, None], bis_b, n)
    return _Edges(a, b, na, nb, ma, mb)


def bevel_strips(geom, *, inset: bool = False) -> np.ndarray:
    """Lit vertices of a strip along every edge of *geom* (copper): its
    normal tilted out from the face by :data:`BEVEL_TILT_DEG`, so the edges
    facing the light catch it and the others fall dark, as a raised edge.
    With inset, the whole strip sits inside the copper so covering a pad
    also hides its raised edge. The width is set at draw time. Its corners
    are mitred and its normals shared along a curve, so a round pad's or an
    arc's edge reads as one smooth bevel, not a fan of facets."""
    e = _ring_edges(geom)
    if e is None:
        return np.zeros((0, STRIDE), np.float32)
    s, c = math.sin(math.radians(BEVEL_TILT_DEG)), math.cos(math.radians(BEVEL_TILT_DEG))

    def tilt(v):
        return np.concatenate([v * s, np.full((len(v), 1), c)], axis=1)

    nra, nrb = tilt(e.na), tilt(e.nb)
    out = np.zeros((len(e.a), 6, STRIDE), np.float32)
    # (a in, b in, b out), (a in, b out, a out)
    inner, outer = (-1.0, 0.0) if inset else (-0.5, 0.5)
    ends = [(e.a, nra, e.ma, inner), (e.b, nrb, e.mb, inner), (e.b, nrb, e.mb, outer),
            (e.a, nra, e.ma, inner), (e.b, nrb, e.mb, outer), (e.a, nra, e.ma, outer)]
    for k, (p, nrm, mitre, side) in enumerate(ends):
        out[:, k, :2] = p
        out[:, k, 3:6] = nrm
        out[:, k, 6:8] = mitre * side
    return out.reshape(-1, STRIDE)


def wall_vertices(geom, z_top: float, z_bottom: float) -> np.ndarray:
    """Lit vertices of *geom*'s side walls from *z_bottom* to *z_top*, each
    facing out of the solid (the board's edge, its cutouts' sides); normals
    shared along a curve, so a round hole's wall shades smoothly."""
    e = _ring_edges(geom)
    if e is None:
        return np.zeros((0, STRIDE), np.float32)
    out = np.zeros((len(e.a), 6, STRIDE), np.float32)
    corners = [(e.a, e.na, z_bottom), (e.b, e.nb, z_bottom), (e.b, e.nb, z_top),
               (e.a, e.na, z_bottom), (e.b, e.nb, z_top), (e.a, e.na, z_top)]
    for k, (p, nrm, z) in enumerate(corners):
        out[:, k, :2] = p
        out[:, k, 2] = z
        out[:, k, 3:5] = nrm
    return out.reshape(-1, STRIDE)


class LitSurfacePass:
    """The viewer's lit pass: its program, buffers and draw list. The viewer
    calls :meth:`init_gl` from ``initializeGL``, :meth:`context_lost` when
    its context goes, :meth:`flush` with the other uploads and :meth:`draw`
    first in each scene."""

    def __init__(self) -> None:
        self._prog = None
        self._vao = None
        self._loc: dict[str, int] = {}
        self._bufs: dict[object, dict] = {}
        self._trash: list = []
        self.draws: list[SurfaceDraw] = []

    # --- data (any thread holding the GUI; uploads wait for the paint) ---------

    def has_geometry(self, key, version=None) -> bool:
        buf = self._bufs.get(key)
        return buf is not None and buf["version"] == version

    def set_geometry(self, key, verts: np.ndarray, version=None) -> None:
        arr = np.ascontiguousarray(verts, dtype=np.float32)
        stride = COLOUR_STRIDE if arr.ndim == 2 and arr.shape[1] == COLOUR_STRIDE else STRIDE
        arr = arr.reshape(-1, stride)
        rest = arr[0, 2:].copy() if len(arr) and stride == STRIDE else None
        flat = rest is not None and bool((arr[:, 2:] == rest).all())
        buf = self._bufs.get(key)
        if buf is None:
            buf = self._bufs[key] = {"vbo": None}
        buf["n"] = int(arr.shape[0])
        buf["stride"] = 2 if flat else stride
        #: What every vertex shares after x and y, for a buffer of just those.
        buf["rest"] = [float(c) for c in rest] if flat and rest is not None else None
        buf["version"] = version
        buf["pending"] = np.ascontiguousarray(arr[:, :2]) if flat else arr

    def retain(self, keep) -> None:
        """Free every buffer whose key is not in *keep*."""
        for key in [k for k in self._bufs if k not in keep]:
            vbo = self._bufs.pop(key)["vbo"]
            if vbo is not None:
                self._trash.append(vbo)

    # --- GL (the viewer's context current) --------------------------------------

    def init_gl(self) -> None:
        from PySide6.QtOpenGL import (
            QOpenGLShader,
            QOpenGLShaderProgram,
            QOpenGLVertexArrayObject,
        )
        prog = QOpenGLShaderProgram()
        prog.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, VERTEX_SRC)
        prog.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, FRAGMENT_SRC)
        if not prog.link():
            raise RuntimeError(f"lit surface shader link failed: {prog.log()}")
        self._prog = prog
        self._loc = {n: prog.uniformLocation(n) for n in (
            "u_mvp", "u_z", "u_zscale", "u_nz", "u_bevel", "u_color", "u_metal", "u_gloss", "u_spec",
            "u_eye", "u_light", "u_right", "u_up", "u_back", "u_ortho")}
        self._vao = QOpenGLVertexArrayObject()
        self._vao.create()

    def context_lost(self) -> None:
        """The buffers died with the context: upload them again."""
        self._trash.clear()
        for key in list(self._bufs):
            buf = self._bufs[key]
            buf["vbo"] = None
            if buf.get("pending") is None:
                del self._bufs[key]

    def lost_keys(self) -> bool:
        """Whether any buffer must be handed over again (after a lost context)."""
        return any(b["vbo"] is None and b.get("pending") is None for b in self._bufs.values())

    def flush(self) -> None:
        from PySide6.QtOpenGL import QOpenGLBuffer
        for vbo in self._trash:
            vbo.destroy()
        self._trash.clear()
        for buf in self._bufs.values():
            pending = buf.get("pending")
            if pending is None:
                continue
            if buf["vbo"] is None:
                buf["vbo"] = QOpenGLBuffer(QOpenGLBuffer.Type.VertexBuffer)
                buf["vbo"].create()
            buf["vbo"].bind()
            buf["vbo"].allocate(pending.tobytes(), pending.nbytes)
            buf["vbo"].release()
            buf["pending"] = None

    def _camera(self, viewer) -> dict:
        """Eye, light and the camera's axes, for the shader."""
        if viewer._view_mode == "3d":
            eye = np.array(viewer._camera_position(), float)
            target = np.array(viewer._cam_target, float)
            back = eye - target
            dist = max(float(np.linalg.norm(back)), 1e-6)
            back /= dist
            up = np.array(viewer._orbit_up_vector(), float)
            up -= back * float(up @ back)
            up /= max(float(np.linalg.norm(up)), 1e-9)
            right = np.cross(up, back)
            ortho = viewer._cam_projection == "orthographic"
        else:
            x0, x1, y0, y1 = viewer.view_range()
            dist = 1.5 * max(x1 - x0, y1 - y0, 1e-3)
            target = np.array([(x0 + x1) / 2, (y0 + y1) / 2, 0.0])
            sign = -1.0 if viewer.from_bottom else 1.0
            back = np.array([0.0, 0.0, sign])
            up = np.array([0.0, 1.0, 0.0])
            right = np.array([sign, 0.0, 0.0])
            eye = target + back * dist
            ortho = True
        # A headlight, a little up and to the left: whichever face is toward
        # the camera is lit alike (the board's underside as its top).
        light = eye + (-0.4 * right + 0.2 * up) * dist
        mpp = float(getattr(viewer, "_mm_per_pixel", 0.05) or 0.05)
        bevel = min(max(BEVEL_PX * mpp, BEVEL_MIN_MM), BEVEL_MAX_MM)
        return {"eye": eye, "light": light, "right": right, "up": up, "back": back,
                "ortho": ortho, "bevel": bevel}

    @staticmethod
    def _faces_away(cam: dict, d: SurfaceDraw, exaggeration: float) -> bool:
        """Whether the camera is behind the face the decal *d* lies on."""
        toward = cam["back"][2] if cam["ortho"] else cam["eye"][2] - d.z * exaggeration
        return float(toward) * d.nz < 0.0

    def draw(self, viewer, mvp, copper_bufs: dict, *, in_2d: bool) -> None:
        """Draw the list (see the module's note on order and depth)."""
        vao = self._vao
        if self._prog is None or vao is None or not self.draws:
            return
        from OpenGL import GL
        cam = self._camera(viewer)
        prog, loc = self._prog, self._loc
        prog.bind()
        prog.setUniformValue(loc["u_mvp"], mvp)
        for name in ("eye", "light", "right", "up", "back"):
            GL.glUniform3f(loc["u_" + name], *(float(c) for c in cam[name]))
        GL.glUniform1i(loc["u_ortho"], 1 if cam["ortho"] else 0)
        GL.glUniform1f(loc["u_bevel"], float(cam["bevel"]))
        vao.bind()
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        order = ([d for d in self.draws if d.base] + [d for d in self.draws if not d.base]
                 if not in_2d else list(self.draws))
        zx = float(viewer.vertical_exaggeration())
        hidden = [] if in_2d else [self._faces_away(cam, d, zx) for d in order if not d.base]
        # From inside the board every face is turned away, and is seen.
        skip_away = any(d.base for d in order) and not all(hidden)
        decals = False
        try:
            for d in order:
                if skip_away and not d.base and self._faces_away(cam, d, zx):
                    continue
                if not in_2d and not d.base and not decals:
                    decals = True
                    GL.glDepthMask(GL.GL_FALSE)
                    GL.glDepthFunc(GL.GL_LEQUAL)
                    GL.glEnable(GL.GL_POLYGON_OFFSET_FILL)
                    GL.glPolygonOffset(-1.0, -4.0)
                z = float(d.z)
                if isinstance(d.key, tuple) and len(d.key) == 2 and d.key[0] == "copper":
                    buf = copper_bufs.get(d.key[1])
                    if buf is None or buf["vbo"] is None or buf["n"] <= 0:
                        continue
                    buf["vbo"].bind()
                    GL.glEnableVertexAttribArray(0)
                    GL.glVertexAttribPointer(0, 2, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
                    buf["vbo"].release()
                    GL.glDisableVertexAttribArray(1)
                    GL.glDisableVertexAttribArray(2)
                    GL.glDisableVertexAttribArray(3)
                    GL.glVertexAttrib3f(1, 0.0, 0.0, 1.0)
                    GL.glVertexAttrib2f(2, 0.0, 0.0)
                    GL.glVertexAttrib4f(3, 0.0, 0.0, 0.0, 0.0)
                else:
                    buf = self._bufs.get(d.key)
                    if buf is None or buf["vbo"] is None or buf["n"] <= 0:
                        continue
                    stride, rest = buf["stride"], buf["rest"]
                    if rest is not None:
                        # x and y from the buffer, the z they share added to u_z.
                        attribs = [(2, 0)]
                        for i in (1, 2):
                            GL.glDisableVertexAttribArray(i)
                        GL.glVertexAttrib3f(1, *rest[1:4])
                        GL.glVertexAttrib2f(2, *rest[4:6])
                        z += rest[0] * float(d.z_scale)
                    else:
                        attribs = [(3, 0), (3, 12), (2, 24)]
                    if stride == COLOUR_STRIDE and d.own_colours:
                        attribs.append((4, STRIDE * 4))
                    else:
                        GL.glDisableVertexAttribArray(3)
                        GL.glVertexAttrib4f(3, 0.0, 0.0, 0.0, 0.0)
                    buf["vbo"].bind()
                    for i, (size, off) in enumerate(attribs):
                        GL.glEnableVertexAttribArray(i)
                        GL.glVertexAttribPointer(i, size, GL.GL_FLOAT, GL.GL_FALSE,
                                                 stride * 4, ctypes.c_void_p(off))
                    buf["vbo"].release()
                r, g, b, a = (float(c) for c in d.rgba)
                GL.glUniform4f(loc["u_color"], r, g, b, a)
                GL.glUniform1f(loc["u_z"], z)
                GL.glUniform1f(loc["u_zscale"], float(d.z_scale))
                GL.glUniform1f(loc["u_nz"], float(d.nz))
                GL.glUniform1f(loc["u_metal"], 1.0 if d.metal else 0.0)
                GL.glUniform1f(loc["u_gloss"], float(d.gloss))
                GL.glUniform1f(loc["u_spec"], float(d.spec))
                if d.ranges is None:
                    GL.glDrawArrays(GL.GL_TRIANGLES, 0, int(buf["n"]))
                elif len(d.ranges[0]):
                    GL.glMultiDrawArrays(GL.GL_TRIANGLES, *d.ranges, len(d.ranges[0]))
        finally:
            if decals:
                GL.glDisable(GL.GL_POLYGON_OFFSET_FILL)
                GL.glDepthMask(GL.GL_TRUE)
                GL.glDepthFunc(GL.GL_LESS)
            for i in range(4):
                GL.glDisableVertexAttribArray(i)
            GL.glDisable(GL.GL_BLEND)
            vao.release()
            prog.release()
