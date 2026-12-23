# Swipe clipping from FYTA fyta/viewer/fypa_copies/gl_mesh_viewer.py at
# ee12e84, adapted for FYPA mesh runs. AGPL-3.0-or-later, see NOTICE.
# Adapted from FYTA fyta/viewer/fypa_copies/gl_mesh_viewer.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
# Copied from FYPA (github.com/anarthrous-eda/FYPA) fypa/gl_mesh_viewer.py at commit
# e37b443; the navlib_camera import path differs, FYTA can draw the top-left chip
# in the bottom-right corner (set_overlay_text_right), and FYTA adds the "flame"
# marker symbol and LegendRow.symbol (both to go back to FYPA); set_outlines takes
# RGBA as well as RGB and the thick lines blend by it (FYTA's Board Features rows
# fade their lines); FYTA adds the 2D scale bar (set_show_scale_bar). The mesh
# wireframe is drawn after the after-mesh copper, can be lifted
# (set_mesh_edges_lift) and is depth-tested with LEQUAL in 3D. FYTA adds the
# editor's snap grid: its lines over the board while placing (set_snap_grid), a snapped rubber band (set_marquee_snap,
# editorMarqueeMoved) and a readout beside the cursor (set_cursor_readout).
# For FYTA's air region: the editor grid can follow a snap step (editor_snap_mm),
# 3D editor handles can be dragged (set_editor_handle_hit_test,
# editorHandleDrag*) and overlay fills can end in a veil drawn without depth
# (set_overlay_fills veil_count). set_arrows takes a colour per vertex (colors), for
# the solved air's velocity arrows. The orthographic depth slab also holds an extra
# box (set_scene_extra_box: the air region, which can reach well past the board).
# FYTA adds a lit pass drawn first in every scene, for the realistic board
# (fypa.viewer.lit_surface: set_surface_geometry, set_surface_draws), and an
# overlay label may name its printed face ("face") and use outline lettering ("wire").
# The heatmap shader can trace isotherms on one layer, including its relief.
# The host draws an editor grid in both projections and part callouts after the labels.
# Overlay chips keep light text in both themes.
# AGPL-3.0-or-later; see NOTICE.
"""Custom QOpenGLWidget that renders a 2D FEM mesh natively on the GPU.

This is the high-performance replacement for the pyqtgraph
``GraphicsLayoutWidget`` + ``ImageItem`` heatmap canvas. Instead of
rasterising the mesh to a CPU RGBA texture and uploading it every time
the user zooms, the triangle mesh lives in a GPU vertex buffer and the
fragment shader interpolates the colour per pixel using a 1-D colormap
LUT texture. Pan and zoom become single matrix updates - no resampling,
always pixel-sharp at any zoom level.

Public API
----------
Construction: ``GLMeshViewer(parent=None)``.

Data flow:
* :meth:`set_mesh(xs, ys, tris)` - upload vertex positions + triangle
  indices once per (layer, rail, rail-only) change.
* :meth:`set_values(values)` - push per-vertex scalar values for the
  current mode. Cheap (one buffer upload).
* :meth:`set_levels(vmin, vmax)` - update colormap window. Free (one
  uniform update - no GPU work until next paint).
* :meth:`set_colormap(lut_rgba_256)` - change the colour ramp. Rare.

View interaction:
* :meth:`fit_to_data()` - reset view so the data fills the widget.
* :meth:`set_view_center_scale(cx, cy, mm_per_pixel)` - explicit view.
* :meth:`view_range()` - current visible mm rectangle.

Signals:
* :attr:`viewChanged` - emitted on pan / zoom / resize.
* :attr:`mouseHoveredAt(world_x, world_y, inside)` - every mouse move.

Overlays (drawn via :class:`QPainter` inside ``paintGL``):
* :meth:`set_overlay_top_left(text_html)` - title chip top-left corner.
* :meth:`set_overlay_top_right(text_html)` - legend top-right corner.
* :meth:`set_markers(list_of_marker_groups)` - scatter overlays.

Vector-field arrows (drawn via the line shader, in world space):
* :meth:`set_arrows(positions, color)` - push GL_LINES vertices that
  encode arrow shafts + arrowheads.
* :meth:`clear_arrows()`.
"""
from __future__ import annotations

import ctypes
import logging
import math
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from OpenGL import GL
from PySide6.QtCore import QElapsedTimer, QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QFontMetricsF,
    QMatrix4x4,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QSurfaceFormat,
    QTextDocument,
    QVector3D,
)
from PySide6.QtOpenGL import (
    QOpenGLBuffer,
    QOpenGLFramebufferObject,
    QOpenGLFramebufferObjectFormat,
    QOpenGLShader,
    QOpenGLShaderProgram,
    QOpenGLTexture,
    QOpenGLVertexArrayObject,
)
from PySide6.QtOpenGLWidgets import QOpenGLWidget

from fypa.offscreen_gl import OffscreenGLWidget


# OpenGL 3.3 core profile shaders. The vertex shader applies an
# orthographic MVP transform; the fragment shader looks up a colour from
# the 1-D colormap texture using the normalised value passed through
# from the vertex shader.
_VERTEX_SHADER_SRC = """
#version 330 core
layout(location = 0) in vec3 a_position;
layout(location = 1) in float a_value;
layout(location = 2) in float a_alpha;
layout(location = 3) in float a_neutral;
uniform mat4 u_mvp;
uniform vec2 u_levels;
// Relief view: each vertex is lifted by u_relief * (its normalised value),
// so the copper becomes a height field whose height matches the colour bar
// (a value clamped at the scale's Min / Max clamps the height too).
// u_relief is in pre-exaggeration world z; 0 leaves the mesh flat.
uniform float u_relief;
// "Ignoring layers" relief: every layer plane is squashed toward u_z_pivot
// (the top copper layer) by u_z_scale, so height comes from the value alone;
// the tiny residual keeps stack order as a tie-break between layers at the
// same value. u_z_scale = 1 leaves layer positions untouched.
uniform float u_z_pivot;
uniform float u_z_scale;
// Plane z before relief, layer minimum, inverse interval and contour count.
uniform vec4 u_isotherms;
out float v_iso;
out float v_norm;
out float v_alpha;
out float v_neutral;
void main() {
    float span = max(u_levels.y - u_levels.x, 1e-30);
    v_norm = clamp((a_value - u_levels.x) / span, 0.0, 1.0);
    // The plane and its vertices share the same float z. Interpolate the
    // unclipped field so moving a colour handle cannot move an isotherm.
    v_iso = a_position.z == u_isotherms.x
          ? (a_value - u_isotherms.y) * u_isotherms.z : 0.0;
    vec3 p = a_position;
    p.z = u_z_pivot + u_z_scale * (p.z - u_z_pivot) + u_relief * v_norm;
    gl_Position = u_mvp * vec4(p, 1.0);
    v_alpha = a_alpha;
    v_neutral = a_neutral;
}
"""

# ``v_neutral`` (0 normally, 1 for "no current" copper) blends the colormap
# colour toward a flat dim grey so copper that carries no current can be
# greyed out on demand without leaving the per-vertex colormap path. The
# grey matches the dead-end-stub overlay colour (0x60) so a solved dead-end
# island and a FEM-excluded stub read identically when the user toggles
# "Grey no current copper".
_FRAGMENT_SHADER_SRC = """
#version 330 core
in float v_iso;
in float v_norm;
in float v_alpha;
in float v_neutral;
uniform vec4 u_isotherms;
uniform float u_iso_width;
uniform sampler1D u_cmap;
// 0: every fragment (the normal scene pass). 1: opaque copper only (the
// marker layer's occluder depth). 2: see-through copper only, premultiplied
// (laid over the markers it sits above - see _render_marker_layer).
uniform int u_alpha_pass;
out vec4 frag_color;
const vec3 NO_CURRENT_GREY = vec3(0.376, 0.376, 0.376);
void main() {
    if (u_alpha_pass == 1 && v_alpha < 0.999) discard;
    if ((u_alpha_pass == 2 || u_alpha_pass == 3) && v_alpha >= 0.999) discard;
    vec4 c = texture(u_cmap, v_norm);
    vec3 rgb = mix(c.rgb, NO_CURRENT_GREY, clamp(v_neutral, 0.0, 1.0));
    if (u_isotherms.w > 0.0) {
        // Distance to the nearest interior level in screen pixels. Reduce
        // contrast when several lines would fall on the same pixel edge-on.
        float slope = length(vec2(dFdx(v_iso), dFdy(v_iso)));
        float nearest = clamp(floor(v_iso + 0.5), 1.0, u_isotherms.w);
        float dist = abs(v_iso - nearest) / max(slope, 1e-8);
        float ink = clamp(0.5 * (u_iso_width + 1.0) - dist, 0.0, 1.0);
        ink *= 1.0 - smoothstep(0.4, 1.0, slope * u_iso_width);
        // White disappears near the pale centre of a diverging map. Use
        // dark ink there and over other bright fills (ITU-R BT.601 luma).
        float luma = dot(rgb, vec3(0.299, 0.587, 0.114));
        if (slope > 0.0) {
            vec3 stroke = luma > 0.72 ? vec3(0.10, 0.15, 0.22) : vec3(1.0);
            rgb = mix(rgb, stroke, ink * (luma > 0.72 ? 0.32 : 106.0 / 255.0));
        }
    }
    frag_color = vec4(rgb, c.a * v_alpha);
    if (u_alpha_pass == 2) frag_color.rgb *= frag_color.a;
}
"""

# Flat-color line shader for the layer outlines. Vertex carries its own
# RGB so we can pack all layers' outlines into a single GL_LINES batch
# and draw them with one call.
_LINE_VERTEX_SHADER_SRC = """
#version 330 core
layout(location = 0) in vec3 a_position;
layout(location = 1) in vec3 a_color;
uniform mat4 u_mvp;
out vec3 v_color;
void main() {
    gl_Position = u_mvp * vec4(a_position, 1.0);
    v_color = a_color;
}
"""

_LINE_FRAGMENT_SHADER_SRC = """
#version 330 core
in vec3 v_color;
out vec4 frag_color;
void main() {
    frag_color = vec4(v_color, 1.0);
}
"""

# Flat-colour overlay shader - same MVP-only transform as the line shader
# but the per-vertex colour carries a fourth alpha channel so Board
# Features / per-layer all-copper rows can be drawn with partial
# transparency without affecting any of the other line-shader batches.
_OVERLAY_VERTEX_SHADER_SRC = """
#version 330 core
layout(location = 0) in vec3 a_position;
layout(location = 1) in vec4 a_color;
uniform mat4 u_mvp;
out vec4 v_color;
void main() {
    gl_Position = u_mvp * vec4(a_position, 1.0);
    v_color = a_color;
}
"""

_OVERLAY_FRAGMENT_SHADER_SRC = """
#version 330 core
in vec4 v_color;
out vec4 frag_color;
void main() {
    frag_color = v_color;
}
"""

# Per-layer copper shader. Each physical layer's all-copper geometry lives in
# its own vertex buffer of bare xy positions; the layer's z, colour and
# transparency are uniforms. Showing or hiding a layer is then just drawing or
# skipping its buffer, and recolouring / dimming / fading it changes two
# uniforms - nothing is rebuilt or re-uploaded.
_COPPER_VERTEX_SHADER_SRC = """
#version 330 core
layout(location = 0) in vec2 a_xy;
uniform mat4 u_mvp;
uniform float u_z;
void main() {
    gl_Position = u_mvp * vec4(a_xy, u_z, 1.0);
}
"""

_COPPER_FRAGMENT_SHADER_SRC = """
#version 330 core
uniform vec4 u_color;
out vec4 frag_color;
void main() {
    frag_color = u_color;
}
"""

# Thick-line shader for the layer / pad / stub outline batch. The vertex
# stage just MVP-transforms (same inputs as the flat line shader); the
# geometry stage widens each GL_LINES segment into a screen-space quad of
# constant pixel width. glLineWidth past 1.0 is rejected on Core profile
# drivers, so the width has to be real geometry - and doing it per-segment
# in clip space keeps it a constant pixel width at any zoom.
#
# Relief view: the outlines follow the lifted copper with the same mapping as
# the mesh vertex shader. a_relief = (value, weight): ``value`` is in the
# same (gl-scaled) space as the mesh values and ``weight`` is 1 for an
# outline of solved copper, 0 for one that must stay flat (stub copper).
# The pivot / scale squash of the ignoring-layers relief applies to every
# vertex (identity otherwise), so flat outlines still land on the base.
_THICK_LINE_VERTEX_SHADER_SRC = """
#version 330 core
layout(location = 0) in vec3 a_position;
layout(location = 1) in vec4 a_color;
layout(location = 2) in vec2 a_relief;
uniform mat4 u_mvp;
uniform vec2 u_levels;
uniform float u_relief;
uniform float u_z_pivot;
uniform float u_z_scale;
out vec4 v_color;
void main() {
    float span = max(u_levels.y - u_levels.x, 1e-30);
    float t = clamp((a_relief.x - u_levels.x) / span, 0.0, 1.0);
    vec3 p = a_position;
    p.z = u_z_pivot + u_z_scale * (p.z - u_z_pivot)
          + u_relief * t * a_relief.y;
    gl_Position = u_mvp * vec4(p, 1.0);
    v_color = a_color;
}
"""

_THICK_LINE_GEOMETRY_SHADER_SRC = """
#version 330 core
layout(lines) in;
layout(triangle_strip, max_vertices = 4) out;
in vec4 v_color[];
out vec4 g_color;
uniform vec2 u_viewport;   // render-target size in pixels
uniform float u_half_px;   // half the desired line width, in pixels
void main() {
    vec4 c0 = gl_in[0].gl_Position;
    vec4 c1 = gl_in[1].gl_Position;
    // Segment direction in pixel space, so the width is isotropic on
    // screen regardless of the viewport aspect ratio.
    vec2 n0 = c0.xy / c0.w;
    vec2 n1 = c1.xy / c1.w;
    vec2 dir = (n1 - n0) * u_viewport;
    float len = length(dir);
    if (len < 1e-6) return;          // zero-length segment: emit nothing
    dir /= len;
    // Perpendicular, half-width pixels, converted back to an NDC offset.
    vec2 off = vec2(-dir.y, dir.x) * u_half_px * 2.0 / u_viewport;
    // Apply as a clip-space shift (offset * w keeps it constant in NDC).
    vec4 e0 = vec4(off * c0.w, 0.0, 0.0);
    vec4 e1 = vec4(off * c1.w, 0.0, 0.0);
    gl_Position = c0 + e0; g_color = v_color[0]; EmitVertex();
    gl_Position = c0 - e0; g_color = v_color[0]; EmitVertex();
    gl_Position = c1 + e1; g_color = v_color[1]; EmitVertex();
    gl_Position = c1 - e1; g_color = v_color[1]; EmitVertex();
    EndPrimitive();
}
"""

_THICK_LINE_FRAGMENT_SHADER_SRC = """
#version 330 core
in vec4 g_color;
out vec4 frag_color;
void main() {
    frag_color = g_color;
}
"""

# Fullscreen-pass shader for the supersampling (SSAA) downsample. A single
# clip-space-covering triangle is generated from gl_VertexID alone - no VBO
# needed - and the fragment shader samples the resolved oversize colour
# buffer through hardware LINEAR filtering. At the fixed 2:1 ratio that
# averages each 2x2 source block, i.e. an exact box downsample.
_SS_BLIT_VERTEX_SHADER_SRC = """
#version 330 core
out vec2 v_uv;
void main() {
    vec2 p = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2));
    v_uv = p;
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""

_SS_BLIT_FRAGMENT_SHADER_SRC = """
#version 330 core
in vec2 v_uv;
uniform sampler2D u_tex;
out vec4 frag_color;
void main() {
    frag_color = texture(u_tex, v_uv);
}
"""


# Viewport background (clear) colour when editor mode is active - a light
# bluish tone so it's unmistakable which mode the user is in. Coder-tunable:
# any "#rrggbb" hex string. Viewer mode keeps the dark substrate below.
_EDITOR_BG_HEX = "#272735"

# Outline width (device px) of the yellow editor-mode selection box drawn
# around the selected component. Matches the selected source / sink
# marker's edge thickness (altium_viewer._EDITOR_MARKER_EDGE_W ×
# _EDITOR_MARKER_SELECT_SCALE) so the two selection cues read as one
# consistent style.
_EDITOR_SELECTION_BOX_PX = 2.0 #3.6

# Width (device px) of the layer / pad / stub outline overlay. glLineWidth
# past 1.0 raises GL_INVALID_VALUE on Core profile drivers, so the width
# is produced by the thick-line geometry shader, which expands each
# GL_LINES segment into a screen-space quad of this constant pixel width -
# uniform at every zoom (a world-space ribbon would turn finely
# tessellated copper outlines spiky). Coder-tunable.
_OUTLINE_WIDTH_PX = 2.0


_MARKER_DROP_CURSOR_CACHE: dict = {}


def _system_cursor_px() -> int:
    """Physical pixel size of the platform's pointer image, so a custom
    cursor matches the real arrow. Windows does NOT scale the pointer with
    display scaling (125 % still shows a 32 px arrow); only the
    Accessibility "pointer size" setting, stored as ``CursorBaseSize``,
    changes it. 32 elsewhere or when the lookup fails."""
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Control Panel\Cursors") as k:
                px = int(winreg.QueryValueEx(k, "CursorBaseSize")[0])
            if 16 <= px <= 256:
                return px
        except (OSError, ValueError):
            pass
    return 32


def _windows_arrow_image(px: int):
    """The live Windows arrow pointer as ``(QImage, hot_x, hot_y)`` at
    ``px`` physical pixels, or ``None`` off Windows / on any failure.
    Reading the real bitmap (rather than drawing a look-alike) keeps the
    badged cursor pixel-identical to the arrow it replaces, hotspot
    included, under whatever pointer scheme the user has chosen."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes as W

        from PySide6.QtGui import QImage

        class ICONINFO(ctypes.Structure):
            _fields_ = [("fIcon", W.BOOL), ("xHotspot", W.DWORD),
                        ("yHotspot", W.DWORD), ("hbmMask", W.HBITMAP),
                        ("hbmColor", W.HBITMAP)]

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", W.DWORD), ("biWidth", W.LONG),
                        ("biHeight", W.LONG), ("biPlanes", W.WORD),
                        ("biBitCount", W.WORD), ("biCompression", W.DWORD),
                        ("biSizeImage", W.DWORD), ("biXPelsPerMeter", W.LONG),
                        ("biYPelsPerMeter", W.LONG), ("biClrUsed", W.DWORD),
                        ("biClrImportant", W.DWORD)]

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        user32.LoadImageW.restype = W.HANDLE
        user32.LoadImageW.argtypes = [W.HINSTANCE, W.LPVOID, W.UINT,
                                      ctypes.c_int, ctypes.c_int, W.UINT]
        user32.GetIconInfo.argtypes = [W.HANDLE, ctypes.c_void_p]
        user32.GetDC.restype = W.HDC
        user32.GetDC.argtypes = [W.HWND]
        user32.ReleaseDC.argtypes = [W.HWND, W.HDC]
        gdi32.GetDIBits.argtypes = [W.HDC, W.HBITMAP, W.UINT, W.UINT,
                                    ctypes.c_void_p, ctypes.c_void_p, W.UINT]
        gdi32.DeleteObject.argtypes = [W.HGDIOBJ]

        OCR_NORMAL, IMAGE_CURSOR, LR_SHARED = 32512, 2, 0x8000
        hcur = user32.LoadImageW(None, ctypes.c_void_p(OCR_NORMAL),
                                 IMAGE_CURSOR, px, px, LR_SHARED)
        ii = ICONINFO()
        if not hcur or not user32.GetIconInfo(hcur, ctypes.byref(ii)):
            return None
        try:
            if not ii.hbmColor:
                return None  # monochrome scheme - use the drawn arrow
            hdr = BITMAPINFOHEADER()
            hdr.biSize = ctypes.sizeof(hdr)
            hdc = user32.GetDC(None)
            try:
                # First call fills in the bitmap's real width / height.
                if not gdi32.GetDIBits(hdc, ii.hbmColor, 0, 0, None,
                                       ctypes.byref(hdr), 0):
                    return None
                w, h = hdr.biWidth, abs(hdr.biHeight)
                hdr.biHeight = -h            # top-down rows
                hdr.biBitCount, hdr.biCompression = 32, 0
                buf = (ctypes.c_ubyte * (w * h * 4))()
                if gdi32.GetDIBits(hdc, ii.hbmColor, 0, h, buf,
                                   ctypes.byref(hdr), 0) != h:
                    return None
            finally:
                user32.ReleaseDC(None, hdc)
            if not any(buf[3::4]):
                return None  # colour cursor without alpha - rare; fall back
            # BGRA bytes == QImage.Format_ARGB32 on little-endian.
            img = QImage(bytes(buf), w, h, w * 4,
                         QImage.Format_ARGB32).copy()
            return img, int(ii.xHotspot), int(ii.yHotspot)
        finally:
            for hbm in (ii.hbmMask, ii.hbmColor):
                if hbm:
                    gdi32.DeleteObject(hbm)
    except Exception:
        return None


def grid_multiple(pitch: float, at_least: float) -> float:
    """FYTA: the smallest of 1, 5, 10, 50, 100 ... times *pitch* that is at
    least *at_least*, so a coarser grid drawn for the zoom still falls on
    the snap grid's points (and its every-5th line on whole steps)."""
    k, five = 1.0, True
    while pitch * k < at_least and k < 1e9:
        k *= 5.0 if five else 2.0
        five = not five
    return pitch * k


def _marker_drop_cursor(color: str, up: bool, dpr: float,
                        via: bool = False) -> QCursor:
    """Arrow cursor badged with a small filled role triangle (up for
    SOURCE, down for SINK) below-right of the tip, so an armed free-marker
    drop reads at the pointer. The badge sits clear of the hotspot so it
    never covers the copper being picked.

    On Windows the arrow is the system's own bitmap and hotspot (see
    :func:`_windows_arrow_image`), so switching cursors doesn't nudge the
    tip; elsewhere a look-alike is drawn with its tip on pixel (0, 0).

    Built at the platform pointer's *physical* size: Qt scales a cursor
    pixmap's logical size by the screen's ``dpr``, so the pixmap carries
    that ratio to cancel it out - otherwise it comes out ``dpr`` times
    larger than the arrow it stands in for."""
    px = _system_cursor_px()
    key = (color, up, round(dpr, 2), px, via)
    cur = _MARKER_DROP_CURSOR_CACHE.get(key)
    if cur is not None:
        return cur
    system = _windows_arrow_image(px)
    if system is not None:
        img, hot_x, hot_y = system
        pm = QPixmap.fromImage(img)
        px = pm.width()
    else:
        hot_x = hot_y = 0
        pm = QPixmap(px, px)
        pm.fill(Qt.transparent)
    pm.setDevicePixelRatio(dpr)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    # Drawn on a 32-unit grid (the standard pointer frame), scaled to fit.
    unit = px / dpr / 32.0
    p.scale(unit, unit)
    if system is None:
        # White-with-black-outline pointer; vertices on pixel centres so
        # the 1 px outline lands crisp, tip pixel at (0, 0).
        arrow = [QPointF(0.5, 0.5), QPointF(0.5, 16.5), QPointF(4.5, 12.5),
                 QPointF(7.5, 18.5), QPointF(9.5, 17.5), QPointF(6.5, 11.5),
                 QPointF(11.5, 11.5)]
        p.setPen(QPen(QColor("#000000"), 1.0))
        p.setBrush(QColor("#ffffff"))
        p.drawPolygon(QPolygonF(arrow))
    # Role badge, the same red / blue triangle as the viewport buttons -
    # or, for a What-If via punch, a via: a ring around a dark drill.
    if via:
        p.setPen(QPen(QColor("#101010"), 1.2))
        p.setBrush(QColor(color))
        p.drawEllipse(QPointF(18.5, 20.0), 6.0, 6.0)
        p.setBrush(QColor("#101010"))
        p.drawEllipse(QPointF(18.5, 20.0), 2.4, 2.4)
    else:
        if up:
            tri = [QPointF(18.5, 14), QPointF(25, 25), QPointF(12, 25)]
        else:
            tri = [QPointF(12, 14.5), QPointF(25, 14.5), QPointF(18.5, 25.5)]
        p.setPen(QPen(QColor("#101010"), 1.2))
        p.setBrush(QColor(color))
        p.drawPolygon(QPolygonF(tri))
    p.end()
    # Qt takes the hotspot in logical pixels and multiplies it by ``dpr``
    # on the way to the platform, so hand it the physical hotspot divided
    # back down.
    cur = QCursor(pm, round(hot_x / dpr), round(hot_y / dpr))
    _MARKER_DROP_CURSOR_CACHE[key] = cur
    return cur


_Vec3 = tuple[float, float, float]


def _v3_combine(base: _Vec3, *terms: tuple[float, _Vec3]) -> _Vec3:
    """``base + sum(k * v for k, v in terms)`` for 3-vectors."""
    x, y, z = base
    for k, v in terms:
        x += k * v[0]
        y += k * v[1]
        z += k * v[2]
    return x, y, z


def _v3_dot(a: _Vec3, b: _Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


@dataclass
class LegendRow:
    """One clickable row in the top-right legend chip.

    ``key`` is emitted via :attr:`GLMeshViewer.legendRowClicked` when the
    row is clicked; the host uses it to identify which marker group to
    toggle. ``glyph`` is the single-character symbol drawn in ``color``
    in the swatch column. ``hidden`` styles the row as "visibility off"
    - a diagonal slash drawn across the row, matching the off-state of
    the eye-icon toggle elsewhere in the UI.
    """
    key: str
    label: str
    glyph: str
    color: str
    hidden: bool = False
    #: FYTA: a marker symbol (:meth:`GLMeshViewer._draw_symbol`) drawn in
    #: ``color`` instead of the ``glyph`` text, for a shape with no
    #: one-colour character (the flame).
    symbol: str = ""


@dataclass
class MarkerGroup:
    """A batch of identically-styled markers - one per directive role.

    ``xs``/``ys`` are world-space (mm). ``color`` is the fill (HTML hex).
    ``symbol`` is one of ``"o"``, ``"s"``, ``"d"``, ``"star"``. ``size``
    is the diameter in pixels at any zoom level (pxMode-equivalent).
    ``zs`` is the optional per-marker world-z (mm, pre-exaggeration) -
    the z of the copper the marker sits on, as submitted to GL (so in 2D
    the selected layer's lifted z). It places the marker in 3D and, unless
    markers are set always on top, decides where copper drawn above hides
    it (2D and 3D). If None or omitted, every marker is treated as z=0
    for placement and the group is never hidden.

    ``occludable`` set False keeps the group above everything even when
    markers are not always on top (e.g. a jump-highlight ring).

    ``world_diameters_mm`` opts the marker into world-space sizing:
    when set, each marker's pixel diameter is
    ``max(world_diameters_mm[i] / mm_per_pixel, min_pixel_diameter)``,
    so the marker visually matches its physical footprint at zoom-in
    while staying visible (overlap is fine and intentional) at
    zoom-out. ``size`` is ignored in that mode.

    ``ring_colors`` adds a second, outer outline per marker in the given
    HTML colour - used to show the copper layer a source / sink / series
    marker sits on. It's one entry per marker (``None``/``""`` skips that
    marker's ring); the glyph is drawn ``ring_width`` px larger behind the
    normal marker so the layer colour reads as a band hugging its edge.
    """
    xs: np.ndarray
    ys: np.ndarray
    color: str
    symbol: str
    size: int
    edge_color: str = "#000000"
    edge_width: float = 0.8
    zs: np.ndarray | None = None
    world_diameters_mm: np.ndarray | None = None
    min_pixel_diameter: float = 0.0
    ring_colors: list[str | None] | None = None
    ring_width: float = 0.0
    # Per-marker slot override: when set, entry ``i`` is the marker's
    # ``(length_mm, width_mm, rotation_deg, rounded)`` capsule (a slotted
    # drill) - ``rounded`` picks an obround vs a square-cornered rectangle -
    # or ``None`` to fall back to the normal symbol. The short axis (width)
    # is still floored at ``min_pixel_diameter`` so a tiny slot stays visible.
    world_obrounds: (list[tuple[float, float, float, bool] | None]
                     | None) = None
    occludable: bool = True
    # Only additions such as punched vias need clipping in a swipe.
    swipe_side: str | None = None


# GL marker pass. Each marker is one instance of a screen-facing quad
# placed at its world point; the fragment shader shades the glyph from a
# signed distance field (px, negative inside) with the same layering the
# QPainter path used: layer-colour ring stroke, then the fill, then the
# edge stroke centred on the outline (then the target's centre dot).
#
# Instance row layout (float32, _MARKER_STRIDE wide):
#   0-2  world x, y, z (z = the marker's copper plane, pre-exaggeration)
#   3-4  shape-centre offset from the projected point (logical px, y down)
#   5    quad half-extent (logical px)    6  shape id    7  glyph radius r
#   8-11 fill rgba   12-15 edge rgba   16-19 ring rgba
#   20   edge half-width   21 ring width (0 = none)
#   22-24 rect / capsule half-length, half-width, angle (rad, y-down)
#   25   occludable (1 / 0)
_MARKER_STRIDE = 26
# (attribute location, component count, float offset)
_MARKER_ATTRIBS = (
    (0, 3, 0), (1, 2, 3), (2, 2, 5), (3, 1, 7), (4, 4, 8), (5, 4, 12),
    (6, 4, 16), (7, 2, 20), (8, 4, 22),
)
_MARKER_SHAPES = {
    "o": 0, "s": 1, "d": 2, "star": 3, "tri_up": 4, "tri_down": 5,
    "_rect": 6, "_capsule": 7, "bolt": 8, "target": 9, "flame": 10,
}
# Farthest the glyph reaches from its centre, in units of r (square
# corners; the bolt's top corners sit at (+/-0.5, -1)).
_MARKER_SHAPE_REACH = {1: 1.415, 8: 1.12, 10: 1.01}
# FYTA: a flame (the hottest point), normalised to +/-1 from the marker
# centre, y down: a rounded base, the main tongue up and a smaller one to
# its left. One list for the shader and the QPainter path.
_FLAME_PTS = (
    (0.12, -1.00), (0.40, -0.56), (0.63, -0.16), (0.72, 0.22),
    (0.66, 0.56), (0.46, 0.85), (0.20, 0.99), (0.00, 1.00),
    (-0.22, 0.98), (-0.50, 0.82), (-0.68, 0.52), (-0.72, 0.14),
    (-0.64, -0.26), (-0.50, -0.74), (-0.26, -0.20), (-0.08, -0.60),
)
_FLAME_GLSL = (f"const vec2 FLAME[{len(_FLAME_PTS)}] = vec2[{len(_FLAME_PTS)}]("
               + ", ".join(f"vec2({x:.2f}, {y:.2f})" for x, y in _FLAME_PTS) + ");")

_MARKER_VERTEX_SHADER_SRC = """
#version 330 core
layout(location = 0) in vec3 a_world;
layout(location = 1) in vec2 a_offset;
layout(location = 2) in vec2 a_extent_shape;   // half-extent, shape id
layout(location = 3) in float a_r;
layout(location = 4) in vec4 a_fill;
layout(location = 5) in vec4 a_edge;
layout(location = 6) in vec4 a_ring;
layout(location = 7) in vec2 a_widths;         // edge half-width, ring
layout(location = 8) in vec4 a_params;         // hl, hw, angle, occludable
uniform mat4 u_mvp;
uniform vec2 u_viewport;                       // logical px
out vec2 v_local;
flat out vec3 v_world;
flat out int v_shape;
flat out float v_r;
flat out vec4 v_fill;
flat out vec4 v_edge;
flat out vec4 v_ring;
flat out vec2 v_widths;
flat out vec4 v_params;
void main() {
    vec2 corner = vec2(float(gl_VertexID & 1),
                       float((gl_VertexID >> 1) & 1)) * 2.0 - 1.0;
    vec2 local = corner * a_extent_shape.x;
    vec4 c = u_mvp * vec4(a_world, 1.0);
    vec2 ndc = c.xy / c.w;
    vec2 pix = local + a_offset;
    ndc += vec2(pix.x, -pix.y) * 2.0 / u_viewport;
    gl_Position = vec4(ndc, 0.0, 1.0);
    v_local = local;
    v_world = a_world;
    v_shape = int(a_extent_shape.y + 0.5);
    v_r = a_r;
    v_fill = a_fill;
    v_edge = a_edge;
    v_ring = a_ring;
    v_widths = a_widths;
    v_params = a_params;
}
"""

_MARKER_FRAGMENT_SHADER_SRC = """
#version 330 core
in vec2 v_local;
flat in vec3 v_world;
flat in int v_shape;
flat in float v_r;
flat in vec4 v_fill;
flat in vec4 v_edge;
flat in vec4 v_ring;
flat in vec2 v_widths;
flat in vec4 v_params;
uniform mat4 u_mvp;
uniform mat4 u_inv_mvp;
uniform vec2 u_dev_viewport;   // device px of the target framebuffer
uniform float u_px;            // device px per logical px
uniform int u_occlude;
uniform int u_persp;
uniform float u_near;
uniform float u_far;
uniform float u_tol;
out vec4 frag_color;

const vec2 DIAMOND[4] = vec2[4](vec2(0.0, -1.0), vec2(1.0, 0.0),
                                vec2(0.0, 1.0), vec2(-1.0, 0.0));
const vec2 TRI_UP[3] = vec2[3](vec2(0.0, -1.0), vec2(0.866, 0.5),
                               vec2(-0.866, 0.5));
const vec2 TRI_DOWN[3] = vec2[3](vec2(0.0, 1.0), vec2(0.866, -0.5),
                                 vec2(-0.866, -0.5));
const vec2 BOLT[7] = vec2[7](vec2(-0.5, -1.0), vec2(-0.2, -0.2),
                             vec2(0.1, -0.2), vec2(0.5, -1.0),
                             vec2(0.2, 0.1), vec2(0.5, 0.1),
                             vec2(-0.2, 1.0));
__FLAME__

vec2 vtx(int shape, int i) {
    if (shape == 2) return DIAMOND[i];
    if (shape == 4) return TRI_UP[i];
    if (shape == 5) return TRI_DOWN[i];
    if (shape == 8) return BOLT[i];
    if (shape == 10) return FLAME[i];
    // 3: 5-pointed star, outer radius 1, inner 0.4, first point up.
    float a = -1.5707963 + float(i) * 0.6283185;
    float rad = (i % 2 == 0) ? 1.0 : 0.4;
    return vec2(cos(a), sin(a)) * rad;
}

int vcount(int shape) {
    if (shape == 2) return 4;
    if (shape == 3) return 10;
    if (shape == 8) return 7;
    if (shape == 10) return __FLAME_N__;
    return 3;
}

// Signed distance to a simple (possibly concave) polygon - Inigo Quilez.
float sd_polygon(int shape, vec2 p) {
    int n = vcount(shape);
    vec2 v0 = vtx(shape, 0);
    float d = dot(p - v0, p - v0);
    float s = 1.0;
    int j = n - 1;
    for (int i = 0; i < n; i++) {
        vec2 vi = vtx(shape, i);
        vec2 vj = vtx(shape, j);
        vec2 e = vj - vi;
        vec2 w = p - vi;
        vec2 b = w - e * clamp(dot(w, e) / dot(e, e), 0.0, 1.0);
        d = min(d, dot(b, b));
        bvec3 c = bvec3(p.y >= vi.y, p.y < vj.y, e.x * w.y > e.y * w.x);
        if (all(c) || all(not(c))) s = -s;
        j = i;
    }
    return s * sqrt(d);
}

float sd_box(vec2 p, vec2 b) {
    vec2 d = abs(p) - b;
    return length(max(d, 0.0)) + min(max(d.x, d.y), 0.0);
}

float glyph_sd(vec2 p) {
    if (v_shape == 0 || v_shape == 9) return length(p) - v_r;
    if (v_shape == 1) return sd_box(p, vec2(v_r));
    if (v_shape == 6 || v_shape == 7) {
        float ca = cos(v_params.z);
        float sa = sin(v_params.z);
        vec2 lp = vec2(ca * p.x + sa * p.y, -sa * p.x + ca * p.y);
        if (v_shape == 6) return sd_box(lp, v_params.xy);
        vec2 q = vec2(max(abs(lp.x) - (v_params.x - v_params.y), 0.0), lp.y);
        return length(q) - v_params.y;
    }
    return sd_polygon(v_shape, p / max(v_r, 1e-6)) * v_r;
}

// Coverage of the inside of a boundary at signed distance x (logical px),
// antialiased over one device pixel.
float cov(float x) {
    return clamp(0.5 - x * u_px, 0.0, 1.0);
}

vec4 over(vec4 dst, vec4 c, float a) {
    float sa = c.a * a;
    return vec4(c.rgb * sa + dst.rgb * (1.0 - sa), sa + dst.a * (1.0 - sa));
}

float marker_depth() {
    if (u_occlude == 0 || v_params.w < 0.5) return 0.0;
    vec3 p = v_world;
    // u_persp: 1 = perspective 3D, 2 = orthographic 3D, 0 = 2D.
    if (u_persp >= 1) {
        // Where this pixel's view ray meets the marker's copper plane, so
        // the whole glyph lies on that plane: its own layer can't cut it
        // at an oblique angle, copper above the plane still does.
        vec2 ndc = gl_FragCoord.xy / u_dev_viewport * 2.0 - 1.0;
        vec4 a = u_inv_mvp * vec4(ndc, -1.0, 1.0);
        vec4 b = u_inv_mvp * vec4(ndc, 1.0, 1.0);
        a /= a.w;
        b /= b.w;
        float dz = b.z - a.z;
        if (abs(dz) > 1e-9) {
            float t = (v_world.z - a.z) / dz;
            if (t >= 0.0 && t <= 1.0) p = mix(a.xyz, b.xyz, t);
        }
    }
    vec4 c = u_mvp * vec4(p, 1.0);
    float ndc_z;
    if (u_persp == 1) {
        float w = max(c.w - u_tol, u_near);
        ndc_z = (u_far + u_near) / (u_far - u_near)
                - 2.0 * u_far * u_near / ((u_far - u_near) * w);
    } else {
        ndc_z = c.z / c.w - u_tol;
    }
    return clamp(0.5 * ndc_z + 0.5, 0.0, 1.0);
}

void main() {
    float d = glyph_sd(v_local);
    float eh = v_widths.x;
    float ring_w = v_widths.y;
    vec4 col = vec4(0.0);
    if (ring_w > 0.0) col = over(col, v_ring, cov(abs(d) - ring_w));
    col = over(col, v_fill, cov(d));
    col = over(col, v_edge, cov(abs(d) - eh));
    if (v_shape == 9) col = over(col, v_edge, cov(length(v_local) - 0.35 * v_r));
    gl_FragDepth = marker_depth();
    if (col.a < 0.002) discard;
    frag_color = col;
}
""".replace("__FLAME__", _FLAME_GLSL).replace("__FLAME_N__", str(len(_FLAME_PTS)))


def _install_default_surface_format() -> None:
    """Request an OpenGL 3.3 Core context BEFORE the first QOpenGLWidget
    is constructed. Idempotent - call from the module that creates the
    widget once at application startup."""
    fmt = QSurfaceFormat()
    fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.CoreProfile)
    # 24-bit depth buffer is needed for the 3D-mode depth test; in 2D
    # mode we just leave depth-test off so it's effectively unused.
    fmt.setDepthBufferSize(24)
    fmt.setStencilBufferSize(0)
    # 4x MSAA. Copper is world-scaled filled triangles; zoomed far out a
    # thin trace shrinks below a pixel and a single-sample rasteriser only
    # keeps it where a triangle happens to cover the pixel centre - the
    # trace breaks up / partly vanishes. Multisampling tests 4 sub-samples
    # per pixel, so sub-pixel copper renders as a (coverage-weighted)
    # antialiased fragment instead of dropping out. QOpenGLWidget honours
    # this by allocating a multisample FBO and resolving on composition.
    fmt.setSamples(4)
    fmt.setSwapInterval(1)  # vsync on - smoother and easier on the GPU
    QSurfaceFormat.setDefaultFormat(fmt)


@dataclass
class CopperDraw:
    """One physical layer's all-copper geometry, as drawn this frame.

    ``key`` names a vertex buffer previously handed to
    :meth:`GLMeshViewer.set_copper_geometry`. ``passes`` is a list of
    ``(rgba, firsts, counts)``: each pass draws the vertex ranges
    ``firsts[i] .. firsts[i] + counts[i]`` in one flat colour (``firsts`` of
    ``None`` draws the whole buffer). ``under`` routes the layer to the
    depth-sorted pass drawn before the heatmap mesh (2D, opaque copper);
    otherwise it draws after the mesh.

    FYTA: ``depth`` (2D, after the mesh) also writes the layer's ``z`` to
    the depth buffer, so the outline pass, depth-tested, is hidden where
    it lies behind this copper.
    """
    key: object
    z: float
    under: bool
    passes: list = field(default_factory=list)
    depth: bool = False


def _segment_hits_rect(p0: tuple[float, float], p1: tuple[float, float],
                       r: QRectF) -> bool:
    """Whether the screen segment ``p0`` -> ``p1`` touches rectangle ``r``
    (Liang-Barsky clip)."""
    x0, y0 = p0
    dx, dy = p1[0] - x0, p1[1] - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - r.left()), (dx, r.right() - x0),
                 (-dy, y0 - r.top()), (dy, r.bottom() - y0)):
        if p == 0.0:
            if q < 0.0:
                return False
            continue
        t = q / p
        if p < 0.0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return False
    return True


def _place_label_rect(candidates: list[QRectF], placed: list[QRectF],
                      segments: list[tuple[tuple[float, float],
                                           tuple[float, float]]],
                      bounds: QRectF, gap: float = 4.0) -> QRectF:
    """Where to put a label box (screen px): the first of ``candidates``
    (preferred spots, best first), each also tried a row at a time below
    and above and a box-width aside, that - kept inside ``bounds`` - covers
    no label already ``placed`` and no line in ``segments``. When every spot
    collides, the first candidate (in bounds) wins."""

    def inside(r: QRectF) -> QRectF:
        dx = dy = 0.0
        if r.width() < bounds.width():
            dx = max(bounds.left() + 2.0 - r.left(),
                     min(0.0, bounds.right() - 2.0 - r.right()))
        if r.height() < bounds.height():
            dy = max(bounds.top() + 2.0 - r.top(),
                     min(0.0, bounds.bottom() - 2.0 - r.bottom()))
        return r.translated(dx, dy)

    def free(r: QRectF) -> bool:
        grown = r.adjusted(-gap, -gap, gap, gap)
        return (not any(grown.intersects(p) for p in placed)
                and not any(_segment_hits_rect(a, b, grown)
                            for a, b in segments))

    for rect in candidates:
        row, col = rect.height() + gap, rect.width() + gap
        for ox, oy in ((0, 0), (0, 1), (0, -1), (1, 0), (-1, 0), (0, 2),
                       (0, -2), (1, 1), (-1, 1), (1, -1), (-1, -1), (0, 3),
                       (0, -3)):
            r = inside(rect.translated(ox * col, oy * row))
            if free(r):
                return r
    return inside(candidates[0])


class GLMeshViewer(OffscreenGLWidget):
    """OpenGL-backed FEM mesh viewer with pan/zoom and overlays.

    FYTA: rendered off screen (:mod:`fypa.offscreen_gl`) rather than
    as a QOpenGLWidget, which would switch the whole main window to OpenGL
    composition and make every tab stretch and jump while it is resized."""

    viewChanged = Signal()
    # x_mm, y_mm, inside_widget - emitted on mouseMove (throttling is
    # the caller's responsibility; widget always emits per-event).
    mouseHoveredAt = Signal(float, float, bool)
    # x_mm, y_mm - emitted on a left-click WITHOUT meaningful drag (i.e.
    # press + release with the cursor moving < a few pixels). Useful for
    # "click empty space to clear a highlight" interactions.
    clicked = Signal(float, float)
    # Editor-mode free-marker drag. A left press that the registered
    # hit-test claims fires editorDragStarted; subsequent moves fire
    # editorDragMoved; the release fires editorDragReleased. All carry
    # the cursor's world-mm position. While a drag is active the widget
    # neither pans nor emits ``clicked``.
    editorDragStarted = Signal(float, float)
    editorDragMoved = Signal(float, float)
    editorDragReleased = Signal(float, float)
    # FYTA: a 3D editor handle dragged (the air region's walls), in widget
    # pixels: pressed on a handle (set_editor_handle_hit_test), moved, released.
    editorHandleDragStarted = Signal(float, float)
    editorHandleDragMoved = Signal(float, float)
    editorHandleDragReleased = Signal(float, float)
    # Editor-mode marquee (rubber-band) selection. A left drag that starts
    # on empty space - not on a draggable marker - sweeps a dashed box;
    # the release fires this with the box in world mm plus the modifier
    # keys held at press time, so the host can replace / extend / trim its
    # selection. 2D editor mode only, and never alongside ``clicked``
    # (past the drag threshold the click is already suppressed).
    #   x0_mm, y0_mm, x1_mm, y1_mm, additive, toggle
    editorMarqueeSelected = Signal(float, float, float, float, bool, bool)
    # FYTA: the editor-mode rubber band while it is dragged, in world mm,
    # press corner first, as the cursor gives it (not snapped).
    #   x0_mm, y0_mm, x1_mm, y1_mm
    editorMarqueeMoved = Signal(float, float, float, float)
    # The same rubber band in What-If punch mode (set_punch_mode): the box
    # in world mm, press corner first, and whether Shift was held at the
    # press (remove the punched vias in the box rather than add a grid).
    # x0_mm, y0_mm, x1_mm, y1_mm, shift
    punchBandSwept = Signal(float, float, float, float, bool)
    # Top-right legend chip row clicked. Carries the row's ``key`` as
    # supplied via :meth:`set_overlay_top_right_legend`. The host uses it
    # to toggle the corresponding marker category's visibility.
    legendRowClicked = Signal(str)

    # Maximum cursor movement (in screen pixels) between press and
    # release that still counts as a click rather than a drag. 4 px is
    # comfortable on both mice and trackpads.
    _CLICK_DRAG_THRESHOLD_PX: float = 4.0

    # --- Supersampling (SSAA) ---------------------------------------------
    # When supersampling is on, the whole scene is rendered to an offscreen
    # FBO at _SS_FACTOR x the widget's device resolution (with _SS_SAMPLES x
    # MSAA on top) and box-downsampled into the widget. A copper trace too
    # thin to survive the rasteriser at native resolution is rasterised
    # _SS_FACTOR x fatter in the oversized buffer, so it registers there,
    # and the downsample turns it into a faint averaged tint rather than
    # dropping it. _SS_FACTOR is pinned at 2: a 2:1 LINEAR downsample is an
    # exact 2x2 box filter, whereas other factors would need a custom
    # kernel. Effective sample count per native pixel is _SS_FACTOR**2 *
    # _SS_SAMPLES (16 here) vs 4 for the plain MSAA path.
    _SS_FACTOR: int = 2
    _SS_SAMPLES: int = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        # Frame reuse: the overlay buttons (Edit, What-If, the hover-
        # expanding Auto / Manual setup squares...) are children of this
        # widget, so every move / resize / repaint of one makes Qt repaint
        # the area under it - and QOpenGLWidget answers any paint with a
        # full paintGL. A button animation then re-rendered the whole
        # (supersampled) scene every frame and stuttered. PartialUpdate
        # keeps the framebuffer between frames, so paintGL can return
        # untouched when nothing in the scene asked for a redraw: every
        # scene change goes through update() (overridden below), resizeGL
        # or initializeGL, which set the flag.
        self._frame_dirty = True
        self.setUpdateBehavior(QOpenGLWidget.UpdateBehavior.PartialUpdate)

        # --- GPU resources, populated in initializeGL ---
        self._program: QOpenGLShaderProgram | None = None
        self._vao: QOpenGLVertexArrayObject | None = None
        self._pos_vbo: QOpenGLBuffer | None = None
        self._val_vbo: QOpenGLBuffer | None = None
        # Per-vertex alpha (editor-mode copper dimming). Optional - when no
        # alpha array is uploaded, attribute 2 is fed a constant 1.0 so the
        # mesh draws fully opaque exactly as before.
        self._alpha_vbo: QOpenGLBuffer | None = None
        # Per-vertex "neutral" mask (0/1). Optional - when no mask is
        # uploaded, attribute 3 is fed a constant 0.0 so no copper is greyed.
        # A 1.0 entry blends that vertex toward the no-current grey (used by
        # the "Grey no current copper" toggle for solved dead-end islands).
        self._neutral_vbo: QOpenGLBuffer | None = None
        self._ibo: QOpenGLBuffer | None = None
        self._cmap_tex: QOpenGLTexture | None = None
        self._u_mvp_loc: int = -1
        self._u_levels_loc: int = -1
        self._u_isotherms_loc = -1
        self._u_iso_width_loc = -1
        self._isotherms = (0.0, 0.0, 0.0, 0.0)
        self._u_cmap_loc: int = -1
        # Line / outline rendering (GL_LINES, flat per-vertex colour).
        self._line_program: QOpenGLShaderProgram | None = None
        self._line_vao: QOpenGLVertexArrayObject | None = None
        self._line_pos_vbo: QOpenGLBuffer | None = None
        self._line_col_vbo: QOpenGLBuffer | None = None
        # Per-vertex (value, weight) for the relief-view lift (attribute 2).
        self._line_relief_vbo: QOpenGLBuffer | None = None
        self._line_u_mvp_loc: int = -1
        # Thick-line program - the outline batch's geometry shader widens
        # each GL_LINES segment to a constant pixel width (the _line_vao /
        # VBOs above are reused; only the shader program differs).
        self._thick_line_program: QOpenGLShaderProgram | None = None
        self._thick_u_mvp_loc: int = -1
        self._thick_u_viewport_loc: int = -1
        self._thick_u_half_px_loc: int = -1
        # Via cylinder rendering (GL_TRIANGLES). Shares the line shader
        # (vec3 pos + vec3 colour, no LUT). Only drawn in 3D mode.
        self._cyl_vao: QOpenGLVertexArrayObject | None = None
        self._cyl_pos_vbo: QOpenGLBuffer | None = None
        self._cyl_col_vbo: QOpenGLBuffer | None = None
        # Current-arrow rendering (GL_LINES). Shares the line shader.
        # A separate batch so it doesn't collide with the layer-outline
        # batch - they're toggled independently from the side panel.
        self._arrow_vao: QOpenGLVertexArrayObject | None = None
        self._arrow_pos_vbo: QOpenGLBuffer | None = None
        self._arrow_col_vbo: QOpenGLBuffer | None = None
        # Via-current pole centre lines (GL_LINES, per-vertex colour).
        # Shares the line shader. A hairline down each relief pole so a
        # pole still reads when its barrel is sub-pixel (see set_pole_lines).
        self._pole_vao: QOpenGLVertexArrayObject | None = None
        self._pole_pos_vbo: QOpenGLBuffer | None = None
        self._pole_col_vbo: QOpenGLBuffer | None = None
        # Stub-copper rendering (GL_TRIANGLES). Shares the line shader.
        # These are flat-coloured polygons representing copper that was
        # excluded from the FEM (dead-end stubs) - drawn so the user can
        # still SEE the copper exists, even though no heatmap value is
        # computed for it. Drawn in both 2D and 3D modes.
        self._stub_vao: QOpenGLVertexArrayObject | None = None
        self._stub_pos_vbo: QOpenGLBuffer | None = None
        self._stub_col_vbo: QOpenGLBuffer | None = None
        # Series-bar rendering (GL_TRIANGLES). Shares the line shader.
        # Each RESISTOR/series directive contributes a gradient-filled
        # rectangle (two triangles) connecting its two terminal pin positions.
        self._sbar_vao: QOpenGLVertexArrayObject | None = None
        self._sbar_pos_vbo: QOpenGLBuffer | None = None
        self._sbar_col_vbo: QOpenGLBuffer | None = None
        # Board-outline rendering (GL_TRIANGLES). Shares the line shader.
        # The PCB's mechanical outline drawn as a thick ribbon of triangles
        # so it's bold and visible at any zoom (and uniformly thick across
        # drivers - glLineWidth past 1.0 is unreliable on Core profiles).
        self._bdrl_vao: QOpenGLVertexArrayObject | None = None
        self._bdrl_pos_vbo: QOpenGLBuffer | None = None
        self._bdrl_col_vbo: QOpenGLBuffer | None = None
        # Overlay-fill rendering (GL_TRIANGLES). Shares the line shader.
        # Flat-coloured polygons for the Board tab's Overlays control
        # when an overlay is set to solid (rather than wire-mesh) fill -
        # filled pads, vias and component bodies. Drawn on top of the
        # heatmap mesh in both 2D and 3D modes.
        self._ovl_vao: QOpenGLVertexArrayObject | None = None
        self._ovl_pos_vbo: QOpenGLBuffer | None = None
        self._ovl_col_vbo: QOpenGLBuffer | None = None
        # Dedicated RGBA overlay shader (vec3 pos + vec4 colour). Kept
        # separate from the shared line shader so Board Features / per-layer
        # all-copper rows can be drawn with per-vertex alpha without the
        # other line-shader batches (cylinders, board outline, stubs, arrows,
        # series bars) having to grow an alpha channel they don't need.
        self._overlay_program: QOpenGLShaderProgram | None = None
        self._overlay_u_mvp_loc: int = -1
        self._gl_initialized: bool = False

        # --- CPU-side cached mesh data (re-uploaded when changed) ---
        self._n_indices: int = 0
        self._n_vertices: int = 0
        self._swipe_runs: int | None = None
        self._swipe_fraction = 0.5
        # Index-buffer runs to draw (see set_mesh_draw_ranges); None = all.
        self._mesh_ranges: tuple[list[int], list[int]] | None = None
        # FYTA: per run of _mesh_ranges, whether it writes depth in 2D
        # (see set_mesh_draw_ranges); None = every run does.
        self._mesh_range_depth: list[bool] | None = None
        self._pending_positions: np.ndarray | None = None
        self._pending_indices: np.ndarray | None = None
        self._pending_values: np.ndarray | None = None
        self._pending_cmap: np.ndarray | None = None
        # Per-vertex alpha batch - None means "draw fully opaque". When set,
        # its length matches the vertex count and _draw_mesh enables
        # blending so dimmed copper (alpha < 1) shows the background through.
        self._pending_alpha: np.ndarray | None = None
        self._n_alpha: int = 0
        self._pending_neutral: np.ndarray | None = None
        self._n_neutral: int = 0
        # Outline batch - the layer / pad / stub outlines. Packed (N, 3)
        # positions + (N, 3) colours, vertices in pairs (GL_LINES), so
        # N == 2 * num_segments. The thick-line geometry shader widens
        # each segment at draw time (see _draw_lines).
        self._n_line_vertices: int = 0
        self._swipe_line_split: int | None = None
        self._pending_line_positions: np.ndarray | None = None
        self._pending_line_colors: np.ndarray | None = None
        # Relief (value, weight) per outline vertex; only used while it
        # matches _n_line_vertices, else attribute 2 is fed (0, 0) = flat.
        self._n_line_relief: int = 0
        self._pending_line_relief: np.ndarray | None = None
        # Via cylinder triangles batch (GL_TRIANGLES). Vertex triples
        # (every 3 = 1 triangle). Drawn in 3D mode only.
        self._n_cyl_vertices: int = 0
        self._pending_cyl_positions: np.ndarray | None = None
        self._pending_cyl_colors: np.ndarray | None = None
        # Current-arrow batch (GL_LINES). Vertex pairs (every 2 = 1
        # segment). One arrow contributes 3 segments (shaft + two head
        # wings) = 6 vertices.
        self._n_arrow_vertices: int = 0
        self._pending_arrow_positions: np.ndarray | None = None
        self._pending_arrow_colors: np.ndarray | None = None
        # Pole centre-line batch (GL_LINES). Vertex pairs, one per pole.
        self._n_pole_vertices: int = 0
        self._pending_pole_positions: np.ndarray | None = None
        self._pending_pole_colors: np.ndarray | None = None
        # Stub-copper batch (GL_TRIANGLES). Vertex triples; flat-coloured
        # polygons of copper that the FEM stub filter dropped.
        self._n_stub_vertices: int = 0
        self._pending_stub_positions: np.ndarray | None = None
        self._pending_stub_colors: np.ndarray | None = None
        # Series-bar batch (GL_TRIANGLES). Two triangles per RESISTOR
        # directive; vertices carry heatmap gradient colors. The first
        # ``_n_sbar_under_vertices`` vertices are drawn BEFORE the heatmap
        # mesh so bottom-side components sit visually beneath the bottom
        # copper in 2D mode; the rest are drawn after (on top).
        self._n_sbar_vertices: int = 0
        self._n_sbar_under_vertices: int = 0
        self._pending_sbar_positions: np.ndarray | None = None
        self._pending_sbar_colors: np.ndarray | None = None
        # Board-outline batch (GL_TRIANGLES). Pre-triangulated ribbon of
        # the PCB's mechanical outline; flat-coloured vertices.
        self._n_bdrl_vertices: int = 0
        self._pending_bdrl_positions: np.ndarray | None = None
        self._pending_bdrl_colors: np.ndarray | None = None
        # Overlay-fill batch (GL_TRIANGLES). Vertex triples; flat-coloured
        # solid-fill polygons for the Overlays control. The leading
        # ``_n_ovl_under_vertices`` are drawn BEFORE the heatmap mesh (2D
        # mode - bottom-side board features behind the bottom copper); the
        # rest after, on top.
        self._n_ovl_vertices: int = 0
        self._n_ovl_under_vertices: int = 0
        # FYTA: the trailing ``_n_ovl_veil_vertices`` are a veil - drawn last,
        # blended, without writing depth, so they never hide what is behind
        # them (the air region's faint faces).
        self._n_ovl_veil_vertices: int = 0
        # FYTA: a box (world mm, (lo, hi)) the 3D depth range must hold besides
        # the board: the air region. None when there is none.
        self._scene_extra_box: tuple[tuple[float, float, float],
                                     tuple[float, float, float]] | None = None
        self._pending_ovl_positions: np.ndarray | None = None
        self._pending_ovl_colors: np.ndarray | None = None
        # Per-layer all-copper buffers (see CopperDraw). ``_copper_bufs`` maps
        # a geometry key to ``{"vbo", "n", "version", "pending"}``; the draw
        # list says which of them are on screen this frame and how.
        self._copper_program: QOpenGLShaderProgram | None = None
        self._copper_vao: QOpenGLVertexArrayObject | None = None
        self._copper_u_mvp_loc: int = -1
        self._copper_u_z_loc: int = -1
        self._copper_u_color_loc: int = -1
        self._copper_bufs: dict = {}
        self._copper_trash: list = []
        self._copper_draws: list[CopperDraw] = []
        # FYTA: the lit pass (the realistic board), drawn first.
        from fypa.viewer.lit_surface import LitSurfacePass
        self._lit = LitSurfacePass()

        # Wireframe overlay over the main heatmap mesh. Off by default;
        # toggled by :meth:`set_show_mesh_edges`. When on, paintGL redraws
        # the mesh's triangles as line segments using the line shader with
        # a constant attribute colour, on top of the filled heatmap.
        self._show_mesh_edges: bool = False
        # FYTA: model z the wireframe is raised by (set_mesh_edges_lift), to
        # sit on copper drawn lifted off its layer's board.
        self._mesh_edges_lift: float = 0.0

        # Supersampling (SSAA). Off until the host calls
        # :meth:`set_supersampling`. The two offscreen FBOs and the
        # downsample shader program are created lazily in the GL thread
        # (initializeGL / paintGL, where the context is current) and the
        # FBOs are rebuilt whenever the widget size or device-pixel ratio
        # changes.
        self._supersample: bool = False
        self._ss_blit_program: QOpenGLShaderProgram | None = None
        self._ss_blit_u_tex_loc: int = -1
        self._ss_blit_vao: QOpenGLVertexArrayObject | None = None
        self.draw_backdrop: Callable[[], None] | None = None
        self.draw_callouts: Callable[[QPainter], None] | None = None
        self._ss_ms_fbo: QOpenGLFramebufferObject | None = None
        self._ss_resolve_fbo: QOpenGLFramebufferObject | None = None
        self._ss_fbo_size: tuple[int, int] = (0, 0)
        # Marker layer (see _render_marker_layer): markers drawn offscreen
        # with the see-through copper above them laid over, then composited.
        # Only used while some copper is see-through; native resolution.
        self._mk_ms_fbo: QOpenGLFramebufferObject | None = None
        self._mk_resolve_fbo: QOpenGLFramebufferObject | None = None
        self._mk_fbo_size: tuple[int, int] = (0, 0)
        self._mk_layer_ready: bool = False
        self._mk_inst: np.ndarray | None = None
        self._mesh_alpha_partial: bool = False
        # Set while _render_scene fills the marker layer's occluder depth:
        # see-through copper is left out, so it can't hide a marker.
        self._opaque_depth_only: bool = False

        # --- Data extents ---
        self._data_bounds: tuple[float, float, float, float] | None = None
        # Optional board-outline (or host) bounds for NavLib Fit + 3D reframe.
        self._navlib_frame_bounds: tuple[float, float, float, float] | None = None
        # Max per-vertex z (in un-exaggerated mm) of the uploaded mesh.
        # Used by the 3D wheel/middle-drag zoom to enforce a hard stop
        # just above the copper top and to keep the apparent zoom step
        # constant as the camera approaches the board.
        self._data_z_max: float = 0.0
        # In FYPA the stack extends down from zero, even in Copper mode
        # where there may be no heatmap mesh to supply its extent.
        self._board_bottom_z = 0.0

        # --- View mode ---
        # "2d" = orthographic, looking squarely at either face.
        # "3d" = perspective view of the stacked layers (z carried in the
        # vertex positions). Toggled by :meth:`set_view_mode`.
        self._view_mode: str = "2d"

        # --- 2D view state (orthographic; "mm per logical pixel") ---
        self._view_center_x: float = 0.0
        self._view_center_y: float = 0.0
        self._mm_per_pixel: float = 1.0
        self._levels: tuple[float, float] = (0.0, 1.0)

        # --- 3D camera (orbital around a target point in world mm) ---
        # Yaw rotates around world +Z (vertical); pitch around the
        # camera's right axis. Distance is camera-to-target in mm.
        # ``_cam_target`` defaults to the centre of the data when
        # ``fit_to_data`` runs.
        self._cam_target: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._cam_yaw_deg: float = self._CAM_DEFAULT_YAW_DEG
        self._cam_pitch_deg: float = self._CAM_DEFAULT_PITCH_DEG  # 0 = side view, 90 = top
        self._cam_distance: float = 1.0    # mm
        # 3D projection: "perspective" or "orthographic". The orthographic
        # view shows the same height at the target as the perspective
        # one (distance * tan(fov / 2)), so zoom, pan and the switch
        # between the two keep working off ``_cam_distance``.
        self._cam_projection: str = "perspective"
        # Vertical exaggeration applied ONLY in 3D mode so layer
        # separation is visually distinguishable on a 1-2 mm thick
        # stackup vs a 200+ mm wide board.
        self._vertical_exaggeration: float = 10.0
        # Relief view: full-scale height (world mm, as displayed - i.e.
        # independent of the layer-spacing exaggeration) that the copper
        # mesh is lifted by at the top of the colour scale. 0 = flat.
        # Only applied in 3D mode; see :meth:`relief_z_span`.
        self._relief_height_mm: float = 0.0
        self._u_relief_loc: int = -1
        # "Ignoring layers" relief variant: layer planes collapse onto
        # ``_relief_pivot_z`` (pre-exaggeration z of the top copper layer);
        # ``_relief_stack_depth`` is the top-to-bottom layer z distance, used
        # to size the stack-order tie-break. See :meth:`relief_layer_z`.
        self._relief_ignore_layers: bool = False
        self._relief_pivot_z: float = 0.0
        self._relief_stack_depth: float = 0.0
        # Relief axis: a vertical ruler beside the copper in the
        # ignoring-layers relief (see set_relief_axis). ``_relief_axis`` is
        # ``(ticks, unit, bounds)`` or None; ``_relief_axis_on`` is the
        # user's show / hide choice.
        self._relief_axis_on: bool = False
        self._relief_axis: tuple | None = None
        self._u_z_pivot_loc: int = -1
        self._u_z_scale_loc: int = -1
        # Perspective field-of-view (vertical), in degrees.
        self._cam_fov_deg: float = 35.0

        # --- Mouse interaction state ---
        # Left-button press: pan in 2D, click (without drag) in either mode.
        self._press_origin: QPointF | None = None
        self._press_center: tuple[float, float] = (0.0, 0.0)
        self._is_panning: bool = False
        # Right-button press: pan (both modes) / rotate (3D + Shift) -
        # snapshots the view state at press time so dx/dy are cumulative
        # from the press point rather than incremental.
        self._right_press_origin: QPointF | None = None
        self._right_press_center: tuple[float, float] = (0.0, 0.0)
        self._right_press_mpp: float = 1.0
        self._right_press_target: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._right_press_yaw: float = 0.0
        self._right_press_pitch: float = 0.0
        self._right_press_shift: bool = False
        self._right_is_dragging: bool = False
        # 3D: the board point under the press cursor - orbit pivots on it.
        self._right_press_pivot: tuple[float, float, float] = (0.0, 0.0, 0.0)
        # Middle-button press: drag up = zoom in, drag down = zoom out,
        # about the point under the press cursor (2D: scales mm/pixel;
        # 3D: moves the camera toward / away from the board point there).
        self._middle_press_origin: QPointF | None = None
        self._middle_press_world: tuple[float, float] = (0.0, 0.0)
        self._middle_press_mpp: float = 1.0
        self._middle_press_distance: float = 1.0
        self._middle_press_target: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._middle_press_pivot: tuple[float, float, float] = (0.0, 0.0, 0.0)
        # Last hover position in widget-logical pixels - kept so the host
        # can re-unproject the cursor against an arbitrary z-plane (used
        # by the 3D-mode probe to pick the layer under the cursor without
        # round-tripping through ``screen_to_world``'s 2D-only path).
        self._last_hover_pixel: tuple[float, float] = (0.0, 0.0)

        # --- Overlay state (drawn via QPainter on top of GL) ---
        self._overlay_top_left_html: str = ""
        self._overlay_top_right_html: str = ""
        # Structured top-right legend (rows with per-row click handling /
        # hidden-state slash). When non-empty, replaces the plain-HTML
        # top-right chip. Filled by :meth:`set_overlay_top_right_legend`.
        self._overlay_top_right_legend: list[LegendRow] = []
        # Extra horizontal inset (px) for the top-right chip so the host
        # can push the legend left when a floating side panel overlays
        # the right edge. Set via :meth:`set_legend_right_inset`.
        self._legend_right_inset: float = 0.0
        # FYTA: draw the top-left chip in the bottom-right corner instead
        # (the editor buttons keep the top-left corner, the legend the top
        # right).
        self._overlay_text_right: bool = False
        # Hit-test rects for the structured legend, rebuilt each paint by
        # :meth:`_draw_legend_chip`. Each entry: (widget-pixel rect, key).
        self._legend_row_rects: list[tuple[QRectF, str]] = []
        # Set when a left press lands on a legend row - the matching
        # release is then swallowed so the host's empty-space ``clicked``
        # handler doesn't also fire (which would e.g. clear the Vias-tab
        # jump highlight as a side effect of toggling a legend row).
        self._legend_press_consumed: bool = False
        self._markers: list[MarkerGroup] = []
        self._swipe_markers: list[MarkerGroup] = []
        self._swipe_reference_markers: list[MarkerGroup] = []
        # Markers always on top (Settings > Display options). When False,
        # the GL marker pass depth-tests each glyph pixel against the scene,
        # so copper drawn above a marker's layer hides the part it covers.
        self._markers_always_on_top: bool = False
        # GL marker pass (see _MARKER_VERTEX_SHADER_SRC); built in
        # initializeGL. ``None`` (link failure) falls back to the QPainter
        # glyphs, always on top.
        self._marker_program: QOpenGLShaderProgram | None = None
        self._marker_vao: QOpenGLVertexArrayObject | None = None
        self._marker_vbo: QOpenGLBuffer | None = None
        # Overlay text labels (reference designators for the Overlays
        # control). Each entry: ``{"x", "y", "z", "text", "color",
        # "height_mm", "rotation_deg"}``. Drawn by the QPainter overlay
        # pass, projected through :meth:`world_to_screen`.
        self._overlay_labels: list[dict] = []
        # Measurement-line endpoints in world mm: (x0, y0, x1, y1) or
        # ``None`` when no measurement is active. Drawn by the QPainter
        # overlay pass as a thin white line on top of everything else.
        self._measurement_line: tuple[float, float, float, float] | None = None
        # The held line is a current cut in the making (Shift+Ctrl): drawn
        # yellow, not the measure's white.
        self._measurement_cut = False
        # Current cuts (host's Shift+Ctrl tool): see set_current_cuts.
        self._current_cuts: list[dict] | None = None
        # View > Board origin: draw a fixed-size circle-and-cross glyph at
        # world (0 mm, 0 mm) - the board's user origin, since every
        # coordinate is already relative to it.
        self._show_board_origin: bool = False
        # FYTA: editor mode's snap step (mm), or None. Set, the editor grid's
        # lines fall on its multiples (see _draw_editor_grid).
        self.editor_snap_mm: float | None = None
        # FYTA: View > Scale bar - a round length (1, 2 or 5 x 10^n, see
        # fypa.viewer.scale_bar) in a chip at the bottom centre, 2D only
        # (a tilted or perspective view has no one scale). Imperial picks
        # mil / in. ``_bottom_left_inset`` is how far the host's own widget
        # in the bottom-left corner (the colour scale) reaches, so the bar
        # keeps clear of it.
        self._show_scale_bar: bool = True
        self._scale_bar_imperial: bool = False
        self._bottom_left_inset: float = 0.0

        # --- Background (clear) colour - dark theme to match the rest ---
        self._bg_r = 0x1f / 255.0
        self._bg_g = 0x1f / 255.0
        self._bg_b = 0x1f / 255.0

        # --- Editor mode ---
        # Viewer mode (default) uses the dark substrate above; editor mode
        # swaps in a bluish background + a faint world-mm grid so it is
        # unmistakable which mode the user is in. ``paintGL`` picks the
        # clear colour each frame from ``_editor_mode``.
        self._editor_mode: bool = False
        # World-space (x0, y0, x1, y1) bboxes of the selected editor-mode
        # component(s), each drawn as a yellow selection box. Empty when
        # nothing (or nothing component-shaped) is selected - a single
        # click puts one box here, a marquee one per enclosed component.
        self._editor_selection_bboxes: list[
            tuple[float, float, float, float]] = []
        # Live marquee rectangle in *widget pixels* while a rubber-band
        # drag is in flight, else ``None``. Kept in pixels rather than
        # world mm so the band tracks the cursor exactly even though a
        # marquee drag never pans the view.
        self._marquee_px: tuple[float, float, float, float] | None = None
        # Modifiers held when the marquee drag began: (additive, toggle).
        self._marquee_mods: tuple[bool, bool] = (False, False)
        # What-If via punching (see set_punch_mode).
        self._punch_mode = False
        # What-If punched vias can be dragged (see set_punch_drag_enabled).
        self._punch_drag_enabled = False
        # World-mm closed rings outlining a click-selected copper primitive
        # (viewer mode). Drawn as a dashed yellow polygon over the copper.
        # ``None`` when nothing is selected. A track / arc gets one ring; a
        # region-with-holes gets the outer ring plus one ring per hole.
        self._primitive_selection_rings: list[
            list[tuple[float, float]]] | None = None
        # The same rings flattened to one (N, 2) array plus each ring's start
        # index, so the draw projects every point in one numpy pass.
        self._primitive_selection_xy: np.ndarray | None = None
        self._primitive_selection_starts: np.ndarray | None = None
        # Red dashed rings around copper that failed FEM meshing - set by the
        # host when a solve aborts on invalid geometry.
        self._mesh_failure_rings: list[
            list[tuple[float, float]]] | None = None
        # Unsolved SERIES links (see set_pending_links); None when none.
        self._pending_links: list[dict] | None = None
        # SERIES pad-to-pad links (see set_series_links); None when none.
        self._series_links: list[tuple] | None = None
        # Copper ROI suggestions drawn over the heatmap (see
        # set_roi_highlights); None when the mode is off.
        self._roi_highlights: list[dict] | None = None
        # Free-marker drag: the host registers a pure hit-test callback
        # (``world_x, world_y -> bool``); a left press over a marker is
        # claimed as a drag gesture instead of a pan / click, and the
        # editorDrag* signals report it back so the host can move the
        # marker (constrained to copper) without rebuilding the mesh.
        self._editor_drag_hit_test = None
        self._editor_drag_active: bool = False
        # FYTA: 3D editor handles - a ``(x_px, y_px) -> bool`` hit test and
        # whether one is being dragged.
        self._editor_handle_hit_test = None
        self._editor_handle_drag: bool = False
        self._editor_cursor_state: str = "default"
        # Armed free-marker drop - ``(role, colour)`` while the host's
        # SOURCE / SINK button (or S / L hotkey) waits for a copper click,
        # else ``None``. Swaps the idle cursor for an arrow badged with the
        # role's triangle so the armed state is visible at the pointer.
        self._armed_marker: tuple[str, str] | None = None
        # FYTA's snap grid (set_snap_grid): its pitch in mm while its lines
        # are drawn over the board (None: not drawn); the host's callable
        # snapping the rubber band's corners (set_marquee_snap); the text
        # and snapped point beside the cursor (set_cursor_readout), hidden
        # while the cursor is outside the view.
        self._snap_pitch_mm: float | None = None
        self._marquee_snap = None
        self._cursor_readout: tuple[str, tuple[float, float] | None] | None = None
        self._cursor_inside: bool = True
        self._bg_normal = (self._bg_r, self._bg_g, self._bg_b)
        # Editor-mode clear colour, from the coder-tunable _EDITOR_BG_HEX.
        self._bg_editor = QColor(_EDITOR_BG_HEX).getRgbF()[:3]

        # --- 3D camera animation state ---
        # Used by :meth:`reset_3d_view` to interpolate yaw / pitch /
        # target / distance from the current camera to the reset pose
        # over ~0.5 s instead of snapping. ``_view_anim`` is the active
        # from/to snapshot dict, or ``None`` when nothing is animating.
        self._view_anim: dict | None = None
        self._view_anim_timer: QTimer | None = None
        self._view_anim_elapsed: QElapsedTimer | None = None

    # ------------------------------------------------------------------
    # Public data interface
    # ------------------------------------------------------------------

    def set_mesh(self, xs: np.ndarray, ys: np.ndarray,
                 tris: np.ndarray,
                 data_bounds: tuple[float, float, float, float] | None = None,
                 zs: np.ndarray | None = None,
                 ) -> None:
        """Upload a new triangulated mesh to the GPU.

        ``xs``/``ys`` are 1-D float arrays of vertex coordinates (mm).
        ``zs`` is an optional 1-D float array of per-vertex z (defaults
        to zeros for the 2D case). ``tris`` is an (M, 3) int array of
        vertex indices. ``data_bounds`` is the (xmin, xmax, ymin, ymax)
        rectangle used for ``fit_to_data``.
        """
        positions = np.empty((xs.size, 3), dtype=np.float32)
        positions[:, 0] = xs
        positions[:, 1] = ys
        if zs is not None:
            positions[:, 2] = zs
            self._data_z_max = float(np.max(zs)) if zs.size else 0.0
        else:
            positions[:, 2] = 0.0
            self._data_z_max = 0.0
        indices = np.asarray(tris, dtype=np.uint32).ravel()
        self._pending_positions = positions
        self._pending_indices = indices
        self._n_vertices = positions.shape[0]
        self._n_indices = indices.size
        # A new mesh draws whole until the host narrows it again.
        self._swipe_runs = None
        self._mesh_ranges = None
        self._mesh_range_depth = None
        # A new mesh invalidates any per-vertex alpha (vertex count and
        # ordering changed); the host re-pushes it via set_vertex_alpha.
        self._pending_alpha = None
        self._n_alpha = 0
        # Same for the per-vertex neutral mask - re-pushed via
        # set_vertex_neutral after each set_mesh.
        self._pending_neutral = None
        self._n_neutral = 0
        if data_bounds is not None:
            self._data_bounds = (float(data_bounds[0]), float(data_bounds[1]),
                                  float(data_bounds[2]), float(data_bounds[3]))
        else:
            self._data_bounds = (float(xs.min()), float(xs.max()),
                                  float(ys.min()), float(ys.max()))
        # Initial value array of zeros until set_values is called; lets
        # the mesh render in the lowest colormap entry rather than crash.
        self._pending_values = np.zeros(self._n_vertices, dtype=np.float32)
        self.update()

    def set_mesh_draw_ranges(self, firsts, counts, depth_write=None) -> None:
        """Draw only these runs of the uploaded mesh's index buffer.

        ``firsts`` / ``counts`` are in indices (three per triangle). The
        host uploads every layer of the visible rails once and then shows or
        hides a layer by leaving its run in or out of this list, so a layer
        toggle moves no vertex data. ``None`` for ``firsts`` draws the whole
        buffer; empty arrays draw nothing while keeping the mesh uploaded.

        FYTA: ``depth_write`` (one bool per run) lets a run draw in 2D
        without writing its depth, so a see-through layer's surface does not
        hide the outlines drawn behind it later; ``None``: every run writes.
        """
        self._swipe_runs = None
        if firsts is None:
            self._mesh_ranges = None
            self._mesh_range_depth = None
        else:
            self._mesh_ranges = (
                [int(f) for f in np.asarray(firsts).ravel()],
                [int(c) for c in np.asarray(counts).ravel()],
            )
            self._mesh_range_depth = (
                None if depth_write is None
                else [bool(w) for w in np.asarray(depth_write).ravel()])
        self.update()

    def set_mesh_extent(self, data_bounds, z_max: float) -> None:
        """The xy bounds and top z of the part of the mesh being drawn -
        what fit-to-data and the 3D framing work from."""
        if data_bounds is None:
            self._data_bounds = None
        else:
            self._data_bounds = (float(data_bounds[0]), float(data_bounds[1]),
                                 float(data_bounds[2]), float(data_bounds[3]))
        self._data_z_max = float(z_max)

    def _mesh_has_visible(self) -> bool:
        if self._n_indices <= 0:
            return False
        return self._mesh_ranges is None or bool(self._mesh_ranges[0])

    def set_swipe_position(self, fraction: float) -> None:
        """Dragging only changes the clipping boundary of already uploaded runs."""
        self._swipe_fraction = min(1.0, max(0.0, fraction))
        self.update()

    def set_swipe_runs(self, left: int, fraction: float) -> None:
        self._swipe_runs = left
        self.set_swipe_position(fraction)

    def _swipe_passes(self, split: int, total: int, draw, start: int = 0) -> None:
        # The active viewport includes both display scaling and any supersampling.
        # paintGL starts with scissoring off. Leave it off for the common overlays.
        x, y, w, h = map(int, GL.glGetIntegerv(GL.GL_VIEWPORT))
        cut = round(w * self._swipe_fraction)
        GL.glEnable(GL.GL_SCISSOR_TEST)
        try:
            if cut and split > start:
                GL.glScissor(x, y, cut, h)
                draw(start, split)
            if cut < w and split < total:
                GL.glScissor(x + cut, y, w - cut, h)
                draw(split, total)
        finally:
            GL.glDisable(GL.GL_SCISSOR_TEST)

    def _draw_mesh_elements(self, *, per_run_depth: bool = False) -> None:
        """Issue the indexed draw for the mesh (the index buffer is bound):
        the whole buffer, or just the runs the host left visible.
        *per_run_depth* applies the runs' own depth writes (2D, the main
        pass); the depth mask is left on after."""
        if self._mesh_ranges is None:
            GL.glDrawElements(GL.GL_TRIANGLES, self._n_indices,
                              GL.GL_UNSIGNED_INT, None)
            return
        n = self._n_indices
        writes = self._mesh_range_depth if per_run_depth else None
        firsts, counts = self._mesh_ranges

        def draw(start: int, end: int) -> None:
            runs = range(start, end)
            if self._view_mode == "3d" and self.from_bottom:
                runs = runs[::-1]
            for j in runs:
                first, count = firsts[j], counts[j]
                if first < 0 or count <= 0 or first + count > n:
                    continue
                if writes is not None:
                    GL.glDepthMask(GL.GL_TRUE if j >= len(writes) or writes[j]
                                   else GL.GL_FALSE)
                GL.glDrawElements(GL.GL_TRIANGLES, count, GL.GL_UNSIGNED_INT,
                                  ctypes.c_void_p(first * 4))
        try:
            if self._swipe_runs is None:
                draw(0, len(firsts))
            else:
                self._swipe_passes(self._swipe_runs, len(firsts), draw)
        finally:
            if writes is not None:
                GL.glDepthMask(GL.GL_TRUE)

    @property
    def from_bottom(self) -> bool:
        """The orbit camera keeps the viewing side even while in 2D."""
        return self._cam_pitch_deg < 0.0

    @property
    def _x_direction(self) -> int:
        return -1 if self.from_bottom else 1

    def flip_board(self) -> None:
        """Look from the opposite face, keeping the current framing and tilt."""
        self._stop_view_animation()
        if self._cam_pitch_deg == 0.0:
            # An edge has no facing side. Give the first click a clear underside.
            self._cam_yaw_deg, self._cam_pitch_deg = self.STANDARD_VIEWS["bottom"]
        else:
            self._cam_yaw_deg += 180.0 * self._x_direction
            self._cam_pitch_deg = -self._cam_pitch_deg
        if self._view_mode == "3d":
            # Reflect the focus through the middle of the stack. At high
            # magnification aiming at the far face could put the eye inside it.
            x, y, z = self._cam_target
            self._cam_target = (x, y, self._scene_z_bottom_scaled() - z)
        self.viewChanged.emit()
        self.update()

    def set_view_mode(self, mode: str) -> None:
        """Switch between ``"2d"`` (orthographic) and ``"3d"``
        (perspective view of the stacked layers). Triggers a fit on the
        first switch into 3D so the camera frames the data."""
        mode = mode.lower()
        if mode not in ("2d", "3d"):
            raise ValueError(f"unknown view mode: {mode!r}")
        if mode == self._view_mode:
            return
        self._stop_view_animation()
        self._view_mode = mode
        if mode == "3d":
            self._fit_3d_to_data()
        self.viewChanged.emit()
        self.update()

    def set_view_mode_preserving(self, mode: str) -> None:
        """Switch view mode while keeping the same world region framed.
        Unlike :meth:`set_view_mode`, this does NOT re-fit on entering 3D.

        2D → 3D: the current 2D centre becomes the 3D look-at point at
        the visible face; the camera looks squarely at that side; the
        camera distance is picked so the world height visible at the
        focal plane matches what 2D was showing.

        3D → 2D: the 3D look-at point (projected onto z=0) becomes the
        2D centre; ``mm_per_pixel`` is derived from the current camera
        distance + FOV so the apparent scale matches.

        Equivalent to :meth:`set_view_mode` when already in the target
        mode (no-op).
        """
        mode = mode.lower()
        if mode not in ("2d", "3d"):
            raise ValueError(f"unknown view mode: {mode!r}")
        if mode == self._view_mode:
            return
        self._stop_view_animation()
        h_px = max(1, self.height())
        fov_half = math.radians(self._cam_fov_deg) * 0.5
        tan_half = max(math.tan(fov_half), 1e-9)
        if mode == "3d":
            cx, cy, mpp = (self._view_center_x, self._view_center_y,
                            self._mm_per_pixel)
            half_world_h = h_px * mpp * 0.5
            self._cam_target = (cx, cy, self._scene_z_bottom_scaled() if self.from_bottom else 0.0)
            self._face_board()
            self._cam_distance = max(half_world_h / tan_half, 1.0)
        else:
            tx, ty, _ = self._cam_target
            half_world_h = self._cam_distance * tan_half
            self._view_center_x = float(tx)
            self._view_center_y = float(ty)
            self._mm_per_pixel = max(2.0 * half_world_h / h_px, 1e-9)
        self._view_mode = mode
        self.viewChanged.emit()
        self.update()

    def view_mode(self) -> str:
        return self._view_mode

    def set_vertical_exaggeration(self, factor: float) -> None:
        """Set the multiplier applied to per-vertex z values in 3D mode.
        Without exaggeration the ~1.6 mm stackup is invisible next to a
        200+ mm wide board. Defaults to 50x."""
        if not math.isfinite(factor) or factor <= 0:
            return
        self._vertical_exaggeration = float(factor)
        if self._view_mode == "3d":
            self.viewChanged.emit()
            self.update()

    def vertical_exaggeration(self) -> float:
        return self._vertical_exaggeration

    def set_relief_height(self, height_mm: float) -> None:
        """Set the relief-view height: the copper mesh vertex at the top of
        the colour scale is lifted by ``height_mm`` (displayed world mm),
        the one at the bottom by 0, linearly in between. 0 turns the
        relief off. Cheap - one uniform, no mesh re-upload."""
        h = float(height_mm)
        if not math.isfinite(h) or h < 0.0:
            h = 0.0
        if h == self._relief_height_mm:
            return
        self._relief_height_mm = h
        if self._view_mode == "3d":
            self.viewChanged.emit()
            self.update()

    def relief_z_span(self) -> float:
        """Full-scale relief lift in the host's PRE-exaggeration z units
        (the same units as the per-vertex z and :meth:`screen_to_world_at_z`),
        or 0.0 when the relief is off or the view is 2D. A vertex with
        normalised value ``t`` sits at ``layer_z + t * relief_z_span()``."""
        if self._view_mode != "3d" or self._relief_height_mm <= 0.0:
            return 0.0
        return self._relief_height_mm / max(self._vertical_exaggeration,
                                            1e-9)

    # Whole-stack tie-break in the "ignoring layers" relief, as a fraction
    # of the full relief height: layers at the same value stay in stackup
    # order (top layer highest) over this sliver, so coincident surfaces
    # don't z-fight, while being too small to read as layer position.
    _RELIEF_TIEBREAK_FRAC: float = 0.02

    def set_relief_layers_ignored(self, ignored: bool, pivot_z: float = 0.0,
                                  stack_depth: float = 0.0) -> None:
        """Choose the relief variant. ``ignored=False`` (default): each
        layer is lifted from its own plane. ``ignored=True``: every layer is
        lifted from ``pivot_z`` (the top copper layer's pre-exaggeration z),
        so a higher value is always drawn higher whatever its layer.
        ``stack_depth`` is the top-to-bottom layer z distance (≥ 0)."""
        ignored = bool(ignored)
        pivot_z = float(pivot_z) if math.isfinite(pivot_z) else 0.0
        stack_depth = (abs(float(stack_depth))
                       if math.isfinite(stack_depth) else 0.0)
        state = (ignored, pivot_z, stack_depth)
        if state == (self._relief_ignore_layers, self._relief_pivot_z,
                     self._relief_stack_depth):
            return
        (self._relief_ignore_layers, self._relief_pivot_z,
         self._relief_stack_depth) = state
        if self._view_mode == "3d":
            self.viewChanged.emit()
            self.update()

    def relief_ignores_layers(self) -> bool:
        """True while the "ignoring layers" relief is actually in effect."""
        return self._relief_ignore_layers and self.relief_z_span() > 0.0

    def _relief_layer_scale(self) -> float:
        """``u_z_scale``: 1 normally; in the ignoring-layers relief, the
        factor that squeezes the whole stack into the tie-break sliver."""
        if not self.relief_ignores_layers():
            return 1.0
        depth = self._relief_stack_depth
        if depth <= 1e-12:
            return 0.0
        return min(1.0, self._RELIEF_TIEBREAK_FRAC * self.relief_z_span()
                   / depth)

    def relief_layer_z(self, layer_z: float) -> float:
        """Where the flat plane of a layer at ``layer_z`` is drawn (the
        surface's zero-value level) - ``layer_z`` itself except in the
        ignoring-layers relief. A vertex of normalised value ``t`` sits at
        ``relief_layer_z(layer_z) + t * relief_z_span()``; this is the CPU
        mirror of the vertex shader."""
        s = self._relief_layer_scale()
        if s == 1.0:
            return float(layer_z)
        p = self._relief_pivot_z
        return p + s * (float(layer_z) - p)

    def set_relief_axis_visible(self, on: bool) -> None:
        """Show or hide the relief axis (it only ever draws in the
        ignoring-layers relief; see :meth:`set_relief_axis`)."""
        on = bool(on)
        if on == self._relief_axis_on:
            return
        self._relief_axis_on = on
        self.update()

    def relief_axis_visible(self) -> bool:
        return self._relief_axis_on

    def set_relief_axis(self, ticks, unit: str, bounds) -> None:
        """Describe the relief axis: a vertical ruler standing just outside
        the copper, as tall as the relief, so a height can be read as a
        value. Only the ignoring-layers relief has one base for every
        layer, so that is the only relief it is drawn in.

        ``ticks`` is ``[(t, text), ...]`` with ``t`` the 0..1 position
        between the bottom and the top of the colour scale (the same
        normalised value the mesh shader lifts by); ``unit`` heads the
        ruler; ``bounds`` is ``(x_min, x_max, y_min, y_max)`` of the copper
        it stands beside, in mm. The height itself is read from the relief
        state at paint time, so the relief-height slider needs no re-push.
        """
        self._relief_axis = (
            [(float(t), str(text)) for t, text in ticks],
            str(unit or ""),
            tuple(float(b) for b in bounds),
        )
        self.update()

    def clear_relief_axis(self) -> None:
        if self._relief_axis is not None:
            self._relief_axis = None
            self.update()

    # How far outside the copper's bounding box the relief axis stands, as
    # a fraction of the box's larger side.
    _RELIEF_AXIS_MARGIN_FRAC: float = 0.03

    def relief_axis_world(self) -> tuple | None:
        """Where the relief axis stands right now: ``(x, y, z_base, z_top)``
        in world mm (z pre-exaggeration), or ``None`` when it is not drawn
        (hidden, no ticks, or not the ignoring-layers relief).

        Of the four corners of the copper's bounding box (each pushed a
        little outward) it takes the one that projects furthest left on
        screen. That vertical edge is on the box's silhouette, so the
        ruler - whose ticks and labels point away from the copper - never
        has the copper behind it, whatever the camera angle. A corner
        whose ruler would fall outside the view (zoomed in on part of the
        board) is passed over for the leftmost one that is in view."""
        if (not self._relief_axis_on or self._relief_axis is None
                or not self.relief_ignores_layers()):
            return None
        ticks, _unit, (x_min, x_max, y_min, y_max) = self._relief_axis
        if not ticks:
            return None
        z_base = self._relief_pivot_z
        z_top = z_base + self.relief_z_span()
        m = self._RELIEF_AXIS_MARGIN_FRAC * max(x_max - x_min,
                                                 y_max - y_min, 1e-9)
        corners = ((x_min - m, y_min - m), (x_max + m, y_min - m),
                   (x_max + m, y_max + m), (x_min - m, y_max + m))
        w, h = float(self.width()), float(self.height())
        best = None
        for cx, cy in corners:
            bx, by = self.world_to_screen(cx, cy, z_base)
            tx, ty = self.world_to_screen(cx, cy, z_top)
            if min(bx, by, tx, ty) < -1e8:
                continue        # behind the camera
            in_view = (0.0 <= bx <= w and 0.0 <= tx <= w
                       and 0.0 <= by <= h and 0.0 <= ty <= h)
            # In-view corners first, then furthest left.
            key = (not in_view, 0.5 * (bx + tx))
            if best is None or key < best[0]:
                best = (key, cx, cy)
        if best is None:
            return None
        return best[1], best[2], z_base, z_top

    def relief_flat_z(self, layer_z: float) -> float:
        """z for unsolved, value-less copper (stubs) on a layer at
        ``layer_z``: the layer plane normally, the common base level (the
        pivot) in the ignoring-layers relief."""
        if self.relief_ignores_layers():
            return self._relief_pivot_z
        return float(layer_z)

    # --- 3Dconnexion NavLib camera bridge --------------------------------

    def navlib_camera_matrix(self) -> list[list[float]]:
        """4×4 row-major camera-to-world matrix for NavLib."""
        from fypa.navlib_camera import camera_matrix_2d, camera_matrix_3d

        w_px = max(1, self.width())
        h_px = max(1, self.height())
        if self._view_mode == "3d":
            return camera_matrix_3d(
                self._cam_target,
                self._cam_yaw_deg,
                self._cam_pitch_deg,
                self._cam_distance,
            )
        return camera_matrix_2d(
            self._view_center_x,
            self._view_center_y,
            self._mm_per_pixel,
            w_px,
            h_px,
            bottom=self.from_bottom,
        )

    def navlib_pivot_world(self) -> tuple[float, float, float]:
        """Look-at / pivot point for NavLib (mm, world space)."""
        if self._view_mode == "3d":
            return self._cam_target
        return self._view_center_x, self._view_center_y, 0.0

    def apply_navlib_pivot(self, x: float, y: float, z: float) -> None:
        """NavLib pivot move - 3D pan is applied via :meth:`apply_navlib_3d_pose`."""
        return

    def apply_navlib_3d_pose(
        self,
        pivot: tuple[float, float, float] | None,
        matrix: list[list[float]] | None,
    ) -> None:
        """Apply one batched 3D NavLib update (pivot pan, matrix orbit/zoom)."""
        if self._view_mode != "3d":
            return
        from fypa.navlib_camera import parse_camera_matrix_3d

        if pivot is not None:
            self._cam_target = (
                float(pivot[0]), float(pivot[1]), float(pivot[2]),
            )
        if matrix is not None:
            yaw, pitch, dist = parse_camera_matrix_3d(
                matrix, self._cam_target,
            )
            self._cam_yaw_deg = max(-180.0, min(180.0, yaw))
            self._cam_pitch_deg = max(-89.0, min(89.0, pitch))
            self._cam_distance = max(min(dist, 1e7), 0.01)
        self.viewChanged.emit()
        self.update()

    def navlib_scene_center_radius(
        self,
    ) -> tuple[tuple[float, float, float], float]:
        """Scene centre and bounding radius for NavLib orthographic workaround."""
        pmin, pmax = self.navlib_model_extents()
        cx = (pmin[0] + pmax[0]) * 0.5
        cy = (pmin[1] + pmax[1]) * 0.5
        cz = (pmin[2] + pmax[2]) * 0.5
        dx = pmax[0] - cx
        dy = pmax[1] - cy
        dz = pmax[2] - cz
        radius = max((dx * dx + dy * dy + dz * dz) ** 0.5, 1.0)
        return (cx, cy, cz), radius

    def apply_navlib_camera_matrix(
        self, matrix: list[list[float]],
    ) -> None:
        """Apply a NavLib camera-to-world matrix to the current view."""
        if self._view_mode == "3d":
            self.apply_navlib_3d_pose(None, matrix)
            return

        # 2D ortho: pan via camera matrix; zoom via view extents (Cura split).
        from fypa.navlib_camera import (
            adjust_ortho_navlib_camera,
            parse_camera_center_2d,
        )

        scene_center, scene_radius = self.navlib_scene_center_radius()
        adjusted = adjust_ortho_navlib_camera(
            matrix, scene_center, scene_radius,
        )
        cx, cy = parse_camera_center_2d(adjusted)
        cx, cy = self._clamp_view_center(cx, cy, self._mm_per_pixel)
        self._view_center_x = cx
        self._view_center_y = cy
        self.viewChanged.emit()
        self.update()

    def set_navlib_frame_bounds(
        self,
        bounds: tuple[float, float, float, float] | None,
    ) -> None:
        """Bounds used for NavLib Fit and 3D reframe (board outline preferred)."""
        if bounds is None:
            self._navlib_frame_bounds = None
            return
        x_min, x_max, y_min, y_max = bounds
        if not all(math.isfinite(v) for v in (x_min, x_max, y_min, y_max)):
            self._navlib_frame_bounds = None
            return
        self._navlib_frame_bounds = (
            float(x_min), float(x_max), float(y_min), float(y_max),
        )

    def _frame_bounds(self) -> tuple[float, float, float, float] | None:
        return self._navlib_frame_bounds or self._data_bounds

    def navlib_model_extents(
        self,
    ) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
        """NavLib model bounding box (min, max) in world mm."""
        from fypa.navlib_camera import model_extents_from_bounds

        in_3d = self._view_mode == "3d"
        z_max = self._data_z_max
        if in_3d:
            z_max = (self._data_z_max * self._vertical_exaggeration
                     + self._relief_height_mm)
        return model_extents_from_bounds(
            self._frame_bounds(),
            z_max,
            perspective_3d=in_3d,
        )

    def navlib_view_extents(
        self,
    ) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
        """NavLib view extents (min, max) in world mm."""
        if self._view_mode == "3d":
            from fypa.navlib_camera import view_extents_3d

            w_px = max(1, int(self.width() - self._legend_right_inset))
            h_px = max(1, self.height())
            return view_extents_3d(
                self._cam_target,
                self._cam_distance,
                self._cam_fov_deg,
                w_px,
                h_px,
            )
        from fypa.navlib_camera import view_extents_2d

        return view_extents_2d(
            self._view_center_x,
            self._view_center_y,
            self._mm_per_pixel,
            max(1, self.width()),
            max(1, self.height()),
        )

    def apply_navlib_view_extents(
        self,
        pmin: tuple[float, float, float],
        pmax: tuple[float, float, float],
    ) -> None:
        """Apply NavLib orthographic zoom via view extents (2D mode only)."""
        if self._view_mode == "3d":
            return
        from fypa.navlib_camera import zoom_mpp_from_view_extents_2d

        mpp = zoom_mpp_from_view_extents_2d(
            pmin, pmax,
            max(1, self.width()),
            max(1, self.height()),
        )
        self.set_view_center_scale(
            self._view_center_x, self._view_center_y, mpp,
        )

    def navlib_pointer_world(self) -> tuple[float, float, float]:
        """World-space point under the cursor for NavLib zoom pivot."""
        hx, hy = self._last_hover_pixel
        if self._view_mode == "3d":
            wx, wy = self.screen_to_world_at_z(hx, hy, self._cam_target[2])
            return wx, wy, self._cam_target[2]
        wx, wy = self.screen_to_world(hx, hy)
        return wx, wy, 0.0

    # SpaceMouse axis motion (Linux spnav path) - normalized device axes
    # in roughly [-1, 1], integrated per frame.
    _SPACEMOUSE_PAN_SPEED_2D: float = 800.0
    _SPACEMOUSE_ZOOM_SPEED: float = 1.8
    _SPACEMOUSE_ORBIT_SPEED: float = 120.0
    _SPACEMOUSE_DEADZONE: float = 0.05

    def apply_spacemouse_motion(
        self,
        tx: float,
        ty: float,
        tz: float,
        rx: float,
        ry: float,
        rz: float,
        dt: float,
    ) -> None:
        """Apply a 6-DOF SpaceMouse sample (Linux spnav backend)."""
        def _dz(v: float) -> float:
            return 0.0 if abs(v) < self._SPACEMOUSE_DEADZONE else v

        tx, ty, tz = _dz(tx), _dz(ty), _dz(tz)
        rx, ry, rz = _dz(rx), _dz(ry), _dz(rz)
        if not any((tx, ty, tz, rx, ry, rz)):
            return
        dt = max(dt, 1e-3)
        if self._view_mode == "2d":
            scale = self._SPACEMOUSE_PAN_SPEED_2D * self._mm_per_pixel * dt
            self._view_center_x, self._view_center_y = self._clamp_view_center(
                self._view_center_x - tx * scale * self._x_direction,
                self._view_center_y + ty * scale, self._mm_per_pixel)
            if tz:
                factor = math.exp(-tz * self._SPACEMOUSE_ZOOM_SPEED * dt)
                hx, hy = self._last_hover_pixel
                wx, wy = self.screen_to_world(hx, hy)
                self._zoom_2d_about(hx, hy, wx, wy, self._mm_per_pixel * factor)
            else:
                self.viewChanged.emit()
                self.update()
            return

        # 3D: pan in view plane, dolly on tz, orbit on rx/ry.
        h_px = max(1, self.height())
        mm_per_px = (2.0 * self._cam_distance * math.tan(
            math.radians(self._cam_fov_deg) * 0.5)) / h_px
        pan_scale = mm_per_px * self._SPACEMOUSE_PAN_SPEED_2D * 0.15 * dt
        yaw = math.radians(self._cam_yaw_deg)
        pitch = math.radians(self._cam_pitch_deg)
        right = (math.cos(yaw), math.sin(yaw), 0.0)
        up = (-math.sin(pitch) * math.sin(yaw),
              math.sin(pitch) * math.cos(yaw),
              math.cos(pitch))
        tx0, ty0, tz0 = self._cam_target
        self._cam_target = (
            tx0 + tx * pan_scale * right[0] - ty * pan_scale * up[0],
            ty0 + tx * pan_scale * right[1] - ty * pan_scale * up[1],
            tz0 + tx * pan_scale * right[2] - ty * pan_scale * up[2],
        )
        if tz:
            factor = math.exp(-tz * self._SPACEMOUSE_ZOOM_SPEED * dt)
            self._cam_distance = self._dolly_cam_distance(
                self._cam_distance, factor,
            )
        if rx or ry:
            self._cam_yaw_deg -= rx * self._SPACEMOUSE_ORBIT_SPEED * dt
            self._cam_pitch_deg = max(
                -89.0,
                min(89.0,
                    self._cam_pitch_deg + ry * self._SPACEMOUSE_ORBIT_SPEED * dt),
            )
        self.viewChanged.emit()
        self.update()

    def set_values(self, values: np.ndarray) -> None:
        """Update the per-vertex scalar values that the fragment shader
        uses to look up colours. Must match the vertex count from the
        most recent :meth:`set_mesh` call."""
        arr = np.asarray(values, dtype=np.float32)
        if arr.size != self._n_vertices:
            raise ValueError(
                f"set_values length {arr.size} doesn't match vertex count "
                f"{self._n_vertices}"
            )
        self._pending_values = arr
        self.update()

    def set_isotherms(self, plane_z: float = 0.0, limits: tuple[float, float] | None = None,
                      *, count: int = 10) -> None:
        """Trace equally spaced interior levels on one mesh plane. None clears them."""
        state = (0.0, 0.0, 0.0, 0.0)
        if limits is not None and count > 0:
            lo, hi = limits
            if np.isfinite(lo) and np.isfinite(hi) and hi > lo:
                state = (float(plane_z), lo, (count + 1) / (hi - lo), float(count))
        if state != self._isotherms:
            self._isotherms = state
            self.update()

    def set_levels(self, vmin: float, vmax: float) -> None:
        """Set the colormap window. Cheap - just changes a uniform."""
        if vmax <= vmin:
            vmax = vmin + 1e-12
        self._levels = (float(vmin), float(vmax))
        self.update()

    def set_vertex_alpha(self, alphas: np.ndarray | None) -> None:
        """Set (or clear) the per-vertex alpha used to dim copper in editor
        mode. ``alphas`` must match the vertex count from the most recent
        :meth:`set_mesh`; pass ``None`` to go back to fully-opaque drawing."""
        if alphas is None:
            self._pending_alpha = None
            self._n_alpha = 0
            self.update()
            return
        arr = np.asarray(alphas, dtype=np.float32)
        if arr.size != self._n_vertices:
            raise ValueError(
                f"set_vertex_alpha length {arr.size} doesn't match vertex "
                f"count {self._n_vertices}"
            )
        self._pending_alpha = arr
        self._n_alpha = arr.size
        # Whether any copper is see-through - the marker pass then lays it
        # over the markers beneath it (see _render_marker_layer).
        self._mesh_alpha_partial = bool(arr.size and float(arr.min()) < 0.999)
        self.update()

    def set_vertex_neutral(self, neutral: np.ndarray | None) -> None:
        """Set (or clear) the per-vertex neutral mask used to grey copper
        that carries no current. ``neutral`` is a 0/1 (or 0..1) float array
        matching the vertex count from the most recent :meth:`set_mesh`;
        pass ``None`` to draw every vertex from the colormap as usual."""
        if neutral is None:
            self._pending_neutral = None
            self._n_neutral = 0
            self.update()
            return
        arr = np.asarray(neutral, dtype=np.float32)
        if arr.size != self._n_vertices:
            raise ValueError(
                f"set_vertex_neutral length {arr.size} doesn't match vertex "
                f"count {self._n_vertices}"
            )
        self._pending_neutral = arr
        self._n_neutral = arr.size
        self.update()

    def set_colormap(self, lut_rgba_256: np.ndarray) -> None:
        """Replace the 1-D colormap. ``lut_rgba_256`` must be a
        (256, 4) uint8 array of RGBA values."""
        arr = np.ascontiguousarray(lut_rgba_256, dtype=np.uint8)
        if arr.shape != (256, 4):
            raise ValueError("LUT must be (256, 4) uint8")
        self._pending_cmap = arr
        self.update()

    def clear_mesh(self) -> None:
        """Drop all mesh data - the canvas paints background only."""
        self._n_indices = 0
        self._n_vertices = 0
        self._mesh_ranges = None
        self._pending_positions = None
        self._pending_indices = None
        self._pending_values = None
        self._data_bounds = None
        self._data_z_max = 0.0
        self.set_isotherms()
        self.update()

    def set_show_mesh_edges(self, enabled: bool) -> None:
        """Toggle drawing the FEM triangle edges on top of the filled
        heatmap. No mesh re-upload - just flips a flag that paintGL reads
        to decide whether to do a second wireframe pass over the same
        index buffer."""
        flag = bool(enabled)
        if flag == self._show_mesh_edges:
            return
        self._show_mesh_edges = flag
        self.update()

    def show_mesh_edges(self) -> bool:
        return self._show_mesh_edges

    def set_mesh_edges_lift(self, dz: float) -> None:
        """FYTA: raise the wireframe by *dz* (model z), so in 3D it is not
        hidden under copper drawn a hair above its layer's board."""
        dz = float(dz)
        if dz == self._mesh_edges_lift:
            return
        self._mesh_edges_lift = dz
        self.update()

    def set_supersampling(self, enabled: bool) -> None:
        """Enable / disable supersampled (SSAA) rendering.

        When on, the scene is drawn to an offscreen buffer at
        :data:`_SS_FACTOR` x the device resolution and box-downsampled into
        the widget, so sub-pixel copper survives zoom-out as a faint
        averaged tint instead of being dropped by the rasteriser. Costs GPU
        memory + fill rate while enabled - hence a user-facing toggle. The
        offscreen buffers are freed (on the next paint) when turned off."""
        flag = bool(enabled)
        if flag == self._supersample:
            return
        self._supersample = flag
        self.update()

    def set_outlines(self, positions: np.ndarray,
                     colors: np.ndarray,
                     relief: np.ndarray | None = None, *,
                     swipe_split: int | None = None) -> None:
        """Push a batch of outline line segments to the GPU.

        ``positions`` is an (N, 2) OR (N, 3) float array; vertices come
        in pairs (``GL_LINES``), so N == 2 * num_segments. A (N, 2)
        array is broadcast to z=0. ``colors`` is an (N, 3) RGB or (N, 4)
        RGBA float array in [0..1] (RGB is drawn opaque); the lines blend
        by the alpha. The two arrays must have matching N.

        The segments are widened to a visible line at draw time by the
        thick-line geometry shader (see :meth:`_draw_lines`).

        ``relief`` is an optional (N, 2) float array of per-vertex
        ``(value, weight)`` for the relief view: ``value`` in the same
        space as :meth:`set_values` (so :meth:`set_levels` re-lifts the
        outline for free), ``weight`` 1 to follow the lifted copper or 0
        to stay flat. ``None`` draws every vertex flat.
        """
        pos2_or_3 = np.ascontiguousarray(positions, dtype=np.float32)
        if pos2_or_3.ndim != 2 or pos2_or_3.shape[1] not in (2, 3):
            raise ValueError("positions must be (N, 2) or (N, 3)")
        if pos2_or_3.shape[1] == 2:
            # Promote to (N, 3) with z=0 - the shader expects vec3.
            pos = np.zeros((pos2_or_3.shape[0], 3), dtype=np.float32)
            pos[:, :2] = pos2_or_3
        else:
            pos = pos2_or_3
        col = np.ascontiguousarray(colors, dtype=np.float32)
        if col.ndim != 2 or col.shape[1] not in (3, 4):
            raise ValueError("colors must be (N, 3) or (N, 4)")
        if pos.shape[0] != col.shape[0]:
            raise ValueError("positions and colors length mismatch")
        if col.shape[1] == 3:
            col = np.ascontiguousarray(np.concatenate(
                [col, np.ones((col.shape[0], 1), dtype=np.float32)], axis=1))
        if relief is not None:
            rel = np.ascontiguousarray(relief, dtype=np.float32)
            if rel.shape != (pos.shape[0], 2):
                raise ValueError("relief must be (N, 2) matching positions")
        else:
            rel = np.zeros((0, 2), dtype=np.float32)
        self._pending_line_positions = pos
        self._pending_line_colors = col
        self._pending_line_relief = rel
        self._swipe_line_split = swipe_split
        self._n_line_vertices = pos.shape[0]
        self._n_line_relief = rel.shape[0]
        self.update()

    def clear_outlines(self) -> None:
        """Drop all outline data - the canvas paints just the heatmap
        and any markers / overlay text."""
        self._n_line_vertices = 0
        self._pending_line_positions = None
        self._pending_line_colors = None
        self._n_line_relief = 0
        self._pending_line_relief = None
        self.update()

    def set_cylinders(self, positions: np.ndarray,
                      colors: np.ndarray) -> None:
        """Push a batch of cylinder triangles to the GPU.

        ``positions`` is an (N, 3) float array of vertex triples
        (consecutive triples form one triangle), so N must be a
        multiple of 3. ``colors`` is an (N, 3) RGB or (N, 4) RGBA
        array in [0..1] matching ``positions`` length; a 3-channel
        array is padded to alpha=1.0. Barrel sections that carry no
        rail current are pushed with alpha < 1 so they render as a
        faint ghost (see :meth:`altium_viewer._push_via_cylinders`);
        the batch is alpha-blended so those sections fade out.

        Drawn only in 3D mode (skipped in 2D where stacked cylinders
        would just be confusing overlapping circles).
        """
        pos = np.ascontiguousarray(positions, dtype=np.float32)
        col = np.ascontiguousarray(colors, dtype=np.float32)
        if pos.ndim != 2 or pos.shape[1] != 3 or pos.shape[0] % 3 != 0:
            raise ValueError("positions must be (3*k, 3)")
        if col.ndim != 2 or col.shape[0] != pos.shape[0] \
                or col.shape[1] not in (3, 4):
            raise ValueError("colors must be (N, 3) or (N, 4) matching "
                             "positions length")
        if col.shape[1] == 3:
            col = np.concatenate(
                (col, np.ones((col.shape[0], 1), dtype=np.float32)), axis=1)
        col = np.ascontiguousarray(col, dtype=np.float32)
        self._pending_cyl_positions = pos
        self._pending_cyl_colors = col
        self._n_cyl_vertices = pos.shape[0]
        self.update()

    def clear_cylinders(self) -> None:
        """Clear the via cylinders, and the relief-pole centre lines that
        are only ever drawn with them."""
        self._n_cyl_vertices = 0
        self._pending_cyl_positions = None
        self._pending_cyl_colors = None
        self.clear_pole_lines()

    def set_arrows(self, positions: np.ndarray,
                   color: tuple[float, float, float] = (1.0, 1.0, 1.0),
                   colors: np.ndarray | None = None,
                   ) -> None:
        """Push a batch of arrow line segments to the GPU.

        ``positions`` is an (N, 2) OR (N, 3) float array of GL_LINES
        vertices, so N must be even. Each arrow contributes 6 vertices
        (shaft + two head wings, three segments). A (N, 2) array is
        broadcast to z=0. ``color`` is a single RGB tuple in [0..1]
        applied to every vertex - arrows are drawn flat-coloured so the
        underlying heatmap colour stays readable. FYTA: ``colors``, an
        (N, 3) RGB array, colours each vertex instead (the solved air's
        arrows, by speed).
        """
        pos2_or_3 = np.ascontiguousarray(positions, dtype=np.float32)
        if pos2_or_3.ndim != 2 or pos2_or_3.shape[1] not in (2, 3):
            raise ValueError("positions must be (N, 2) or (N, 3)")
        if pos2_or_3.shape[0] % 2 != 0:
            raise ValueError("positions length must be even (GL_LINES pairs)")
        if pos2_or_3.shape[1] == 2:
            pos = np.zeros((pos2_or_3.shape[0], 3), dtype=np.float32)
            pos[:, :2] = pos2_or_3
        else:
            pos = pos2_or_3
        n = pos.shape[0]
        if colors is not None:
            cols = np.ascontiguousarray(colors, dtype=np.float32).reshape(n, 3)
        else:
            cols = np.broadcast_to(
                np.asarray(color, dtype=np.float32), (n, 3)
            ).copy()
        self._pending_arrow_positions = pos
        self._pending_arrow_colors = cols
        self._n_arrow_vertices = n
        self.update()

    def clear_arrows(self) -> None:
        self._n_arrow_vertices = 0
        self._pending_arrow_positions = None
        self._pending_arrow_colors = None
        self.update()

    def set_pole_lines(self, positions: np.ndarray,
                       colors: np.ndarray) -> None:
        """Push the centre lines of the via-current relief poles.

        ``positions`` is an (N, 3) array of GL_LINES vertices (N even, one
        pair per pole, base then tip); ``colors`` an (N, 3) RGB array in
        [0..1]. Drawn one pixel wide in 3D only, after the cylinders, so a
        pole whose barrel is thinner than a pixel at the current zoom still
        shows as a coloured line."""
        pos = np.ascontiguousarray(positions, dtype=np.float32)
        col = np.ascontiguousarray(colors, dtype=np.float32)
        if pos.ndim != 2 or pos.shape[1] != 3 or pos.shape[0] % 2 != 0:
            raise ValueError("positions must be (2*k, 3)")
        if col.shape != pos.shape:
            raise ValueError("colors must be (N, 3) matching positions")
        self._pending_pole_positions = pos
        self._pending_pole_colors = col
        self._n_pole_vertices = pos.shape[0]
        self.update()

    def clear_pole_lines(self) -> None:
        self._n_pole_vertices = 0
        self._pending_pole_positions = None
        self._pending_pole_colors = None
        self.update()

    def set_stub_triangles(self, positions: np.ndarray,
                           colors: np.ndarray) -> None:
        """Push a batch of stub-copper triangles to the GPU.

        ``positions`` is an (N, 3) float array of vertex triples
        (consecutive triples form one triangle), so N must be a multiple
        of 3. ``colors`` is an (N, 3) RGB array in [0..1] matching
        ``positions`` length.

        Drawn in both 2D and 3D modes - the user wants to see this
        copper exists even though no FEM result is computed for it.
        """
        pos = np.ascontiguousarray(positions, dtype=np.float32)
        col = np.ascontiguousarray(colors, dtype=np.float32)
        if pos.ndim != 2 or pos.shape[1] != 3 or pos.shape[0] % 3 != 0:
            raise ValueError("positions must be (3*k, 3)")
        if col.shape != pos.shape:
            raise ValueError("colors shape must match positions")
        self._pending_stub_positions = pos
        self._pending_stub_colors = col
        self._n_stub_vertices = pos.shape[0]
        self.update()

    def clear_stub_triangles(self) -> None:
        self._n_stub_vertices = 0
        self._pending_stub_positions = None
        self._pending_stub_colors = None
        self.update()

    def set_overlay_fills(self, positions: np.ndarray,
                          colors: np.ndarray,
                          under_mesh_count: int = 0,
                          veil_count: int = 0) -> None:
        """Push a batch of solid-fill overlay triangles to the GPU.

        Used by the Board tab's Overlays control for overlays set to
        solid (rather than wire-mesh) fill - filled pads, vias and
        component bodies. ``positions`` is an (N, 3) float array of vertex
        triples (consecutive triples form one triangle), so N must be a
        multiple of 3. ``colors`` is an (N, 4) RGBA array in [0..1] of
        matching length - the alpha channel drives the per-row
        transparency control. An (N, 3) RGB array is also accepted and
        treated as fully opaque.

        ``under_mesh_count`` (must be a multiple of 3) selects how many
        leading vertices are drawn BEFORE the heatmap mesh - used in 2D
        mode to push bottom-side board features behind the bottom copper.
        The remaining vertices are drawn after the mesh, on top.

        FYTA: ``veil_count`` (a multiple of 3) trailing vertices are a veil,
        drawn after everything else that fills, blended and without writing
        depth: see-through surfaces that must not hide what lies behind.
        """
        pos = np.ascontiguousarray(positions, dtype=np.float32)
        col = np.ascontiguousarray(colors, dtype=np.float32)
        if pos.ndim != 2 or pos.shape[1] != 3 or pos.shape[0] % 3 != 0:
            raise ValueError("positions must be (3*k, 3)")
        # Accept either RGB or RGBA. RGB inputs are promoted to fully
        # opaque so older call sites keep working unchanged.
        if col.ndim != 2 or col.shape[0] != pos.shape[0] or col.shape[1] not in (3, 4):
            raise ValueError("colors must be (N, 3) or (N, 4) matching positions")
        if col.shape[1] == 3:
            rgba = np.empty((col.shape[0], 4), dtype=np.float32)
            rgba[:, :3] = col
            rgba[:, 3] = 1.0
            col = rgba
        if not (0 <= under_mesh_count <= pos.shape[0]) or under_mesh_count % 3 != 0:
            raise ValueError("under_mesh_count must be a multiple of 3 in [0, N]")
        if (veil_count % 3 != 0 or veil_count < 0
                or under_mesh_count + veil_count > pos.shape[0]):
            raise ValueError("veil_count must be a multiple of 3 after the under-mesh ones")
        self._pending_ovl_positions = pos
        self._pending_ovl_colors = col
        self._n_ovl_vertices = pos.shape[0]
        self._n_ovl_under_vertices = int(under_mesh_count)
        self._n_ovl_veil_vertices = int(veil_count)
        self.update()

    def clear_overlay_fills(self) -> None:
        self._n_ovl_vertices = 0
        self._n_ovl_under_vertices = 0
        self._n_ovl_veil_vertices = 0
        self._pending_ovl_positions = None
        self._pending_ovl_colors = None
        self.update()

    # --- Per-layer all-copper buffers --------------------------------------

    def has_copper_geometry(self, key, version=None) -> bool:
        """True when ``key``'s buffer is held (or queued for upload) at
        ``version``."""
        buf = self._copper_bufs.get(key)
        return buf is not None and buf["version"] == version

    def set_copper_geometry(self, key, xy: np.ndarray, version=None) -> None:
        """Hand over one layer's copper triangles: an ``(N, 2)`` array of
        vertex positions, N a multiple of 3. Uploaded on the next paint and
        kept on the GPU until dropped, whether or not it is being drawn."""
        arr = np.ascontiguousarray(xy, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[1] != 2 or arr.shape[0] % 3 != 0:
            raise ValueError("xy must be (3*k, 2)")
        buf = self._copper_bufs.get(key)
        if buf is None:
            buf = self._copper_bufs[key] = {"vbo": None}
        buf["n"] = int(arr.shape[0])
        buf["version"] = version
        buf["pending"] = arr
        self.update()

    def retain_copper_geometry(self, keep) -> None:
        """Free every copper buffer whose key is not in ``keep``."""
        for key in [k for k in self._copper_bufs if k not in keep]:
            vbo = self._copper_bufs.pop(key)["vbo"]
            if vbo is not None:
                # Destroyed on the next paint, with the context current.
                self._copper_trash.append(vbo)
        self.update()

    def clear_copper_geometry(self) -> None:
        self._copper_draws = []
        self.retain_copper_geometry(())

    # FYTA: the lit pass (fypa.viewer.lit_surface).
    def has_surface_geometry(self, key, version=None) -> bool:
        """True when the lit buffer *key* is held (or queued) at *version*."""
        return self._lit.has_geometry(key, version)

    def set_surface_geometry(self, key, verts: np.ndarray, version=None) -> None:
        """Hand over a lit buffer: ``(N, 8)`` vertices (position, normal,
        bevel offset), or ``(N, 12)`` with each vertex's own colour and its
        weight after them (:func:`fypa.viewer.lit_surface.with_colours`), N a
        multiple of 3; kept until dropped."""
        self._lit.set_geometry(key, verts, version)
        self.update()

    def retain_surface_geometry(self, keep) -> None:
        """Free every lit buffer whose key is not in *keep*."""
        self._lit.retain(keep)
        self.update()

    def set_surface_draws(self, draws) -> None:
        """The lit draws this frame, in order (:class:`SurfaceDraw`); empty
        for none."""
        self._lit.draws = list(draws)
        self.update()

    def set_copper_draws(self, draws: list[CopperDraw]) -> None:
        """Set which copper layers are drawn, in draw order (bottom of the
        stackup first). Cheap: no geometry is touched."""
        self._copper_draws = list(draws)
        self.update()

    def copper_vertex_count(self, *, drawn_only: bool = False) -> int:
        """Vertices held in copper buffers (or, with ``drawn_only``, in the
        ranges actually drawn this frame)."""
        if not drawn_only:
            return sum(b["n"] for b in self._copper_bufs.values())
        total = 0
        for d in self._copper_draws:
            buf = self._copper_bufs.get(d.key)
            if buf is None:
                continue
            for _rgba, firsts, counts in d.passes:
                total += buf["n"] if firsts is None else int(np.sum(counts))
        return total

    def set_overlay_labels(self, labels: list[dict]) -> None:
        """Set the overlay text labels (reference designators).

        ``labels`` is a list of dicts, each with ``x``/``y`` (world mm),
        optional ``z`` (world mm, default 0), ``text``, ``color`` (a
        ``#rrggbb`` string), ``height_mm`` (character height in world mm)
        and optional ``rotation_deg``. A via label can supply ``bottom_z``
        for its anchor when viewed from below.
        """
        self._overlay_labels = list(labels or [])
        self.update()

    def clear_overlay_labels(self) -> None:
        self._overlay_labels = []
        self.update()

    def set_series_bars(self, positions: np.ndarray,
                        colors: np.ndarray,
                        under_mesh_count: int = 0) -> None:
        """Push a batch of series-bar triangles to the GPU.

        Each RESISTOR directive contributes 6 vertices (two triangles
        forming a gradient-filled rectangle between its two terminal
        pin positions). ``positions`` is (N, 3) float32; ``colors``
        is (N, 3) RGB float32. Both must have matching N and N % 6 == 0.

        ``under_mesh_count`` (must be a multiple of 3) selects how many
        leading vertices are drawn BEFORE the heatmap mesh - used in 2D
        mode to push bottom-side bars behind the bottom copper. The
        remaining vertices are drawn after the mesh, on top.
        """
        pos = np.ascontiguousarray(positions, dtype=np.float32)
        col = np.ascontiguousarray(colors, dtype=np.float32)
        if pos.ndim != 2 or pos.shape[1] != 3 or pos.shape[0] % 3 != 0:
            raise ValueError("positions must be (3*k, 3)")
        if col.shape != pos.shape:
            raise ValueError("colors shape must match positions")
        if not (0 <= under_mesh_count <= pos.shape[0]) or under_mesh_count % 3 != 0:
            raise ValueError("under_mesh_count must be a multiple of 3 in [0, N]")
        self._pending_sbar_positions = pos
        self._pending_sbar_colors = col
        self._n_sbar_vertices = pos.shape[0]
        self._n_sbar_under_vertices = int(under_mesh_count)
        self.update()

    def clear_series_bars(self) -> None:
        self._n_sbar_vertices = 0
        self._n_sbar_under_vertices = 0
        self._pending_sbar_positions = None
        self._pending_sbar_colors = None
        self.update()

    def set_board_outline(self, positions: np.ndarray,
                           colors: np.ndarray) -> None:
        """Push a triangulated board-outline ribbon to the GPU.

        Vertices come as triples (GL_TRIANGLES), so ``positions`` is (N, 3)
        float and N is a multiple of 3. ``colors`` is (N, 4) RGBA float in
        [0..1] (or (N, 3) RGB, promoted to fully opaque) matching
        ``positions`` length. The caller is responsible for the ribbon
        triangulation (typically the polyline expanded by a fixed mm
        half-width). Drawn in both 2D and 3D modes; rendered through the
        RGBA overlay shader so the alpha channel drives the board-outline
        row's Transparency control.
        """
        pos = np.ascontiguousarray(positions, dtype=np.float32)
        col = np.ascontiguousarray(colors, dtype=np.float32)
        if pos.ndim != 2 or pos.shape[1] != 3 or pos.shape[0] % 3 != 0:
            raise ValueError("positions must be (3*k, 3)")
        if col.ndim != 2 or col.shape[0] != pos.shape[0] or col.shape[1] not in (3, 4):
            raise ValueError("colors must be (N, 3) or (N, 4) matching positions")
        if col.shape[1] == 3:
            rgba = np.empty((col.shape[0], 4), dtype=np.float32)
            rgba[:, :3] = col
            rgba[:, 3] = 1.0
            col = rgba
        self._pending_bdrl_positions = pos
        self._pending_bdrl_colors = col
        self._n_bdrl_vertices = pos.shape[0]
        self.update()

    def clear_board_outline(self) -> None:
        self._n_bdrl_vertices = 0
        self._pending_bdrl_positions = None
        self._pending_bdrl_colors = None
        self.update()

    # ------------------------------------------------------------------
    # View interface
    # ------------------------------------------------------------------

    def fit_to_data(self, padding: float = 1.05) -> None:
        """Pick the largest mm-per-pixel that fits ``_data_bounds`` into
        the current widget size with a small margin, then centre."""
        if self._data_bounds is None:
            return
        x_min, x_max, y_min, y_max = self._data_bounds
        self.fit_to_bounds(x_min, x_max, y_min, y_max, padding=padding)

    def fit_to_bounds(self, x_min: float, x_max: float,
                      y_min: float, y_max: float,
                      padding: float = 1.05) -> None:
        """Pick the largest mm-per-pixel that fits the given world rectangle
        into the current widget size with a small margin, then centre.

        Unlike :meth:`fit_to_data` (which keys off the pushed mesh extent),
        this takes explicit bounds so callers can frame e.g. the board
        outline rather than just the copper that happens to be meshed.
        """
        if not all(math.isfinite(v) for v in (x_min, x_max, y_min, y_max)):
            return
        w_px = max(1, self.width())
        h_px = max(1, self.height())
        board_w = max(x_max - x_min, 1e-9)
        board_h = max(y_max - y_min, 1e-9)
        mpp = max(board_w * padding / w_px, board_h * padding / h_px)
        cx = (x_min + x_max) * 0.5
        cy = (y_min + y_max) * 0.5
        self.set_view_center_scale(cx, cy, mpp)

    def set_view_center_scale(self, cx: float, cy: float,
                              mm_per_pixel: float) -> None:
        """Explicit view: centre + scale, the centre held to the pan limit
        (:meth:`_clamp_view_center`). Emits :attr:`viewChanged`."""
        if mm_per_pixel <= 0 or not math.isfinite(mm_per_pixel):
            return
        cx, cy = self._clamp_view_center(float(cx), float(cy),
                                         float(mm_per_pixel))
        self._view_center_x = cx
        self._view_center_y = cy
        self._mm_per_pixel = float(mm_per_pixel)
        self.viewChanged.emit()
        self.update()

    # Pan limit (2D): along each axis the board keeps at least this fraction
    # of the smaller of the view and the board on screen - zoomed in, it
    # covers a quarter of the view; zoomed out, a quarter of it stays in
    # view. The same limit as the Topology canvas.
    _PAN_KEEP_FRACTION: float = 0.25

    def _clamp_view_center(self, cx: float, cy: float,
                           mpp: float) -> tuple[float, float]:
        """``(cx, cy)`` moved just enough that the board (outline box, else
        the mesh extent) stays in view at ``mpp``. Unchanged with no board."""
        bounds = self._frame_bounds()
        if bounds is None:
            return cx, cy
        x_min, x_max, y_min, y_max = bounds

        def clamp(c: float, lo: float, hi: float, span: float) -> float:
            if not hi >= lo:
                return c
            keep = self._PAN_KEEP_FRACTION * min(span, hi - lo)
            return min(max(c, lo + keep - span * 0.5), hi - keep + span * 0.5)

        return (clamp(cx, x_min, x_max, max(1, self.width()) * mpp),
                clamp(cy, y_min, y_max, max(1, self.height()) * mpp))

    def view_center_scale(self) -> tuple[float, float, float]:
        return self._view_center_x, self._view_center_y, self._mm_per_pixel

    def view_range(self) -> tuple[float, float, float, float]:
        """Visible world rectangle as (x_min, x_max, y_min, y_max)."""
        half_w = self.width() * self._mm_per_pixel * 0.5
        half_h = self.height() * self._mm_per_pixel * 0.5
        return (self._view_center_x - half_w, self._view_center_x + half_w,
                self._view_center_y - half_h, self._view_center_y + half_h)

    def data_bounds(self) -> tuple[float, float, float, float] | None:
        return self._data_bounds

    # --- 3D camera helpers -------------------------------------------------

    # Default 3D camera angles - restored by :meth:`reset_3d_view`.
    # Default 3D view = essentially top-down so it visually matches 2D
    # mode on first entry / reset. 89° (not 90°) avoids gimbal lock -
    # at exactly 90° the world-up (0, 0, 1) would be parallel to the
    # view direction and lookAt becomes degenerate. The 1° tilt is
    # imperceptible at typical viewer distances.
    _CAM_DEFAULT_YAW_DEG: float = 0.0
    _CAM_DEFAULT_PITCH_DEG: float = 89.0

    # Hard floor on the camera's height above the copper top (in scaled
    # world units) for 3D wheel / middle-drag zoom. Tight enough to read
    # individual traces but stops the camera before it crashes into the
    # board (Altium-style hard stop).
    _CAM_MIN_COPPER_CLEARANCE: float = 2.0

    def _face_board(self) -> None:
        """Use the default angles on the current side of the board."""
        self._cam_yaw_deg = 180.0 if self.from_bottom else self._CAM_DEFAULT_YAW_DEG
        self._cam_pitch_deg = self._CAM_DEFAULT_PITCH_DEG * self._x_direction

    def _fit_3d_to_data(self, *, home: bool = False) -> None:
        """Centre the 3D camera target on the data and pick a distance
        that frames the board with a healthy margin."""
        from fypa.navlib_camera import perspective_fit_distance_mm

        bounds = self._frame_bounds()
        if bounds is None:
            return
        x_min, x_max, y_min, y_max = bounds
        cx = (x_min + x_max) * 0.5
        cy = (y_min + y_max) * 0.5
        board_w = max(x_max - x_min, 1.0)
        board_h = max(y_max - y_min, 1.0)
        w_px = max(1, int(self.width() - self._legend_right_inset))
        h_px = max(1, self.height())
        z = self._scene_z_bottom_scaled() if self.from_bottom and not home else 0.0
        self._cam_target = (cx, cy, z)
        self._cam_distance = perspective_fit_distance_mm(
            board_w, board_h, self._cam_fov_deg, w_px / h_px,
        )

    def fit_3d_view(self) -> None:
        """Frame the current side in 3D instantly."""
        if self._frame_bounds() is None:
            return
        self._stop_view_animation()
        self._fit_3d_to_data()
        self._face_board()
        self.viewChanged.emit()
        self.update()

    def _dolly_cam_distance(self, base_distance: float,
                              factor: float) -> float:
        """New camera distance for a SpaceMouse zoom step (the mouse wheel
        and middle drag zoom about the cursor: :meth:`_zoom_3d_about`).

        Naive ``base_distance * factor`` is what the old code did, and it
        feels like the zoom slows down as the camera gets close - because
        the camera target sits at z=0 while the copper is some way above
        it (more so with vertical exaggeration), so the apparent
        magnification asymptotes well before the camera actually reaches
        the surface, and nothing stops the camera from passing through.

        Instead, apply ``factor`` to the camera's *height above the
        copper top* (in scaled world units) so each click is a constant
        magnification step regardless of how close we already are, and
        clamp at :attr:`_CAM_MIN_COPPER_CLEARANCE` for a hard stop.

        Falls back to plain multiplicative dolly when the formula isn't
        well-defined: no mesh uploaded yet, or the view pitched so close
        to horizontal that "height above copper" stops mapping cleanly
        onto camera distance.
        """
        z_top_scaled = (self._data_z_max * self._vertical_exaggeration
                        + self._relief_height_mm)
        pitch_rad = math.radians(self._cam_pitch_deg)
        sin_p = math.sin(pitch_rad)
        if z_top_scaled <= 0.0 or sin_p < 0.2:
            new_dist = base_distance * factor
            return max(min(new_dist, 1e7), 0.01)
        tz = self._cam_target[2]
        cam_z = tz + base_distance * sin_p
        H = cam_z - z_top_scaled
        H_min = self._CAM_MIN_COPPER_CLEARANCE
        new_H = max(H * factor, H_min)
        new_cam_z = z_top_scaled + new_H
        new_cam_dist = (new_cam_z - tz) / sin_p
        return max(min(new_cam_dist, 1e7), 0.01)

    def reset_3d_view(self) -> None:
        """Return to the default top view and frame the data (Home or 0).

        Animated over ~0.5 s with smoothstep easing rather than
        snapping, so the user can see where the camera was vs where
        it lands. If there's no data yet there's nothing to frame, so
        just snap the angles."""
        if self._frame_bounds() is None:
            self._cam_yaw_deg = self._CAM_DEFAULT_YAW_DEG
            self._cam_pitch_deg = self._CAM_DEFAULT_PITCH_DEG
            self.viewChanged.emit()
            self.update()
            return
        # Compute the reset target/distance without disturbing the
        # live camera - we'll animate towards them.
        saved_target = self._cam_target
        saved_distance = self._cam_distance
        self._fit_3d_to_data(home=True)
        to_target = self._cam_target
        to_distance = self._cam_distance
        self._cam_target = saved_target
        self._cam_distance = saved_distance
        self._animate_3d_view_to(
            yaw_deg=self._CAM_DEFAULT_YAW_DEG,
            pitch_deg=self._CAM_DEFAULT_PITCH_DEG,
            target=to_target,
            distance=to_distance,
            duration_ms=500,
        )

    def _animate_3d_view_to(self, *, yaw_deg: float, pitch_deg: float,
                            target: tuple[float, float, float],
                            distance: float, duration_ms: int) -> None:
        """Start an interpolation of the orbital-camera state to the
        given pose. A new call while one is already running re-snaps
        ``from_*`` to the current (mid-animation) values, so a second
        '0' press partway through still produces a smooth motion."""
        # Shortest angular path for yaw so we don't take the long way
        # around when current yaw is already near the target.
        delta_yaw = yaw_deg - self._cam_yaw_deg
        while delta_yaw > 180.0:
            delta_yaw -= 360.0
        while delta_yaw < -180.0:
            delta_yaw += 360.0
        self._view_anim = {
            "from_yaw": self._cam_yaw_deg,
            "delta_yaw": delta_yaw,
            "from_pitch": self._cam_pitch_deg,
            "to_pitch": pitch_deg,
            "from_target": self._cam_target,
            "to_target": target,
            "from_distance": self._cam_distance,
            "to_distance": distance,
            "duration_ms": max(1, duration_ms),
        }
        if self._view_anim_timer is None:
            self._view_anim_timer = QTimer(self)
            self._view_anim_timer.setInterval(16)  # ~60 Hz
            self._view_anim_timer.timeout.connect(self._tick_view_animation)
        self._view_anim_elapsed = QElapsedTimer()
        self._view_anim_elapsed.start()
        self._view_anim_timer.start()

    def _stop_view_animation(self) -> None:
        if self._view_anim_timer is not None:
            self._view_anim_timer.stop()
        self._view_anim = None
        self._view_anim_elapsed = None

    def _tick_view_animation(self) -> None:
        anim = self._view_anim
        if anim is None or self._view_anim_elapsed is None:
            if self._view_anim_timer is not None:
                self._view_anim_timer.stop()
            return
        t = min(1.0, self._view_anim_elapsed.elapsed() / anim["duration_ms"])
        # Smoothstep ease-in-out: 3t² − 2t³. No extra dependency,
        # zero slope at both endpoints, looks natural.
        ease = t * t * (3.0 - 2.0 * t)
        self._cam_yaw_deg = anim["from_yaw"] + anim["delta_yaw"] * ease
        self._cam_pitch_deg = (anim["from_pitch"]
                                + (anim["to_pitch"] - anim["from_pitch"]) * ease)
        fx, fy, fz = anim["from_target"]
        tx, ty, tz = anim["to_target"]
        self._cam_target = (
            fx + (tx - fx) * ease,
            fy + (ty - fy) * ease,
            fz + (tz - fz) * ease,
        )
        self._cam_distance = (anim["from_distance"]
                              + (anim["to_distance"] - anim["from_distance"]) * ease)
        self.viewChanged.emit()
        self.update()
        if t >= 1.0:
            self._stop_view_animation()

    def _camera_position(self) -> tuple[float, float, float]:
        """World-space camera position derived from yaw/pitch/distance
        around :attr:`_cam_target`."""
        tx, ty, tz = self._cam_target
        yaw = math.radians(self._cam_yaw_deg)
        pitch = math.radians(self._cam_pitch_deg)
        # Standard spherical-to-cartesian. Pitch=0 puts the camera on
        # the equator (side view); pitch=90 → directly above (top down).
        cosp = math.cos(pitch)
        x = tx + self._cam_distance * cosp * math.sin(yaw)
        y = ty - self._cam_distance * cosp * math.cos(yaw)
        z = tz + self._cam_distance * math.sin(pitch)
        return x, y, z

    def _orbit_up_vector(self) -> tuple[float, float, float]:
        """The camera's up direction: the derivative of the camera
        position with respect to pitch. Perpendicular to the view
        direction at every pitch, so lookAt stays defined straight
        above or below the board (pitch +/-90), where world +Z would be
        parallel to the view. Below 90 it gives the same picture as
        world +Z up. At pitch 90, yaw 0 it is +Y: north up, as in 2D."""
        yaw = math.radians(self._cam_yaw_deg)
        pitch = math.radians(self._cam_pitch_deg)
        return (-math.sin(pitch) * math.sin(yaw),
                math.sin(pitch) * math.cos(yaw),
                math.cos(pitch))

    def _camera_basis(
        self, yaw_deg: float | None = None, pitch_deg: float | None = None,
    ) -> tuple[tuple[float, float, float], tuple[float, float, float],
               tuple[float, float, float]]:
        """(right, up, back) unit vectors of the orbit camera at (yaw,
        pitch), the current ones by default. ``back`` points from the
        target to the camera, so the view direction is ``-back``; right x
        up = back."""
        yaw = math.radians(self._cam_yaw_deg if yaw_deg is None else yaw_deg)
        pitch = math.radians(self._cam_pitch_deg if pitch_deg is None
                             else pitch_deg)
        sy, cy = math.sin(yaw), math.cos(yaw)
        sp, cp = math.sin(pitch), math.cos(pitch)
        return ((cy, sy, 0.0),
                (-sp * sy, sp * cy, cp),
                (cp * sy, -cp * cy, sp))

    def _pick_ray_3d(
        self, x_px: float, y_px: float,
    ) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
        """Camera ray through a widget pixel, in the camera's (exaggerated)
        world space: ``(origin, direction)``. The direction is scaled so
        its component along the view direction is 1, so ``origin + t *
        direction`` lies at eye depth ``t`` (perspective) or ``t`` in
        front of the camera plane (orthographic)."""
        right, up, back = self._camera_basis()
        w_px = max(1, self.width())
        h_px = max(1, self.height())
        ndc_x = 2.0 * float(x_px) / w_px - 1.0
        ndc_y = 1.0 - 2.0 * float(y_px) / h_px
        tan_h = math.tan(math.radians(self._cam_fov_deg) * 0.5)
        sx = ndc_x * tan_h * (w_px / h_px)
        sy = ndc_y * tan_h
        cam = self._camera_position()
        fwd = (-back[0], -back[1], -back[2])
        if self._cam_projection == "orthographic":
            d = self._cam_distance
            return _v3_combine(cam, (d * sx, right), (d * sy, up)), fwd
        return cam, _v3_combine(fwd, (sx, right), (sy, up))

    def _pick_point_3d(self, x_px: float, y_px: float) -> tuple[float, float, float]:
        """The board point under a widget pixel, in the camera's
        (exaggerated) world space: where the cursor's ray enters the
        board's box (outline by the drawn stack height), so the copper top
        seen from above, the bottom seen from below, an edge seen side on.

        It is the box, not the depth buffer: a part body or heatsink
        standing above the copper is picked at the copper under it. When
        the ray misses the board the point at the camera target's depth
        is returned instead, so a gesture started off the board behaves
        as it did before."""
        origin, d = self._pick_ray_3d(x_px, y_px)
        bounds = self._frame_bounds()
        if bounds is not None:
            x_min, x_max, y_min, y_max = bounds
            lo = (x_min, y_min, self._scene_z_bottom_scaled())
            hi = (x_max, y_max, max(self._scene_z_top_scaled(), 1e-6))
            t_near, t_far = -math.inf, math.inf
            for i in range(3):
                if abs(d[i]) < 1e-12:
                    if not lo[i] <= origin[i] <= hi[i]:
                        t_near = math.inf
                        break
                    continue
                t0 = (lo[i] - origin[i]) / d[i]
                t1 = (hi[i] - origin[i]) / d[i]
                if t0 > t1:
                    t0, t1 = t1, t0
                t_near = max(t_near, t0)
                t_far = min(t_far, t1)
            # An orthographic camera sees behind its own plane, so a hit
            # there counts; a perspective one only sees ahead.
            ortho = self._cam_projection == "orthographic"
            if t_near <= t_far and math.isfinite(t_near) and (ortho or t_near > 0.0):
                return _v3_combine(origin, (t_near, d))
        return _v3_combine(origin, (self._cam_distance, d))

    def _rebase_target_to(self, point: tuple[float, float, float]) -> None:
        """Move the camera target along the view axis to ``point``'s
        depth, without changing the picture.

        Pan speed, wheel zoom and orbit all work at the target's depth,
        so a target left floating in front of or behind the board (by
        panning a tilted view, or zooming the camera down to the copper)
        made them misbehave: panning crawled when the target ended up
        just in front of the camera. Each mouse gesture first re-bases
        the target to the board point under the cursor."""
        _right, _up, back = self._camera_basis()
        cam = self._camera_position()
        depth = -_v3_dot(_v3_combine(point, (-1.0, cam)), back)
        if self._cam_projection == "orthographic":
            # The distance sets the orthographic scale: keep it, and slide
            # target and camera together along the view axis.
            shift = depth - self._cam_distance
            self._cam_target = _v3_combine(self._cam_target, (-shift, back))
            return
        if depth <= 1e-6:
            return
        self._cam_target = _v3_combine(cam, (-depth, back))
        self._cam_distance = depth

    def _zoom_3d_about(self, pivot: tuple[float, float, float],
                       base_target: tuple[float, float, float],
                       base_distance: float, factor: float) -> None:
        """Zoom the 3D camera by ``factor`` (< 1 zooms in) from the pose
        (``base_target``, ``base_distance``), keeping ``pivot`` where it
        is on screen. The base pose must already be re-based to the
        pivot's depth (:meth:`_rebase_target_to`).

        Perspective moves the camera toward the pivot, a constant
        magnification step per wheel click, and stops
        :attr:`_CAM_MIN_COPPER_CLEARANCE` from it. Orthographic scales
        the view about it."""
        new_distance = base_distance * factor
        min_distance = self._CAM_MIN_COPPER_CLEARANCE
        if factor < 1.0:
            # Zooming in never pushes the camera back out, even if it
            # already sits closer than the stop.
            new_distance = max(new_distance, min(base_distance, min_distance))
        new_distance = max(min(new_distance, 1e7), 0.01)
        s = new_distance / max(base_distance, 1e-12)
        self._cam_target = _v3_combine(pivot, (s, base_target), (-s, pivot))
        self._cam_distance = new_distance

    def _orbit_about(self, pivot: tuple[float, float, float],
                     base_target: tuple[float, float, float],
                     base_yaw: float, base_pitch: float,
                     yaw: float, pitch: float) -> None:
        """Turn the camera from (``base_yaw``, ``base_pitch``) to (``yaw``,
        ``pitch``) around ``pivot``, which stays where it is on screen:
        the whole camera rig (target and camera) is rotated about it."""
        r0, u0, b0 = self._camera_basis(base_yaw, base_pitch)
        r1, u1, b1 = self._camera_basis(yaw, pitch)
        v = _v3_combine(base_target, (-1.0, pivot))
        self._cam_target = _v3_combine(
            pivot, (_v3_dot(v, r0), r1), (_v3_dot(v, u0), u1),
            (_v3_dot(v, b0), b1))
        self._cam_yaw_deg = yaw
        self._cam_pitch_deg = pitch

    def set_board_bottom_z(self, z: float) -> None:
        """Bottom face of the board, in unexaggerated world millimetres."""
        self._board_bottom_z = min(float(z), 0.0)

    def _scene_z_bottom_scaled(self) -> float:
        return self._board_bottom_z * self._vertical_exaggeration

    def _scene_z_top_scaled(self) -> float:
        """Top of the drawn stack in 3D world units, including relief."""
        return max(0.0, self._data_z_max * self._vertical_exaggeration
                   + self._relief_height_mm)

    def _scene_radius_about_target(self) -> float | None:
        """Radius around the camera target that holds the whole scene
        (the board box, with room for bodies, heatsinks and air above
        it), or None when there is nothing to frame yet."""
        bounds = self._frame_bounds()
        if bounds is None:
            return None
        x_min, x_max, y_min, y_max = bounds
        tx, ty, tz = self._cam_target
        z_top = self._scene_z_top_scaled()
        # Generous z headroom: part bodies, heatsinks and enclosures can
        # stand well above the copper.
        span = max(x_max - x_min, y_max - y_min, 1.0)
        z_lo, z_hi = self._scene_z_bottom_scaled() - span, z_top + span
        boxes = [((x_min, y_min, z_lo), (x_max, y_max, z_hi))]
        # FYTA: the air region, which can reach past the board's box; left
        # out, its far corner falls behind the far plane and is cut away.
        if self._scene_extra_box is not None:
            boxes.append(self._scene_extra_box)
        r2 = 0.0
        for lo, hi in boxes:
            for x in (lo[0], hi[0]):
                for y in (lo[1], hi[1]):
                    for z in (lo[2], hi[2]):
                        r2 = max(r2, (x - tx) ** 2 + (y - ty) ** 2 + (z - tz) ** 2)
        return math.sqrt(r2) * 1.1 + 1.0

    def set_scene_extra_box(self, box) -> None:
        """FYTA: a box ``(lo, hi)`` (world mm) the 3D view's depth range
        holds as well as the board (the air region), or None."""
        if box is None:
            self._scene_extra_box = None
        else:
            lo, hi = box
            self._scene_extra_box = ((float(lo[0]), float(lo[1]), float(lo[2])),
                                     (float(hi[0]), float(hi[1]), float(hi[2])))
        self.update()

    def _clip_planes_3d(self) -> tuple[float, float]:
        """Near / far planes of the 3D projection, as eye-space distances.

        Perspective: a ratio of the camera distance. Orthographic: a slab
        around the target that holds the whole scene. Near may be
        negative there - an orthographic camera sees behind its own
        position, so zooming in (moving the camera closer) never cuts
        the board."""
        if self._cam_projection == "orthographic":
            radius = self._scene_radius_about_target()
            if radius is None:
                radius = max(self._cam_distance * 100.0, 1.0)
            return self._cam_distance - radius, self._cam_distance + radius
        near = max(self._cam_distance * 0.01, 0.1)
        far = max(self._cam_distance * 100.0, near + 1.0)
        return near, far

    # --- 3D projection (perspective / orthographic) -----------------------

    PROJECTIONS: tuple[str, ...] = ("perspective", "orthographic")

    def projection(self) -> str:
        """The 3D projection: ``"perspective"`` or ``"orthographic"``."""
        return self._cam_projection

    def set_projection(self, projection: str) -> None:
        """Draw 3D in perspective or orthographic. The size of the board
        at the camera target stays the same across the switch. 2D is
        always orthographic and doesn't change."""
        projection = projection.lower()
        if projection not in self.PROJECTIONS:
            raise ValueError(f"unknown projection: {projection!r}")
        if projection == self._cam_projection:
            return
        self._cam_projection = projection
        self.viewChanged.emit()
        self.update()

    # --- Standard views -----------------------------------------------------

    # (yaw, pitch) in degrees for each named view. Yaw 0 puts the camera
    # on -Y looking north; pitch 90 is straight down. Bottom uses yaw 180
    # so the board turns over about its Y axis (left and right swap, top
    # stays at the top), as Altium and KiCad show the underside.
    # Isometric: from the front right, at the true-isometric elevation.
    STANDARD_VIEWS: dict[str, tuple[float, float]] = {
        "top": (0.0, 90.0),
        "bottom": (180.0, -90.0),
        "front": (0.0, 0.0),
        "back": (180.0, 0.0),
        "left": (-90.0, 0.0),
        "right": (90.0, 0.0),
        "isometric": (45.0, math.degrees(math.atan(1.0 / math.sqrt(2.0)))),
    }

    def _standard_view_pose(
        self, yaw_deg: float, pitch_deg: float,
    ) -> tuple[tuple[float, float, float], float] | None:
        """Target and distance that frame the board's box when seen from
        (yaw, pitch), or None when there's nothing to frame.

        The box (board outline by the stack height) is projected onto the
        camera's right and up axes and the distance chosen so that both
        fit, with the same padding as Fit. In perspective the near face
        sits closer than the target, so the box's half-depth is added.
        """
        from fypa.navlib_camera import NAVLIB_FIT_PADDING

        bounds = self._frame_bounds()
        if bounds is None:
            return None
        x_min, x_max, y_min, y_max = bounds
        z_top = self._scene_z_top_scaled()
        z_bottom = self._scene_z_bottom_scaled()
        target = ((x_min + x_max) * 0.5, (y_min + y_max) * 0.5, (z_top + z_bottom) * 0.5)
        yaw = math.radians(yaw_deg)
        pitch = math.radians(pitch_deg)
        right = (math.cos(yaw), math.sin(yaw), 0.0)
        up = (-math.sin(pitch) * math.sin(yaw),
              math.sin(pitch) * math.cos(yaw),
              math.cos(pitch))
        back = (math.cos(pitch) * math.sin(yaw),
                -math.cos(pitch) * math.cos(yaw),
                math.sin(pitch))
        half = ((x_max - x_min) * 0.5, (y_max - y_min) * 0.5, (z_top - z_bottom) * 0.5)

        def _half_extent(axis):
            return sum(abs(a) * h for a, h in zip(axis, half))

        half_w = max(_half_extent(right), 0.5)
        half_h = max(_half_extent(up), 0.5)
        half_d = _half_extent(back)
        w_px = max(1, int(self.width() - self._legend_right_inset))
        h_px = max(1, self.height())
        tan_h = max(math.tan(math.radians(self._cam_fov_deg) * 0.5), 1e-9)
        tan_w = tan_h * (w_px / h_px)
        distance = max(half_w * NAVLIB_FIT_PADDING / tan_w,
                       half_h * NAVLIB_FIT_PADDING / tan_h, 1.0)
        if self._cam_projection != "orthographic":
            distance += half_d
        return target, distance

    def set_standard_view(self, name: str, *, animate: bool = True) -> None:
        """Turn the 3D camera to a named view (see :attr:`STANDARD_VIEWS`)
        and frame the board. Animated by default, so the user sees which
        way the board turned. Does nothing in 2D."""
        if name not in self.STANDARD_VIEWS:
            raise ValueError(f"unknown standard view: {name!r}")
        yaw, pitch = self.STANDARD_VIEWS[name]
        self.set_view_angles(yaw, pitch, animate=animate)

    def set_view_angles(self, yaw_deg: float, pitch_deg: float, *,
                        animate: bool = True) -> None:
        """Turn the 3D camera to look from (yaw, pitch) and frame the
        board, as a standard view does but from any direction (the view
        cube's edges and corners). Pitch is clamped to +/-90. Does
        nothing in 2D."""
        if self._view_mode != "3d":
            return
        yaw = float(yaw_deg)
        pitch = max(-90.0, min(90.0, float(pitch_deg)))
        pose = self._standard_view_pose(yaw, pitch)
        if pose is None:
            self._cam_yaw_deg, self._cam_pitch_deg = yaw, pitch
            self.viewChanged.emit()
            self.update()
            return
        target, distance = pose
        if animate:
            self._animate_3d_view_to(yaw_deg=yaw, pitch_deg=pitch,
                                     target=target, distance=distance,
                                     duration_ms=self._STANDARD_VIEW_ANIM_MS)
            return
        self._stop_view_animation()
        self._cam_yaw_deg, self._cam_pitch_deg = yaw, pitch
        self._cam_target = target
        self._cam_distance = distance
        self.viewChanged.emit()
        self.update()

    _STANDARD_VIEW_ANIM_MS: int = 350

    def view_angles(self) -> tuple[float, float]:
        """The 3D camera's (yaw, pitch) in degrees, as set_view_angles
        takes them."""
        return self._cam_yaw_deg, self._cam_pitch_deg

    def _current_mvp(self) -> QMatrix4x4:
        """Compute the MVP matrix for the current view mode. In 2D this
        is a straight orthographic projection of the visible rect (with
        a wide z-range so layers at any z still pass the clip test). In
        3D this is perspective * lookAt with the per-vertex z scaled by
        :attr:`_vertical_exaggeration`."""
        mvp = QMatrix4x4()
        if self._view_mode == "3d":
            w_px = max(1, self.width())
            h_px = max(1, self.height())
            aspect = w_px / h_px
            near, far = self._clip_planes_3d()
            if self._cam_projection == "orthographic":
                # Same visible height at the target as the perspective.
                half_h = self._cam_distance * math.tan(
                    math.radians(self._cam_fov_deg) * 0.5)
                half_w = half_h * aspect
                mvp.ortho(-half_w, half_w, -half_h, half_h, near, far)
            else:
                mvp.perspective(self._cam_fov_deg, aspect, near, far)
            cam_x, cam_y, cam_z = self._camera_position()
            tx, ty, tz = self._cam_target
            ux, uy, uz = self._orbit_up_vector()
            mvp.lookAt(
                QVector3D(cam_x, cam_y, cam_z),
                QVector3D(tx, ty, tz),
                QVector3D(ux, uy, uz),
            )
            # Per-vertex z exaggeration goes into the model matrix.
            mvp.scale(1.0, 1.0, self._vertical_exaggeration)
        else:
            x_min, x_max, y_min, y_max = self.view_range()
            # Turn about the vertical axis through the view centre. Reversing
            # depth too lets the near face win the copper/mesh depth test.
            if self.from_bottom:
                mvp.scale(-1.0, 1.0, -1.0)
            # Wide z range so any leftover non-zero z's in the buffer
            # still pass the clip test in 2D mode.
            mvp.ortho(x_min, x_max, y_min, y_max, -1e6, 1e6)
        return mvp

    # ------------------------------------------------------------------
    # Overlay interface
    # ------------------------------------------------------------------

    def set_overlay_top_left(self, html: str) -> None:
        self._overlay_top_left_html = html or ""
        self.update()

    def set_overlay_top_right(self, html: str) -> None:
        self._overlay_top_right_html = html or ""
        # Plain-HTML and structured legend share the same corner - setting
        # one clears the other so we never render both stacked.
        self._overlay_top_right_legend = []
        self._legend_row_rects = []
        self.update()

    def set_overlay_top_right_legend(self,
                                     rows: list[LegendRow]) -> None:
        """Push a structured legend to the top-right chip. Each row gets
        per-row click hit-testing (emits :attr:`legendRowClicked` with
        the row's ``key``) and an off-state slash when ``hidden`` is set.
        Replaces any plain-HTML chip set via :meth:`set_overlay_top_right`.
        """
        self._overlay_top_right_legend = list(rows)
        self._overlay_top_right_html = ""
        self.update()

    def set_legend_right_inset(self, px: float) -> None:
        """Shift the top-right chip (legend or plain HTML) left by ``px``
        pixels. The host calls this when a floating right-edge panel is
        shown so the legend doesn't disappear behind it. Zero restores
        the default flush-to-right placement."""
        inset = max(0.0, float(px))
        if inset == self._legend_right_inset:
            return
        self._legend_right_inset = inset
        self.update()

    def set_overlay_text_right(self, on: bool) -> None:
        """FYTA: draw the :meth:`set_overlay_top_left` chip in the bottom-right
        corner, leaving the top right to the legend (both kept clear of the
        right inset)."""
        on = bool(on)
        if on == self._overlay_text_right:
            return
        self._overlay_text_right = on
        self.update()

    def set_markers(self, groups: list[MarkerGroup]) -> None:
        self._markers = []
        self._swipe_markers = []
        self._swipe_reference_markers = []
        for group in groups:
            if self._swipe_runs is not None and group.swipe_side == "left":
                self._swipe_reference_markers.append(group)
            elif self._swipe_runs is not None and group.swipe_side == "right":
                self._swipe_markers.append(group)
            else:
                self._markers.append(group)
        self.update()

    def clear_markers(self) -> None:
        self._markers = []
        self._swipe_markers = []
        self._swipe_reference_markers = []
        self.update()

    def set_markers_always_on_top(self, on: bool) -> None:
        """``True`` paints every marker over every layer; ``False`` hides
        the parts of a marker (with ``zs`` and ``occludable``) that copper
        drawn above its layer covers, in 2D and 3D."""
        on = bool(on)
        if on == self._markers_always_on_top:
            return
        self._markers_always_on_top = on
        self.update()

    def markers_always_on_top(self) -> bool:
        return self._markers_always_on_top

    def set_show_board_origin(self, on: bool) -> None:
        """Show or hide the board origin glyph at (0 mm, 0 mm)."""
        on = bool(on)
        if on == self._show_board_origin:
            return
        self._show_board_origin = on
        self.update()

    def show_board_origin(self) -> bool:
        return self._show_board_origin

    def set_show_scale_bar(self, on: bool) -> None:
        """FYTA: show or hide the scale bar (drawn in 2D only)."""
        on = bool(on)
        if on == self._show_scale_bar:
            return
        self._show_scale_bar = on
        self.update()

    def show_scale_bar(self) -> bool:
        return self._show_scale_bar

    def set_scale_bar_imperial(self, on: bool) -> None:
        """FYTA: label the scale bar in mil / in rather than µm / mm / m."""
        on = bool(on)
        if on == self._scale_bar_imperial:
            return
        self._scale_bar_imperial = on
        self.update()

    def set_bottom_left_inset(self, px: float) -> None:
        """FYTA: the host's widget in the bottom-left corner reaches *px*
        from the left edge (0: none); the scale bar keeps clear of it."""
        inset = max(0.0, float(px))
        if inset == self._bottom_left_inset:
            return
        self._bottom_left_inset = inset
        self.update()

    def set_editor_mode(self, on: bool) -> None:
        """Toggle the editor-mode look - bluish background + faint world-mm
        grid. Pure display state; does not touch any mesh data."""
        on = bool(on)
        if on == self._editor_mode:
            return
        self._editor_mode = on
        # A mode flip mid-drag would otherwise strand the rubber band.
        self._marquee_px = None
        # Leaving editor mode cancels any in-progress free-marker drag.
        if not on:
            self._editor_drag_active = False
            self._editor_handle_drag = False
        self._apply_editor_cursor("default")
        self.update()

    # FYTA: the snap grid's lines over the board are at least this far
    # apart on screen (a coarser multiple of the pitch is drawn instead).
    _SNAP_LINE_MIN_PX: float = 12.0

    def set_snap_grid(self, pitch_mm: float | None) -> None:
        """FYTA: draw the editor's snap grid, on world (0 mm, 0 mm), over
        the board in thin white lines every *pitch_mm* (or a multiple of it
        when zoomed out, :meth:`snap_line_step`); None draws none. 2D editor
        mode only. The editor-mode background grid is not changed."""
        pitch = float(pitch_mm) if pitch_mm and pitch_mm > 0 else None
        if pitch == self._snap_pitch_mm:
            return
        self._snap_pitch_mm = pitch
        self.update()

    def snap_line_step(self) -> float | None:
        """FYTA: the spacing (mm) the snap grid's lines over the board are
        drawn at now: the pitch, or the smallest of 5, 10, 50, 100 ... times
        it that keeps them apart. None when they are not drawn."""
        pitch = self._snap_pitch_mm
        if pitch is None or not self._editor_mode or self._view_mode != "2d":
            return None
        mpp = max(float(self._mm_per_pixel), 1e-9)
        return grid_multiple(pitch, self._SNAP_LINE_MIN_PX * mpp)

    def set_marquee_snap(self, snap) -> None:
        """FYTA: a callable ``(world_x, world_y) -> (world_x, world_y)``
        the editor-mode rubber band's corners are drawn through (the host
        snaps them to its grid), or None to draw the band as dragged. The
        release still reports the corners as dragged: the host snaps them."""
        self._marquee_snap = snap
        if self._marquee_px is not None:
            self.update()

    def marquee_dragging(self) -> bool:
        """FYTA: a rubber band is being dragged."""
        return self._marquee_px is not None

    def set_cursor_readout(self, text: str | None,
                           at: tuple[float, float] | None = None) -> None:
        """FYTA: show *text* in a small chip beside the cursor (None: no
        chip), with a crosshair at the world point *at* (the snapped point)
        when given. Hidden while the cursor is outside the view."""
        new = (text, at) if text else None
        if new == self._cursor_readout:
            return
        self._cursor_readout = new
        self.update()

    def cursor_readout(self) -> str | None:
        """FYTA: the text of the chip beside the cursor (None: none)."""
        return self._cursor_readout[0] if self._cursor_readout else None

    def leaveEvent(self, ev) -> None:  # noqa: N802 (Qt override)
        if self._cursor_inside:
            self._cursor_inside = False
            if self._cursor_readout is not None:
                self.update()
        super().leaveEvent(ev)

    def set_punch_mode(self, on: bool) -> None:
        """What-If via punching (viewer mode): like editor mode for the
        armed cursor and the 2D left-drag rubber band, which then fires
        :attr:`punchBandSwept` instead of :attr:`editorMarqueeSelected`.
        Arm the cursor with ``set_armed_marker("VIA", colour)``."""
        on = bool(on)
        if on == self._punch_mode:
            return
        self._punch_mode = on
        self._marquee_px = None
        # Leaving punch mode cancels an in-progress punched-via drag.
        if not on and not self._editor_mode:
            self._editor_drag_active = False
        self._apply_editor_cursor("default")
        self.update()

    def set_punch_drag_enabled(self, on: bool) -> None:
        """Let a 2D left press on a What-If punched via drag it (through
        the editor-drag hit test and signals) outside editor and punch
        mode - like an editor SOURCE / SINK marker."""
        self._punch_drag_enabled = bool(on)
        if not on and not (self._editor_mode or self._punch_mode):
            self._editor_drag_active = False

    def _marker_drag_allowed(self) -> bool:
        return (self._editor_mode or self._punch_mode
                or self._punch_drag_enabled)

    def set_armed_marker(self, role: str | None,
                         color: str | None = None) -> None:
        """Show (``role`` + ``color``) or clear (``None``) the armed
        free-marker drop cursor: the arrow with a small SOURCE up-triangle
        or SINK down-triangle at its lower right (``"VIA"``: a via ring,
        for What-If punching). Only shown in editor or punch mode and only
        when no other cursor (legend chip hover) applies."""
        armed = (role, color or "#ffffff") if role else None
        if armed == self._armed_marker:
            return
        self._armed_marker = armed
        # Re-resolve the idle cursor against the new armed state.
        if (self._editor_cursor_state == "default"
                or self._editor_cursor_state.startswith("armed:")):
            self._apply_editor_cursor("default")

    def set_editor_drag_hit_test(self, hit_test) -> None:
        """Register the host's free-marker hit-test - a callable
        ``(world_x, world_y) -> bool`` that reports whether a draggable
        free marker sits under the point. Pass ``None`` to disable
        editor-mode marker dragging."""
        self._editor_drag_hit_test = hit_test

    def set_editor_handle_hit_test(self, hit_test) -> None:
        """FYTA: register the 3D editor handles' hit test, a callable
        ``(x_px, y_px) -> bool`` (widget pixels). In 3D editor mode a left
        press it claims becomes a handle drag (the editorHandleDrag*
        signals, in pixels) instead of a click."""
        self._editor_handle_hit_test = hit_test

    def _on_editor_handle(self, pos) -> bool:
        if not (self._editor_mode and self._view_mode == "3d"
                and self._editor_handle_hit_test is not None):
            return False
        try:
            return bool(self._editor_handle_hit_test(float(pos.x()), float(pos.y())))
        except Exception:
            return False

    def _apply_editor_cursor(self, state: str) -> None:
        """Set the viewport cursor. Used for both editor-mode marker
        dragging (``"open"`` hovering a marker, ``"closed"`` while
        dragging one) and for the top-right legend chip (``"pointing"``
        hovering a clickable row). ``"default"`` resets to the inherited
        cursor. A no-op when unchanged so per-move calls don't churn."""
        if (state == "default"
                and (self._editor_mode or self._punch_mode)
                and self._armed_marker is not None):
            state = "armed:" + self._armed_marker[0]
        if state == self._editor_cursor_state:
            return
        self._editor_cursor_state = state
        if state.startswith("armed:"):
            role, color = self._armed_marker
            self.setCursor(_marker_drop_cursor(
                color, role != "SINK", self.devicePixelRatioF(),
                via=(role == "VIA")))
        elif state == "open":
            self.setCursor(Qt.OpenHandCursor)
        elif state == "closed":
            self.setCursor(Qt.ClosedHandCursor)
        elif state == "pointing":
            self.setCursor(Qt.PointingHandCursor)
        else:
            self.unsetCursor()

    def set_editor_selection_bbox(self, bbox) -> None:
        """Set (or clear, with ``None``) the single component bounding box
        drawn as the editor-mode yellow selection box. ``bbox`` is
        ``(x0, y0, x1, y1)`` in world mm. Thin wrapper over
        :meth:`set_editor_selection_bboxes` for single-selection callers."""
        self.set_editor_selection_bboxes([] if bbox is None else [bbox])

    def set_editor_selection_bboxes(self, bboxes) -> None:
        """Set the component bounding boxes drawn as editor-mode yellow
        selection boxes - one per multi-selected component, or empty to
        clear. Each is ``(x0, y0, x1, y1)`` in world mm. A no-op when
        unchanged so the per-render push does not trigger a redundant
        repaint."""
        new = [tuple(float(v) for v in b) for b in (bboxes or [])]
        if new == self._editor_selection_bboxes:
            return
        self._editor_selection_bboxes = new
        self.update()

    def set_primitive_selection_outline(self, rings) -> None:
        """Set (or clear, with ``None``) the dashed-yellow outline drawn
        over a click-selected copper primitive. ``rings`` is a list of
        closed rings, each a list of ``(x_mm, y_mm)`` world-mm tuples.
        No-op when unchanged so a redundant push doesn't repaint."""
        if rings is None:
            new = None
        else:
            new = [[(float(x), float(y)) for x, y in ring] for ring in rings]
        if new == self._primitive_selection_rings:
            return
        self._primitive_selection_rings = new
        # Flattened copy for the per-frame draw: a Tab-expanded selection
        # can outline a whole net (thousands of rings), too many to project
        # one point at a time in Python every repaint.
        kept = [r for r in (new or []) if len(r) >= 2]
        if kept:
            self._primitive_selection_xy = np.array(
                [p for r in kept for p in r], dtype=np.float64)
            self._primitive_selection_starts = np.cumsum(
                [0] + [len(r) for r in kept[:-1]], dtype=np.int64)
        else:
            self._primitive_selection_xy = None
            self._primitive_selection_starts = None
        self.update()

    def set_mesh_failure_outline(self, rings) -> None:
        """Set (or clear, with ``None``) red dashed rings around copper
        polygons that could not be meshed. Same ring format as
        :meth:`set_primitive_selection_outline`."""
        if rings is None:
            new = None
        else:
            new = [[(float(x), float(y)) for x, y in ring] for ring in rings]
        if new == self._mesh_failure_rings:
            return
        self._mesh_failure_rings = new
        self.update()

    def set_pending_links(self, links) -> None:
        """Set (or clear, with ``None`` / empty) the unsolved SERIES links:
        a dashed amber line between the two sides of a part set up as a
        series element (e.g. a FET modelled as switched on) that no solve has
        included yet, with a small ring on each of its pads and a label.

        Each link is ``{"a": [(x, y, z), ...], "b": [...], "label": str}`` in
        world mm - ``a`` / ``b`` are the pads of each side. No-op when
        unchanged so a redundant push doesn't repaint."""
        new = None
        if links:
            new = [{"a": [tuple(map(float, p)) for p in ln.get("a") or ()],
                    "b": [tuple(map(float, p)) for p in ln.get("b") or ()],
                    "label": str(ln.get("label") or "")}
                   for ln in links if ln.get("a") and ln.get("b")] or None
        if new == self._pending_links:
            return
        self._pending_links = new
        self.update()

    def _draw_pending_links(self, painter: QPainter) -> None:
        """Dashed amber link per unsolved SERIES part (see
        :meth:`set_pending_links`), drawn centroid to centroid of its two
        sides, with each pad ringed and the label at the midpoint."""
        links = self._pending_links
        if not links:
            return
        painter.save()
        color = QColor("#ffb300")
        line_pen = QPen(color)
        line_pen.setWidthF(2.0)
        line_pen.setStyle(Qt.DashLine)
        line_pen.setCosmetic(True)
        ring_pen = QPen(color)
        ring_pen.setWidthF(1.5)
        ring_pen.setCosmetic(True)

        def _screen(pts):
            out = []
            for x, y, z in pts:
                px, py = self.world_to_screen(x, y, z)
                if px > -1e8 and py > -1e8:
                    out.append((px, py))
            return out

        for ln in links:
            a, b = _screen(ln["a"]), _screen(ln["b"])
            if not a or not b:
                continue
            ax = sum(p[0] for p in a) / len(a)
            ay = sum(p[1] for p in a) / len(a)
            bx = sum(p[0] for p in b) / len(b)
            by = sum(p[1] for p in b) / len(b)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(ring_pen)
            for px, py in a + b:
                painter.drawEllipse(QPointF(px, py), 5.0, 5.0)
            painter.setPen(line_pen)
            painter.drawLine(QPointF(ax, ay), QPointF(bx, by))
            if ln["label"]:
                painter.setPen(color)
                painter.drawText(QPointF((ax + bx) / 2 + 8,
                                         (ay + by) / 2 - 8), ln["label"])
        painter.restore()

    def set_series_links(self, links) -> None:
        """Set (or clear, with ``None`` / empty) the dashed links that pair
        the two sides of each SERIES part, so neighbouring series parts
        don't read as one blob of green squares.

        Each link is ``((x1, y1, z1), (x2, y2, z2), color)`` in world mm -
        the centroids of the P-side and N-side markers. Drawn before the
        markers, so the squares cover the line ends. No-op when unchanged."""
        new = None
        if links:
            new = [(tuple(map(float, a)), tuple(map(float, b)), str(c))
                   for a, b, c in links] or None
        if new == self._series_links:
            return
        self._series_links = new
        self.update()

    def _draw_series_links(self, painter: QPainter) -> None:
        """Dashed link per SERIES part (see :meth:`set_series_links`): a
        dark solid under-stroke so it reads on any copper colour, then the
        marker-green dashes on top."""
        links = self._series_links
        if not links:
            return
        painter.save()
        under_pen = QPen(QColor(0, 0, 0, 170))
        under_pen.setWidthF(3.5)
        under_pen.setCosmetic(True)
        under_pen.setCapStyle(Qt.FlatCap)
        dash_pen = QPen()
        dash_pen.setWidthF(2.0)
        dash_pen.setCosmetic(True)
        dash_pen.setCapStyle(Qt.FlatCap)
        dash_pen.setDashPattern([3.0, 2.0])
        for a, b, color in links:
            ax, ay = self.world_to_screen(*a)
            bx, by = self.world_to_screen(*b)
            if ax <= -1e8 or ay <= -1e8 or bx <= -1e8 or by <= -1e8:
                continue
            p1, p2 = QPointF(ax, ay), QPointF(bx, by)
            painter.setPen(under_pen)
            painter.drawLine(p1, p2)
            dash_pen.setColor(QColor(color))
            painter.setPen(dash_pen)
            painter.drawLine(p1, p2)
        painter.restore()

    def set_roi_highlights(self, items) -> None:
        """Set (or clear, with ``None``) the Copper ROI suggestions drawn
        over the heatmap. Each item is a dict with ``kind`` ("widen" - an
        open polyline along the copper edge, in ``coords``; "parallel" -
        closed outlines of a region, in ``rings``; "via" - a point),
        ``x`` / ``y`` (the label anchor), ``rank`` (1-based, drawn as the
        label), ``selected`` and ``blocked``."""
        self._roi_highlights = list(items) if items else None
        self.update()

    def set_measurement_line(self, x0: float, y0: float,
                              x1: float, y1: float, cut: bool = False) -> None:
        """Show a thin white line from world-mm ``(x0, y0)`` to ``(x1, y1)``.
        Drawn on top of every other overlay (markers / chips). Used by
        the host's Shift-drag voltage-difference tool."""
        self._measurement_line = (float(x0), float(y0),
                                  float(x1), float(y1))
        self._measurement_cut = bool(cut)
        self.update()

    def clear_measurement_line(self) -> None:
        if self._measurement_line is not None:
            self._measurement_line = None
            self.update()

    def set_current_cuts(self, cuts: list[dict] | None) -> None:
        """Set (or clear, with ``None``) the current cuts drawn over the
        board. Each is a dict with ``a`` / ``b`` (world-mm ends) and
        ``lines``, the label as ``(text, warn)`` rows. Positive current is
        drawn as an arrow to the right of ``a`` -> ``b``."""
        cuts = list(cuts) if cuts else None
        if cuts != self._current_cuts:
            self._current_cuts = cuts
            self.update()

    # ------------------------------------------------------------------
    # Coord transforms (logical pixels → world mm and back)
    # ------------------------------------------------------------------

    def screen_to_world(self, x_px: float, y_px: float) -> tuple[float, float]:
        """Convert a widget-local pixel position to world mm. ``y_px`` is
        Qt-style top-down; we flip to mm-style bottom-up internally.

        In 2D this is the orthographic-projection inverse. In 3D, where a
        single screen pixel corresponds to a whole world-space ray, the
        return value is the ray's intersection with the z=0 plane - use
        :meth:`screen_to_world_at_z` to pick a different z (e.g. an inner
        layer's stackup height) so the cursor lands on the copper the
        user is actually looking at."""
        if self._view_mode == "3d":
            return self.screen_to_world_at_z(x_px, y_px, 0.0)
        cx, cy = self._view_center_x, self._view_center_y
        mpp = self._mm_per_pixel
        wx = cx + (x_px - self.width() * 0.5) * mpp * self._x_direction
        wy = cy - (y_px - self.height() * 0.5) * mpp
        return wx, wy

    def screen_to_world_at_z(self, x_px: float, y_px: float,
                               z_world: float) -> tuple[float, float]:
        """Unproject a widget-local pixel to the world-space (x, y) where
        the camera ray meets the plane z = ``z_world``.

        In 2D mode the z plane is irrelevant - returns the same
        coordinates as :meth:`screen_to_world` would. In 3D mode the
        ray is built from the inverse MVP (so ``z_world`` is in the
        same un-exaggerated mm as the host's stackup z values; the
        vertical-exaggeration scale baked into the MVP cancels out on
        inversion). If the ray is parallel to the requested plane the
        far-plane unprojection is returned as a graceful fallback.
        """
        if self._view_mode != "3d":
            return self.screen_to_world(x_px, y_px)
        w_px = max(1, self.width())
        h_px = max(1, self.height())
        ndc_x = 2.0 * float(x_px) / w_px - 1.0
        ndc_y = 1.0 - 2.0 * float(y_px) / h_px
        mvp = self._current_mvp()
        inv, ok = mvp.inverted()
        if not ok:
            return 0.0, 0.0

        def _unproject(ndc_z: float) -> tuple[float, float, float]:
            # QMatrix4x4 has no QVector4D multiply; do the dot products
            # manually (same pattern as world_to_screen).
            r0 = inv.row(0); r1 = inv.row(1)
            r2 = inv.row(2); r3 = inv.row(3)
            x = (r0.x() * ndc_x + r0.y() * ndc_y
                 + r0.z() * ndc_z + r0.w())
            y = (r1.x() * ndc_x + r1.y() * ndc_y
                 + r1.z() * ndc_z + r1.w())
            z = (r2.x() * ndc_x + r2.y() * ndc_y
                 + r2.z() * ndc_z + r2.w())
            w = (r3.x() * ndc_x + r3.y() * ndc_y
                 + r3.z() * ndc_z + r3.w())
            if abs(w) < 1e-12:
                w = 1e-12
            return x / w, y / w, z / w

        ox, oy, oz = _unproject(-1.0)   # near
        fx, fy, fz = _unproject(1.0)    # far
        dz = fz - oz
        if abs(dz) < 1e-9:
            return fx, fy
        t = (float(z_world) - oz) / dz
        wx = ox + t * (fx - ox)
        wy = oy + t * (fy - oy)
        return wx, wy

    def last_hover_pixel(self) -> tuple[float, float]:
        """Most recent mouse-move pixel position in widget-local logical
        coordinates. Lets the host re-unproject the cursor against an
        arbitrary z (per-layer ray picking) without re-fielding the
        mouse event itself."""
        return self._last_hover_pixel

    def set_last_hover_pixel(self, x_px: float, y_px: float) -> None:
        """Seed the last-hover pixel from outside the move-event path -
        used when the host wants to synthesize a hover without a real
        mouse event (e.g. on toggling the cursor tooltip on)."""
        self._last_hover_pixel = (float(x_px), float(y_px))

    def world_to_screen(self, wx: float, wy: float,
                        wz: float = 0.0) -> tuple[float, float]:
        """Project a world-space point (mm) to widget-pixel coords.

        In 2D mode ``wz`` is ignored. In 3D mode the point is run
        through the current MVP (including the vertical-exaggeration
        scale) and undergoes perspective divide. Points behind the
        camera return a far-off-screen sentinel so caller clipping
        skips them naturally.
        """
        if self._view_mode == "3d":
            mvp = self._current_mvp()
            # PySide6's QMatrix4x4 doesn't expose ``__mul__`` for
            # QVector4D, so do the row-by-row dot product manually to
            # get clip-space coords (we need ``w`` for the
            # behind-camera test, which ``map(QVector3D)`` swallows).
            x = float(wx); y = float(wy); z = float(wz)
            r0 = mvp.row(0); r1 = mvp.row(1); r3 = mvp.row(3)
            cx = r0.x()*x + r0.y()*y + r0.z()*z + r0.w()
            cy = r1.x()*x + r1.y()*y + r1.z()*z + r1.w()
            cw = r3.x()*x + r3.y()*y + r3.z()*z + r3.w()
            if cw <= 1e-6:
                return -1e9, -1e9
            ndc_x = cx / cw
            ndc_y = cy / cw
            x_px = (ndc_x + 1.0) * 0.5 * self.width()
            y_px = (1.0 - ndc_y) * 0.5 * self.height()
            return x_px, y_px
        # 2D orthographic.
        cx, cy = self._view_center_x, self._view_center_y
        mpp = self._mm_per_pixel
        x_px = self.width() * 0.5 + (wx - cx) * self._x_direction / mpp
        y_px = self.height() * 0.5 - (wy - cy) / mpp
        return x_px, y_px

    def _project_points_screen(
        self, xs: np.ndarray, ys: np.ndarray,
        zs: np.ndarray | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Vectorised :meth:`world_to_screen` for a whole point array.

        Same formula per point - 2D affine, or one MVP matmul + perspective
        divide in 3D - so results match ``world_to_screen`` element-for-element.
        Behind-camera points (3D) get the ``-1e9`` sentinel so viewport culling
        drops them. Used by ``_draw_markers`` to project + cull thousands of
        via/PTH markers in numpy instead of a per-marker Python call (and to
        build the 3D MVP once per group rather than once per marker)."""
        xs = np.asarray(xs, dtype=np.float64)
        ys = np.asarray(ys, dtype=np.float64)
        w = float(self.width())
        h = float(self.height())
        if self._view_mode == "3d":
            zs = (np.zeros_like(xs) if zs is None
                  else np.asarray(zs, dtype=np.float64))
            mvp = self._current_mvp()
            r0, r1, r3 = mvp.row(0), mvp.row(1), mvp.row(3)
            cx = r0.x() * xs + r0.y() * ys + r0.z() * zs + r0.w()
            cy = r1.x() * xs + r1.y() * ys + r1.z() * zs + r1.w()
            cw = r3.x() * xs + r3.y() * ys + r3.z() * zs + r3.w()
            behind = cw <= 1e-6
            cw_safe = np.where(behind, 1.0, cw)
            x_px = (cx / cw_safe + 1.0) * 0.5 * w
            y_px = (1.0 - cy / cw_safe) * 0.5 * h
            return (np.where(behind, -1e9, x_px),
                    np.where(behind, -1e9, y_px))
        cx0, cy0 = self._view_center_x, self._view_center_y
        mpp = self._mm_per_pixel
        return (w * 0.5 + (xs - cx0) / (mpp * self._x_direction),
                h * 0.5 - (ys - cy0) / mpp)

    # ------------------------------------------------------------------
    # QOpenGLWidget lifecycle
    # ------------------------------------------------------------------

    def initializeGL(self) -> None:
        self._frame_dirty = True   # fresh context: nothing kept to reuse
        # Re-entering initializeGL means Qt recreated the GL context (reparent
        # to a new top-level, driver reset, …). Every VBO/IBO/VAO built by the
        # previous context is gone, but the host-set ``_n_*`` vertex counts
        # survive - so without this guard paintGL would draw against the fresh,
        # never-allocated buffers built below (garbage or a crash). Drop the
        # counts whose data was already consumed by the old context's upload;
        # any batch still holding a pending array re-uploads through the normal
        # flush into the new context. Also re-query the per-context renderbuffer
        # limit cached by _ensure_ss_fbos.
        if self._gl_initialized:
            self._reset_gpu_state_for_new_context()
        self._max_renderbuffer_size = None
        # Background colour - the bare-substrate look outside the mesh.
        GL.glClearColor(self._bg_r, self._bg_g, self._bg_b, 1.0)
        # Build & link the shader program.
        prog = QOpenGLShaderProgram()
        prog.addShaderFromSourceCode(QOpenGLShader.Vertex, _VERTEX_SHADER_SRC)
        prog.addShaderFromSourceCode(QOpenGLShader.Fragment,
                                      _FRAGMENT_SHADER_SRC)
        if not prog.link():
            log = prog.log()
            raise RuntimeError(f"GLMeshViewer: shader link failed: {log}")
        self._program = prog
        self._u_mvp_loc = prog.uniformLocation("u_mvp")
        self._u_levels_loc = prog.uniformLocation("u_levels")
        self._u_isotherms_loc = prog.uniformLocation("u_isotherms")
        self._u_iso_width_loc = prog.uniformLocation("u_iso_width")
        self._u_cmap_loc = prog.uniformLocation("u_cmap")
        self._u_relief_loc = prog.uniformLocation("u_relief")
        self._u_z_pivot_loc = prog.uniformLocation("u_z_pivot")
        self._u_z_scale_loc = prog.uniformLocation("u_z_scale")
        self._u_alpha_pass_loc = prog.uniformLocation("u_alpha_pass")

        # VAO + VBOs. We allocate Qt wrappers (cleanup at destruction)
        # and use raw GL calls through them for the actual data uploads.
        self._vao = QOpenGLVertexArrayObject()
        self._vao.create()
        self._pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._pos_vbo.create()
        self._val_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._val_vbo.create()
        self._alpha_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._alpha_vbo.create()
        self._neutral_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._neutral_vbo.create()
        self._ibo = QOpenGLBuffer(QOpenGLBuffer.IndexBuffer)
        self._ibo.create()

        # 1-D colormap texture. We make a placeholder grayscale until
        # set_colormap is called by the host.
        self._cmap_tex = QOpenGLTexture(QOpenGLTexture.Target1D)
        self._cmap_tex.setMinificationFilter(QOpenGLTexture.Linear)
        self._cmap_tex.setMagnificationFilter(QOpenGLTexture.Linear)
        self._cmap_tex.setWrapMode(QOpenGLTexture.ClampToEdge)
        self._cmap_tex.setSize(256)
        self._cmap_tex.setFormat(QOpenGLTexture.RGBA8_UNorm)
        self._cmap_tex.allocateStorage(QOpenGLTexture.RGBA, QOpenGLTexture.UInt8)
        placeholder = np.tile(np.linspace(0, 255, 256, dtype=np.uint8)[:, None],
                              (1, 4))
        placeholder[:, 3] = 255
        self._cmap_tex.setData(0, QOpenGLTexture.RGBA, QOpenGLTexture.UInt8,
                                placeholder.tobytes())

        # Line / outline shader program - vec2 position + vec3 colour,
        # MVP-transformed, no texture lookup. Used for per-layer copper
        # outlines drawn on top of the heatmap mesh.
        line_prog = QOpenGLShaderProgram()
        line_prog.addShaderFromSourceCode(QOpenGLShader.Vertex,
                                            _LINE_VERTEX_SHADER_SRC)
        line_prog.addShaderFromSourceCode(QOpenGLShader.Fragment,
                                            _LINE_FRAGMENT_SHADER_SRC)
        if not line_prog.link():
            log = line_prog.log()
            raise RuntimeError(f"GLMeshViewer: line shader link failed: {log}")
        self._line_program = line_prog
        self._line_u_mvp_loc = line_prog.uniformLocation("u_mvp")
        self._line_vao = QOpenGLVertexArrayObject()
        self._line_vao.create()
        self._line_pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._line_pos_vbo.create()
        self._line_col_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._line_col_vbo.create()

        # Overlay shader - same MVP-only transform as the line shader, but
        # the per-vertex colour carries alpha so Board Features rows can
        # fade out without disturbing any other batch.
        overlay_prog = QOpenGLShaderProgram()
        overlay_prog.addShaderFromSourceCode(QOpenGLShader.Vertex,
                                             _OVERLAY_VERTEX_SHADER_SRC)
        overlay_prog.addShaderFromSourceCode(QOpenGLShader.Fragment,
                                             _OVERLAY_FRAGMENT_SHADER_SRC)
        if not overlay_prog.link():
            log = overlay_prog.log()
            raise RuntimeError(
                f"GLMeshViewer: overlay shader link failed: {log}")
        self._overlay_program = overlay_prog
        self._overlay_u_mvp_loc = overlay_prog.uniformLocation("u_mvp")

        # Thick-line program for the outline batch - a geometry shader
        # widens each GL_LINES segment into a constant-pixel-width quad.
        # Separate from the flat line program because a `layout(lines)`
        # geometry shader only accepts line primitives, while the line
        # program is also used for triangle batches (board outline, etc.).
        thick_prog = QOpenGLShaderProgram()
        thick_prog.addShaderFromSourceCode(QOpenGLShader.Vertex,
                                           _THICK_LINE_VERTEX_SHADER_SRC)
        thick_prog.addShaderFromSourceCode(QOpenGLShader.Geometry,
                                           _THICK_LINE_GEOMETRY_SHADER_SRC)
        thick_prog.addShaderFromSourceCode(QOpenGLShader.Fragment,
                                           _THICK_LINE_FRAGMENT_SHADER_SRC)
        if not thick_prog.link():
            log = thick_prog.log()
            raise RuntimeError(
                f"GLMeshViewer: thick-line shader link failed: {log}")
        self._thick_line_program = thick_prog
        self._thick_u_mvp_loc = thick_prog.uniformLocation("u_mvp")
        self._thick_u_viewport_loc = thick_prog.uniformLocation("u_viewport")
        self._thick_u_half_px_loc = thick_prog.uniformLocation("u_half_px")
        self._thick_u_levels_loc = thick_prog.uniformLocation("u_levels")
        self._thick_u_relief_loc = thick_prog.uniformLocation("u_relief")
        self._thick_u_z_pivot_loc = thick_prog.uniformLocation("u_z_pivot")
        self._thick_u_z_scale_loc = thick_prog.uniformLocation("u_z_scale")
        self._line_relief_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._line_relief_vbo.create()

        # Via cylinder VAO/VBOs - share the line shader.
        self._cyl_vao = QOpenGLVertexArrayObject()
        self._cyl_vao.create()
        self._cyl_pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._cyl_pos_vbo.create()
        self._cyl_col_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._cyl_col_vbo.create()

        # Current-arrow VAO/VBOs - share the line shader.
        self._arrow_vao = QOpenGLVertexArrayObject()
        self._arrow_vao.create()
        self._arrow_pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._arrow_pos_vbo.create()
        self._arrow_col_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._arrow_col_vbo.create()

        # Relief-pole centre-line VAO/VBOs - share the line shader.
        self._pole_vao = QOpenGLVertexArrayObject()
        self._pole_vao.create()
        self._pole_pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._pole_pos_vbo.create()
        self._pole_col_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._pole_col_vbo.create()

        # Editor-grid VAO/VBOs - share the line shader. Rebuilt every
        # frame from the current view (a few hundred vertices at most).
        self._grid_vao = QOpenGLVertexArrayObject()
        self._grid_vao.create()
        self._grid_pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._grid_pos_vbo.create()
        self._grid_col_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._grid_col_vbo.create()

        # Stub-copper VAO/VBOs - share the line shader.
        self._stub_vao = QOpenGLVertexArrayObject()
        self._stub_vao.create()
        self._stub_pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._stub_pos_vbo.create()
        self._stub_col_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._stub_col_vbo.create()

        # Series-bar VAO/VBOs - share the line shader.
        self._sbar_vao = QOpenGLVertexArrayObject()
        self._sbar_vao.create()
        self._sbar_pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._sbar_pos_vbo.create()
        self._sbar_col_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._sbar_col_vbo.create()

        # Board-outline VAO/VBOs - share the line shader.
        self._bdrl_vao = QOpenGLVertexArrayObject()
        self._bdrl_vao.create()
        self._bdrl_pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._bdrl_pos_vbo.create()
        self._bdrl_col_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._bdrl_col_vbo.create()

        # Overlay-fill VAO/VBOs - share the line shader.
        self._ovl_vao = QOpenGLVertexArrayObject()
        self._ovl_vao.create()
        self._ovl_pos_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._ovl_pos_vbo.create()
        self._ovl_col_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        self._ovl_col_vbo.create()

        # Per-layer copper program + VAO. The vertex buffers themselves are
        # created per layer as geometry arrives.
        copper_prog = QOpenGLShaderProgram()
        copper_prog.addShaderFromSourceCode(QOpenGLShader.Vertex,
                                            _COPPER_VERTEX_SHADER_SRC)
        copper_prog.addShaderFromSourceCode(QOpenGLShader.Fragment,
                                            _COPPER_FRAGMENT_SHADER_SRC)
        if not copper_prog.link():
            log = copper_prog.log()
            raise RuntimeError(
                f"GLMeshViewer: copper shader link failed: {log}")
        self._copper_program = copper_prog
        self._copper_u_mvp_loc = copper_prog.uniformLocation("u_mvp")
        self._copper_u_z_loc = copper_prog.uniformLocation("u_z")
        self._copper_u_color_loc = copper_prog.uniformLocation("u_color")
        self._copper_vao = QOpenGLVertexArrayObject()
        self._copper_vao.create()
        self._lit.init_gl()        # FYTA

        # Supersampling (SSAA) downsample shader - a textured fullscreen
        # triangle that resolves the oversized offscreen buffer into the
        # widget. An empty VAO satisfies the core-profile rule that a VAO
        # be bound for any draw; the triangle's three vertices come from
        # gl_VertexID, so no VBO is attached.
        ss_prog = QOpenGLShaderProgram()
        ss_prog.addShaderFromSourceCode(QOpenGLShader.Vertex,
                                        _SS_BLIT_VERTEX_SHADER_SRC)
        ss_prog.addShaderFromSourceCode(QOpenGLShader.Fragment,
                                        _SS_BLIT_FRAGMENT_SHADER_SRC)
        if not ss_prog.link():
            log = ss_prog.log()
            raise RuntimeError(
                f"GLMeshViewer: SSAA blit shader link failed: {log}")
        self._ss_blit_program = ss_prog
        self._ss_blit_u_tex_loc = ss_prog.uniformLocation("u_tex")
        self._ss_blit_vao = QOpenGLVertexArrayObject()
        self._ss_blit_vao.create()

        # GL marker pass - instanced SDF glyphs, depth-tested against the
        # scene. A link failure is not fatal: the QPainter glyphs (always on
        # top) take over.
        mk_prog = QOpenGLShaderProgram()
        mk_prog.addShaderFromSourceCode(QOpenGLShader.Vertex,
                                        _MARKER_VERTEX_SHADER_SRC)
        mk_prog.addShaderFromSourceCode(QOpenGLShader.Fragment,
                                        _MARKER_FRAGMENT_SHADER_SRC)
        if mk_prog.link():
            self._marker_program = mk_prog
            for name in ("mvp", "inv_mvp", "viewport", "dev_viewport", "px",
                         "occlude", "persp", "near", "far", "tol"):
                setattr(self, f"_mk_u_{name}_loc",
                        mk_prog.uniformLocation(f"u_{name}"))
            self._marker_vao = QOpenGLVertexArrayObject()
            self._marker_vao.create()
            self._marker_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
            self._marker_vbo.setUsagePattern(QOpenGLBuffer.DynamicDraw)
            self._marker_vbo.create()
        else:
            logging.getLogger(__name__).warning(
                "GL marker shader failed to link; markers draw on top "
                "via QPainter. %s", mk_prog.log())
            self._marker_program = None

        self._gl_initialized = True

    def _reset_gpu_state_for_new_context(self) -> None:
        """Zero the vertex counts of every batch whose CPU-side pending array
        was already consumed by a previous GL context's upload.

        Called from :meth:`initializeGL` on a context recreation. The batch's
        VBO is gone with the old context; with no pending array to re-upload,
        the only safe state is "empty" so paintGL skips it until the host
        pushes fresh geometry. Batches that still hold a pending array are left
        untouched - the flush re-uploads them into the new context.

        This makes the scene survive a context loss as *blank until the next
        push* rather than fully re-rendering the last data; full survival would
        require retaining every last-uploaded array (see code review 3.14) and
        is deferred while the viewer is never reparented in practice."""
        if self._pending_positions is None:
            self._n_indices = 0
            self._n_vertices = 0
        if self._pending_alpha is None:
            self._n_alpha = 0
        if self._pending_neutral is None:
            self._n_neutral = 0
        if self._pending_line_positions is None:
            self._n_line_vertices = 0
        if self._pending_line_relief is None:
            self._n_line_relief = 0
        if self._pending_cyl_positions is None:
            self._n_cyl_vertices = 0
        if self._pending_arrow_positions is None:
            self._n_arrow_vertices = 0
        if self._pending_pole_positions is None:
            self._n_pole_vertices = 0
        if self._pending_stub_positions is None:
            self._n_stub_vertices = 0
        if self._pending_sbar_positions is None:
            self._n_sbar_vertices = 0
            self._n_sbar_under_vertices = 0
        if self._pending_bdrl_positions is None:
            self._n_bdrl_vertices = 0
        if self._pending_ovl_positions is None:
            self._n_ovl_vertices = 0
            self._n_ovl_under_vertices = 0
            self._n_ovl_veil_vertices = 0
        # Copper buffers died with the old context. Forget the uploaded ones
        # so the host (which asks has_copper_geometry before each refresh)
        # hands them over again; ones still pending upload just need a VBO.
        self._copper_trash.clear()
        for key in list(self._copper_bufs):
            buf = self._copper_bufs[key]
            buf["vbo"] = None
            if buf.get("pending") is None:
                del self._copper_bufs[key]
        self._lit.context_lost()   # FYTA

    def update(self, *args) -> None:  # noqa: D401 (Qt override)
        """Ask for a redraw, marking the frame as needing a real render
        (see ``_frame_dirty`` in ``__init__``)."""
        self._frame_dirty = True
        super().update(*args)

    # Events after which the kept framebuffer may be stale or gone.
    _FRAME_INVALIDATING_EVENTS = tuple(
        t for t in (getattr(QEvent.Type, n, None) for n in (
            "Show", "Resize", "ScreenChangeInternal", "WindowChangeInternal",
            "DevicePixelRatioChange", "PaletteChange", "StyleChange"))
        if t is not None)

    def event(self, e) -> bool:  # noqa: N802 (Qt override)
        if e.type() in self._FRAME_INVALIDATING_EVENTS:
            self._frame_dirty = True
        return super().event(e)

    def resizeGL(self, w: int, h: int) -> None:
        self._frame_dirty = True
        # Use device pixels for the GL viewport on Hi-DPI displays.
        dpr = self.devicePixelRatio()
        GL.glViewport(0, 0, int(w * dpr), int(h * dpr))
        # Resize doesn't change centre/scale - that's the CAD-style fixed
        # zoom; the visible area grows or shrinks instead. Host can call
        # fit_to_data if it wants a re-fit.
        self.viewChanged.emit()

    def paintGL(self) -> None:
        # Nothing changed since the last frame - this paint is Qt
        # re-exposing the area under a child overlay widget. The kept
        # framebuffer (PartialUpdate) already holds the right image.
        if not self._frame_dirty:
            return
        # Cleared before rendering so an update() raised mid-frame (e.g.
        # by the overlay pass) still gets its own frame.
        self._frame_dirty = False
        # Reset the GL state the previous frame's QPainter overlay pass may
        # have left behind. QPainter on a QOpenGLWidget renders through the
        # GL paint engine, which - on some drivers - leaves GL_SCISSOR_TEST
        # enabled (clipped to the last thing it drew) and the colour/depth
        # write masks altered when it ends. That state is global to the
        # context and survives into this paintGL, so the next glClear and
        # every draw get clipped/masked to a stale rect, leaving the frame
        # partially updated ("transformed/illegible") until enough repaints
        # (e.g. dragging the mouse) happen to scrub in every region. Drivers
        # that scrub this state on QPainter.end() never show it - hence it
        # only reproduces on some machines. Reset before we touch the
        # framebuffer so glClear and the depth-sorted passes start clean.
        # See https://github.com/anarthrous-eda/FYPA/issues/1
        GL.glDisable(GL.GL_SCISSOR_TEST)
        GL.glDisable(GL.GL_STENCIL_TEST)
        GL.glColorMask(GL.GL_TRUE, GL.GL_TRUE, GL.GL_TRUE, GL.GL_TRUE)
        GL.glDepthMask(GL.GL_TRUE)
        # Render straight to the widget's framebuffer, unless supersampling
        # is enabled AND its offscreen buffers are available this frame -
        # then render oversized and downsample. The QPainter overlay pass
        # always runs last, at native resolution, so text / markers / chips
        # stay crisp regardless of the supersample factor.
        supersampled = (self._supersample
                        and self._ss_blit_program is not None
                        and self._ensure_ss_fbos())
        if supersampled:
            self._render_scene_supersampled()
        else:
            if self._ss_resolve_fbo is not None:
                self._release_ss_fbos()
            self._render_scene()
        # Markers. With see-through copper on screen they are drawn into
        # their own layer (occluded by opaque copper only, with the see-
        # through copper above each one laid over it); otherwise straight
        # into the widget, depth-tested against the scene left there.
        self._mk_layer_ready = False
        self._mk_inst = (self._build_marker_instances()
                         if self._marker_program is not None else None)
        has_markers = self._mk_inst is not None and self._mk_inst.shape[0] > 0
        need_depth = has_markers and self._markers_need_depth()
        if need_depth and self._has_see_through_copper():
            self._mk_layer_ready = self._render_marker_layer(self._mk_inst)
        elif self._mk_resolve_fbo is not None:
            self._release_marker_fbos()
        if need_depth and supersampled and not self._mk_layer_ready:
            self._render_scene_depth_only()
        # Overlays (markers + text chips) drawn via QPainter - works on
        # the QOpenGLWidget because QPainter uses the GL paint engine.
        # MUST be called outside the active program's bind to avoid
        # state corruption from the painter. The markers themselves are
        # drawn in GL from inside that pass (native painting), depth-tested
        # against the scene depth left in the widget framebuffer.
        self._draw_overlays()

    def _render_scene_depth_only(self) -> None:
        """Re-render the scene into the widget framebuffer with colour
        writes off, so its depth buffer holds the scene for the GL marker
        pass. Only needed after a supersampled frame: that scene's depth
        lives in the oversized multisample FBO, which can't be scaled into
        the widget's (multisample) buffer by a blit."""
        dpr = self.devicePixelRatio()
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER,
                             int(self.defaultFramebufferObject()))
        GL.glViewport(0, 0, max(1, int(self.width() * dpr)),
                      max(1, int(self.height() * dpr)))
        GL.glColorMask(GL.GL_FALSE, GL.GL_FALSE, GL.GL_FALSE, GL.GL_FALSE)
        try:
            self._render_scene()
        finally:
            GL.glColorMask(GL.GL_TRUE, GL.GL_TRUE, GL.GL_TRUE, GL.GL_TRUE)

    def _render_scene_supersampled(self) -> None:
        """Render the scene oversized into the MSAA supersample FBO, then
        resolve and box-downsample it into the widget's framebuffer.

        Assumes :meth:`_ensure_ss_fbos` has just returned ``True``."""
        sw, sh = self._ss_fbo_size
        default_fbo = self.defaultFramebufferObject()
        # 1. Draw the scene into the oversized multisample FBO.
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._ss_ms_fbo.handle())
        GL.glViewport(0, 0, sw, sh)
        self._render_scene()
        # 2. Resolve MSAA into a same-size single-sample texture FBO. A
        #    multisample buffer can't be blitted with scaling, so the
        #    resolve and the downscale have to be two separate steps.
        GL.glBindFramebuffer(GL.GL_READ_FRAMEBUFFER, self._ss_ms_fbo.handle())
        GL.glBindFramebuffer(GL.GL_DRAW_FRAMEBUFFER,
                             self._ss_resolve_fbo.handle())
        GL.glBlitFramebuffer(0, 0, sw, sh, 0, 0, sw, sh,
                             GL.GL_COLOR_BUFFER_BIT, GL.GL_NEAREST)
        # 3. Downsample the resolved buffer into the widget framebuffer
        #    with a textured fullscreen triangle. The resolve texture is
        #    LINEAR-filtered, so sampling it at the (smaller) widget
        #    resolution averages each 2x2 oversize block. A blit can't be
        #    used here - scaling into the widget's own multisample FBO is
        #    a GL error - but drawing a quad into it is ordinary rendering.
        dpr = self.devicePixelRatio()
        w = max(1, int(self.width() * dpr))
        h = max(1, int(self.height() * dpr))
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, default_fbo)
        GL.glViewport(0, 0, w, h)
        GL.glDisable(GL.GL_DEPTH_TEST)
        GL.glDisable(GL.GL_BLEND)
        self._ss_blit_program.bind()
        GL.glActiveTexture(GL.GL_TEXTURE0)
        GL.glBindTexture(GL.GL_TEXTURE_2D, self._ss_resolve_fbo.texture())
        self._ss_blit_program.setUniformValue(self._ss_blit_u_tex_loc, 0)
        self._ss_blit_vao.bind()
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, 3)
        self._ss_blit_vao.release()
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
        self._ss_blit_program.release()

    def _ensure_ss_fbos(self) -> bool:
        """Create or resize the offscreen supersample FBOs to match the
        current widget size. Returns ``True`` when a valid pair is ready
        to render into; ``False`` if supersampling can't run this frame
        (e.g. the oversized buffer would exceed the driver's renderbuffer
        limit, or allocation failed) so the caller falls back to a plain
        native-resolution paint.

        Called only from :meth:`paintGL`, so the GL context is current."""
        dpr = self.devicePixelRatio()
        w = max(1, int(self.width() * dpr))
        h = max(1, int(self.height() * dpr))
        sw, sh = w * self._SS_FACTOR, h * self._SS_FACTOR
        # GL_MAX_RENDERBUFFER_SIZE is a driver constant for the life of the
        # context, so query it once and cache rather than every SSAA frame.
        # Reset to None in initializeGL so a context recreation re-queries it.
        max_dim = getattr(self, "_max_renderbuffer_size", None)
        if max_dim is None:
            try:
                max_dim = int(GL.glGetIntegerv(GL.GL_MAX_RENDERBUFFER_SIZE))
            except Exception:
                max_dim = 0
            self._max_renderbuffer_size = max_dim
        if max_dim and (sw > max_dim or sh > max_dim):
            return False
        if (self._ss_ms_fbo is not None
                and self._ss_resolve_fbo is not None
                and self._ss_fbo_size == (sw, sh)):
            return True
        self._release_ss_fbos()
        ms_fmt = QOpenGLFramebufferObjectFormat()
        ms_fmt.setSamples(self._SS_SAMPLES)
        ms_fmt.setAttachment(QOpenGLFramebufferObject.Attachment.Depth)
        ms_fbo = QOpenGLFramebufferObject(sw, sh, ms_fmt)
        resolve_fbo = QOpenGLFramebufferObject(
            sw, sh, QOpenGLFramebufferObjectFormat())
        if not (ms_fbo.isValid() and resolve_fbo.isValid()):
            return False
        # The downsample samples the resolve texture with LINEAR filtering
        # to box-average each 2x2 block; clamp so edge texels don't wrap.
        GL.glBindTexture(GL.GL_TEXTURE_2D, resolve_fbo.texture())
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER,
                           GL.GL_LINEAR)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER,
                           GL.GL_LINEAR)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_S,
                           GL.GL_CLAMP_TO_EDGE)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_T,
                           GL.GL_CLAMP_TO_EDGE)
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
        self._ss_ms_fbo = ms_fbo
        self._ss_resolve_fbo = resolve_fbo
        self._ss_fbo_size = (sw, sh)
        return True

    def _release_ss_fbos(self) -> None:
        """Drop the offscreen supersample FBOs, freeing their GPU memory.
        Runs from the paint path only - releasing the last Python
        reference fires the QOpenGLFramebufferObject destructor, which
        needs a current GL context to delete its renderbuffers."""
        self._ss_ms_fbo = None
        self._ss_resolve_fbo = None
        self._ss_fbo_size = (0, 0)

    def _release_marker_fbos(self) -> None:
        """Drop the marker layer's FBOs (paint path only, as above)."""
        self._mk_ms_fbo = None
        self._mk_resolve_fbo = None
        self._mk_fbo_size = (0, 0)

    def _has_see_through_copper(self) -> bool:
        """Whether any copper drawn this frame is partly transparent - the
        rail mesh (per-vertex alpha) or a layer's all-copper colour."""
        if (self._mesh_alpha_partial and self._n_alpha > 0
                and self._n_alpha == self._n_vertices
                and self._mesh_has_visible()):
            return True
        return any(float(rgba[3]) < 0.999
                   for d in self._copper_draws
                   for rgba, _f, _c in d.passes)

    def _ensure_marker_fbos(self) -> bool:
        """Create or resize the marker layer's FBOs at the widget's device
        size: a multisample colour + depth target (same sample count as the
        widget, so occlusion edges antialias as the copper does) and a
        single-sample texture it resolves into for compositing."""
        dpr = self.devicePixelRatio()
        w = max(1, int(self.width() * dpr))
        h = max(1, int(self.height() * dpr))
        if (self._mk_ms_fbo is not None and self._mk_resolve_fbo is not None
                and self._mk_fbo_size == (w, h)):
            return True
        self._release_marker_fbos()
        ms_fmt = QOpenGLFramebufferObjectFormat()
        ms_fmt.setSamples(max(0, int(self.format().samples())))
        ms_fmt.setAttachment(QOpenGLFramebufferObject.Attachment.Depth)
        ms_fbo = QOpenGLFramebufferObject(w, h, ms_fmt)
        resolve_fbo = QOpenGLFramebufferObject(
            w, h, QOpenGLFramebufferObjectFormat())
        if not (ms_fbo.isValid() and resolve_fbo.isValid()):
            return False
        GL.glBindTexture(GL.GL_TEXTURE_2D, resolve_fbo.texture())
        for pname, val in ((GL.GL_TEXTURE_MIN_FILTER, GL.GL_NEAREST),
                           (GL.GL_TEXTURE_MAG_FILTER, GL.GL_NEAREST),
                           (GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE),
                           (GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)):
            GL.glTexParameteri(GL.GL_TEXTURE_2D, pname, val)
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
        self._mk_ms_fbo = ms_fbo
        self._mk_resolve_fbo = resolve_fbo
        self._mk_fbo_size = (w, h)
        return True

    def _render_marker_layer(self, inst: np.ndarray) -> bool:
        """Render the markers into their own layer, for frames where some
        copper is see-through. Returns ``False`` (caller falls back to the
        direct pass) when the FBOs can't be had.

        1. Depth of the scene's *opaque* copper only - see-through copper
           must not hide a marker outright the way it would in the scene's
           own depth buffer (rail mesh), nor be ignored (all-copper, which
           draws without depth in 2D).
        2. The markers, depth-tested against that and leaving their depth.
        3. The see-through copper again, depth-tested against the markers'
           depth so only copper above a marker passes, blended onto the
           marker colour alone (the layer's own alpha as coverage): each
           marker comes out as "that copper over the marker".
        The layer (premultiplied) is composited by _composite_marker_layer
        where the direct pass would draw; there, a fully covered marker
        pixel reads as copper-over-marker and the rest is untouched."""
        if self._ss_blit_program is None or not self._ensure_marker_fbos():
            return False
        w, h = self._mk_fbo_size
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._mk_ms_fbo.handle())
        GL.glViewport(0, 0, w, h)
        # 1. Opaque-only occluder depth (colour writes off; _render_scene
        #    clears depth, the colour is cleared to transparent below).
        GL.glColorMask(GL.GL_FALSE, GL.GL_FALSE, GL.GL_FALSE, GL.GL_FALSE)
        self._opaque_depth_only = True
        try:
            self._render_scene()
        finally:
            self._opaque_depth_only = False
            GL.glColorMask(GL.GL_TRUE, GL.GL_TRUE, GL.GL_TRUE, GL.GL_TRUE)
        GL.glClearColor(0.0, 0.0, 0.0, 0.0)
        GL.glClear(GL.GL_COLOR_BUFFER_BIT)
        # 2. Markers, writing their depth.
        self._draw_markers_gl(inst, fbo=int(self._mk_ms_fbo.handle()),
                              write_depth=True)
        # 3. See-through copper strictly above each marker. Colour:
        #    src (premultiplied) x marker coverage + dst x (1 - src alpha);
        #    the layer's alpha (marker coverage) is kept.
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._mk_ms_fbo.handle())
        GL.glViewport(0, 0, w, h)
        GL.glEnable(GL.GL_DEPTH_TEST)
        GL.glDepthFunc(GL.GL_LESS)
        GL.glDepthMask(GL.GL_FALSE)
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFuncSeparate(GL.GL_DST_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA,
                               GL.GL_ZERO, GL.GL_ONE)
        try:
            # Same order as the scene: in 2D the transparent all-copper
            # draws after the mesh; in 3D too (after-mesh pass).
            if self._mesh_has_visible() and self._program is not None:
                self._draw_mesh(cover=True)
            if self._copper_draws:
                self._draw_copper(under=None, cover=True)
        finally:
            GL.glDisable(GL.GL_BLEND)
            GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
            GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glDepthFunc(GL.GL_LESS)
            GL.glDepthMask(GL.GL_TRUE)
        # Resolve the multisample layer into the texture.
        GL.glBindFramebuffer(GL.GL_READ_FRAMEBUFFER, self._mk_ms_fbo.handle())
        GL.glBindFramebuffer(GL.GL_DRAW_FRAMEBUFFER,
                             self._mk_resolve_fbo.handle())
        GL.glBlitFramebuffer(0, 0, w, h, 0, 0, w, h,
                             GL.GL_COLOR_BUFFER_BIT, GL.GL_NEAREST)
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER,
                             int(self.defaultFramebufferObject()))
        GL.glViewport(0, 0, w, h)
        return True

    def _composite_marker_layer(self) -> None:
        """Blend the marker layer (premultiplied) over the widget - the
        stand-in for :meth:`_draw_markers_gl` on see-through frames."""
        if self._mk_resolve_fbo is None or self._ss_blit_program is None:
            return
        w, h = self._mk_fbo_size
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER,
                             int(self.defaultFramebufferObject()))
        GL.glViewport(0, 0, w, h)
        GL.glDisable(GL.GL_SCISSOR_TEST)
        GL.glDisable(GL.GL_STENCIL_TEST)
        GL.glDisable(GL.GL_DEPTH_TEST)
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA)
        self._ss_blit_program.bind()
        GL.glActiveTexture(GL.GL_TEXTURE0)
        GL.glBindTexture(GL.GL_TEXTURE_2D, self._mk_resolve_fbo.texture())
        self._ss_blit_program.setUniformValue(self._ss_blit_u_tex_loc, 0)
        self._ss_blit_vao.bind()
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, 3)
        self._ss_blit_vao.release()
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
        self._ss_blit_program.release()
        GL.glDisable(GL.GL_BLEND)

    def _markers_need_depth(self) -> bool:
        """Whether the GL marker pass will depth-test this frame: markers
        not always on top, the GL marker program available, and at least
        one group that can be hidden (per-marker z and occludable)."""
        if self._markers_always_on_top or self._marker_program is None:
            return False
        return any(g.occludable and g.zs is not None and g.xs.size
                   for g in self._markers)

    def _build_marker_instances(self) -> np.ndarray:
        """Per-marker instance rows (``_MARKER_STRIDE`` float32 each) for the
        GL marker pass, in draw order: groups in list order, markers in
        group order - so blending stacks them as the QPainter path did.

        Projection, sizing and viewport culling run vectorised per group,
        exactly as the QPainter path; the shader then only places a quad at
        each world point and shades the glyph's signed-distance field."""
        rows: list[np.ndarray] = []
        mpp = max(float(self._mm_per_pixel), 1e-9)
        dpr = max(float(self.devicePixelRatio()), 1e-6)
        w_px = float(self.width())
        h_px = float(self.height())
        color_cache: dict[str, tuple[float, float, float, float]] = {}

        def _rgba(c) -> tuple[float, float, float, float]:
            key = str(c)
            v = color_cache.get(key)
            if v is None:
                v = color_cache[key] = QColor(key).getRgbF()
            return v

        for group in self._markers:
            n_all = int(group.xs.size)
            if n_all == 0:
                continue
            zs = group.zs
            px_arr, py_arr = self._project_points_screen(group.xs, group.ys,
                                                         zs)
            min_px = float(group.min_pixel_diameter)
            if group.world_diameters_mm is not None:
                sizes = np.maximum(np.asarray(group.world_diameters_mm,
                                              dtype=np.float64) / mpp, min_px)
            else:
                sizes = np.full(n_all, float(group.size), dtype=np.float64)
            vis = ((px_arr >= -sizes) & (px_arr <= w_px + sizes)
                   & (py_arr >= -sizes) & (py_arr <= h_px + sizes))
            idx = np.nonzero(vis)[0]
            n = int(idx.size)
            if n == 0:
                continue
            out = np.zeros((n, _MARKER_STRIDE), dtype=np.float32)
            out[:, 0] = np.asarray(group.xs, dtype=np.float64)[idx]
            out[:, 1] = np.asarray(group.ys, dtype=np.float64)[idx]
            if zs is not None:
                out[:, 2] = np.asarray(zs, dtype=np.float64)[idx]
            r = 0.5 * sizes[idx]
            # Edge: a QPainter pen is centred on the outline; width 0 is a
            # cosmetic one-device-pixel pen.
            ew = float(group.edge_width)
            eh = 0.5 * ew if ew > 0.0 else 0.5 / dpr
            out[:, 20] = eh
            out[:, 8:12] = _rgba(group.color)
            out[:, 12:16] = _rgba(group.edge_color)
            shape = _MARKER_SHAPES.get(group.symbol, 0)
            out[:, 6] = shape
            out[:, 7] = r
            reach = r * _MARKER_SHAPE_REACH.get(shape, 1.0)
            if group.symbol in ("tri_up_box", "tri_down_box"):
                # The triangle's true bounding rect plus a 2 px pad (see the
                # QPainter _draw_symbol) - drawn as a rect off-centre.
                pad = 2.0
                half_w = r * 0.866 + pad
                if group.symbol == "tri_up_box":
                    y0, y1 = -r - pad, r * 0.5 + pad
                else:
                    y0, y1 = -r * 0.5 - pad, r + pad
                out[:, 6] = _MARKER_SHAPES["_rect"]
                out[:, 4] = 0.5 * (y0 + y1)
                out[:, 22] = half_w
                out[:, 23] = 0.5 * (y1 - y0)
                reach = np.hypot(half_w, 0.5 * (y1 - y0))
            if group.ring_width > 0.0 and group.ring_colors is not None:
                ring_w = float(group.ring_width)
                for k, i in enumerate(idx):
                    rc = group.ring_colors[int(i)]
                    if rc:
                        out[k, 16:20] = _rgba(rc)
                        out[k, 21] = ring_w
            reach = np.broadcast_to(np.asarray(reach, dtype=np.float64),
                                    (n,)).copy()
            obs = group.world_obrounds
            if obs is not None:
                ob_k = [k for k, i in enumerate(idx)
                        if obs[int(i)] is not None]
                if ob_k:
                    ob_k = np.asarray(ob_k, dtype=np.int64)
                    ob_i = idx[ob_k]
                    params = np.asarray([obs[int(i)][:3] for i in ob_i],
                                        dtype=np.float64)
                    rounded = np.asarray([bool(obs[int(i)][3]) for i in ob_i])
                    th = np.radians(params[:, 2])
                    hx = 0.5 * params[:, 0] * np.cos(th)
                    hy = 0.5 * params[:, 0] * np.sin(th)
                    wx = np.asarray(group.xs, dtype=np.float64)[ob_i]
                    wy = np.asarray(group.ys, dtype=np.float64)[ob_i]
                    wz = (np.asarray(zs, dtype=np.float64)[ob_i]
                          if zs is not None else None)
                    sx1, sy1 = self._project_points_screen(wx + hx, wy + hy,
                                                           wz)
                    sx2, sy2 = self._project_points_screen(wx - hx, wy - hy,
                                                           wz)
                    width_px = np.maximum(params[:, 1] / mpp, min_px)
                    length_px = np.maximum(np.hypot(sx1 - sx2, sy1 - sy2),
                                           width_px)
                    out[ob_k, 6] = np.where(rounded,
                                            _MARKER_SHAPES["_capsule"],
                                            _MARKER_SHAPES["_rect"])
                    out[ob_k, 22] = 0.5 * length_px
                    out[ob_k, 23] = 0.5 * width_px
                    out[ob_k, 24] = np.arctan2(sy1 - sy2, sx1 - sx2)
                    out[ob_k, 21] = 0.0     # slots never carry a ring
                    reach[ob_k] = np.hypot(0.5 * length_px, 0.5 * width_px)
            # Quad half-extent: the glyph plus whatever strokes reach past
            # its outline, plus a couple of pixels for the antialiased edge.
            out[:, 5] = reach + np.maximum(eh, out[:, 21]) + 2.0
            out[:, 25] = 1.0 if (group.occludable and zs is not None) else 0.0
            rows.append(out)
        if not rows:
            return np.zeros((0, _MARKER_STRIDE), dtype=np.float32)
        return np.concatenate(rows)

    def _draw_markers_gl(self, inst: np.ndarray, *, fbo: int | None = None,
                         write_depth: bool = False) -> None:
        """Draw the marker instances (see :meth:`_build_marker_instances`)
        into the widget framebuffer. Called inside the QPainter overlay pass
        between ``beginNativePainting`` / ``endNativePainting``, after the
        scene left its depth in that framebuffer.

        Not always on top: each fragment takes the depth of the marker's own
        copper plane under that pixel (nudged a little toward the eye), and
        the depth test (LEQUAL, no depth write) cuts it wherever copper above
        that plane was drawn - a partial cover hides just that part.

        ``fbo`` draws into the marker layer instead of the widget, and
        ``write_depth`` leaves each glyph's depth there, so the see-through
        copper laid over afterwards covers only the markers it is above."""
        prog = self._marker_program
        n = int(inst.shape[0])
        if prog is None or n == 0:
            return
        dpr = self.devicePixelRatio()
        dev_w = max(1, int(self.width() * dpr))
        dev_h = max(1, int(self.height() * dpr))
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER,
                             int(self.defaultFramebufferObject()
                                 if fbo is None else fbo))
        GL.glViewport(0, 0, dev_w, dev_h)
        GL.glDisable(GL.GL_SCISSOR_TEST)
        GL.glDisable(GL.GL_STENCIL_TEST)
        GL.glDisable(GL.GL_CULL_FACE)
        occlude = self._markers_need_depth()
        if occlude:
            GL.glEnable(GL.GL_DEPTH_TEST)
            GL.glDepthFunc(GL.GL_LEQUAL)
        else:
            GL.glDisable(GL.GL_DEPTH_TEST)
        GL.glDepthMask(GL.GL_TRUE if (write_depth and occlude)
                       else GL.GL_FALSE)
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA)

        mvp = self._current_mvp()
        inv, ok = mvp.inverted()
        in_3d = self._view_mode == "3d"
        ortho_3d = in_3d and self._cam_projection == "orthographic"
        persp = in_3d and not ortho_3d
        if in_3d:
            near, far = self._clip_planes_3d()
            # Eye-space allowance: the marker rides its copper's top face.
            tol = (0.02 * float(self._vertical_exaggeration)
                   + 0.001 * float(self._cam_distance))
            if ortho_3d:
                # Orthographic depth is linear: the same allowance in NDC.
                tol = 2.0 * tol / max(far - near, 1e-9)
        else:
            near, far = -1e6, 1e6
            # NDC allowance in 2D: ~1.25 steps of the 24-bit depth buffer
            # over the +/-1e6 mm ortho range (~0.15 mm of layer z), so the
            # marker's own layer never hides it.
            tol = 1.5e-7

        prog.bind()
        prog.setUniformValue(self._mk_u_mvp_loc, mvp)
        prog.setUniformValue(self._mk_u_inv_mvp_loc, inv)
        # Raw glUniform* for scalars / vec2: see _draw_lines.
        GL.glUniform2f(self._mk_u_viewport_loc, float(max(1, self.width())),
                       float(max(1, self.height())))
        GL.glUniform2f(self._mk_u_dev_viewport_loc, float(dev_w),
                       float(dev_h))
        GL.glUniform1f(self._mk_u_px_loc, float(dpr))
        GL.glUniform1i(self._mk_u_occlude_loc, 1 if occlude else 0)
        # 1 = perspective 3D, 2 = orthographic 3D, 0 = 2D (see marker_depth).
        GL.glUniform1i(self._mk_u_persp_loc,
                       1 if (persp and ok) else 2 if (ortho_3d and ok) else 0)
        GL.glUniform1f(self._mk_u_near_loc, float(near))
        GL.glUniform1f(self._mk_u_far_loc, float(far))
        GL.glUniform1f(self._mk_u_tol_loc, float(tol))

        self._marker_vao.bind()
        self._marker_vbo.bind()
        data = np.ascontiguousarray(inst, dtype=np.float32)
        self._marker_vbo.allocate(data.tobytes(), data.nbytes)
        stride = _MARKER_STRIDE * 4
        for loc, size, off in _MARKER_ATTRIBS:
            GL.glEnableVertexAttribArray(loc)
            GL.glVertexAttribPointer(loc, size, GL.GL_FLOAT, GL.GL_FALSE,
                                     stride, ctypes.c_void_p(off * 4))
            GL.glVertexAttribDivisor(loc, 1)
        GL.glDrawArraysInstanced(GL.GL_TRIANGLE_STRIP, 0, 4, n)
        for loc, _size, _off in _MARKER_ATTRIBS:
            GL.glVertexAttribDivisor(loc, 0)
            GL.glDisableVertexAttribArray(loc)
        self._marker_vbo.release()
        self._marker_vao.release()
        prog.release()
        GL.glDisable(GL.GL_BLEND)
        GL.glDisable(GL.GL_DEPTH_TEST)
        GL.glDepthMask(GL.GL_TRUE)
        GL.glDepthFunc(GL.GL_LESS)

    def _render_scene(self) -> None:
        """Draw the full GL scene - copper mesh, stubs, overlays, outlines,
        arrows - into whichever framebuffer is currently bound. Split out
        of :meth:`paintGL` so it can target either the widget directly or
        the oversized supersample buffer."""
        # Clear colour follows the editor/viewer mode - set per-frame here
        # (rather than once in initializeGL) so set_editor_mode takes effect
        # without needing the GL context made current off the paint path.
        bg = self._bg_editor if self._editor_mode else self._bg_normal
        GL.glClearColor(bg[0], bg[1], bg[2], 1.0)
        # In 3D every pass uses depth testing for correct front/back
        # ordering. In 2D depth testing is selectively enabled on the
        # layered fills (the under-mesh overlay batch - which carries the
        # all-copper geometry - plus the rail mesh itself plus the outline
        # pass) so they sort by their per-vertex layer-z: rail mesh sits
        # above same-layer all-copper, top layers sit above bottom layers
        # both for fills and for outlines. The other passes (stubs,
        # series bars, over-mesh overlays, board outline) keep the
        # plain painter's-order behaviour. Always clear depth in 2D so
        # the seeded buffer starts fresh each frame.
        in_2d = self._view_mode != "3d"
        if not in_2d:
            GL.glEnable(GL.GL_DEPTH_TEST)
        else:
            GL.glDisable(GL.GL_DEPTH_TEST)
        GL.glClear(GL.GL_COLOR_BUFFER_BIT | GL.GL_DEPTH_BUFFER_BIT)
        if self.draw_backdrop is not None and not self._opaque_depth_only:
            GL.glDisable(GL.GL_DEPTH_TEST)
            self.draw_backdrop()
            if not in_2d:
                GL.glEnable(GL.GL_DEPTH_TEST)
        self._flush_pending_uploads()
        # FYTA: the lit pass (the realistic board) first: in 3D its solid
        # writes depth for everything after; in 2D it is the background.
        if self._lit.draws:
            self._lit.draw(self, self._current_mvp(), self._copper_bufs, in_2d=in_2d)
            if not in_2d:
                GL.glEnable(GL.GL_DEPTH_TEST)
        # Editor grid straight onto the cleared background, so every
        # copper / feature pass below paints over it.
        if (in_2d and self._editor_mode and self.draw_backdrop is None
                and self._line_program is not None):
            self._draw_editor_grid()
        # Stubs first - flat-grey copper polygons drawn underneath the
        # heatmap mesh. If a stub happens to overlap a solved layer
        # piece (unlikely after the filter, but possible), the heatmap
        # paints on top.
        if (self._n_stub_vertices > 0
                and self._line_program is not None):
            self._draw_stubs()
        # Draw far-side series bars behind the copper and near-side bars
        # in front of it.
        if (self._n_sbar_under_vertices > 0
                and self._line_program is not None):
            self._draw_series_bars(0, self._n_sbar_under_vertices)
        # Depth-sort far-side features, opaque copper and the rail mesh
        # in 2D. The projection determines which face is nearest.
        if (self._n_ovl_under_vertices > 0
                and self._line_program is not None):
            if in_2d:
                GL.glEnable(GL.GL_DEPTH_TEST)
                GL.glDepthFunc(GL.GL_LEQUAL)
            self._draw_overlay_fills(0, self._n_ovl_under_vertices)
            if in_2d:
                GL.glDisable(GL.GL_DEPTH_TEST)
                GL.glDepthFunc(GL.GL_LESS)
        # Opaque per-layer all-copper (2D): same depth-sorted treatment as
        # the under-mesh batch above, drawn right after it.
        if self._copper_draws and in_2d:
            GL.glEnable(GL.GL_DEPTH_TEST)
            GL.glDepthFunc(GL.GL_LEQUAL)
            self._draw_copper(under=True)
            GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glDepthFunc(GL.GL_LESS)
        if self._mesh_has_visible() and self._program is not None:
            # GL_LEQUAL lets a rail cover its own layer's copper but
            # rejects it wherever a nearer layer already wrote depth.
            if in_2d:
                GL.glEnable(GL.GL_DEPTH_TEST)
                GL.glDepthFunc(GL.GL_LEQUAL)
            self._draw_mesh()
            if in_2d:
                GL.glDisable(GL.GL_DEPTH_TEST)
                GL.glDepthFunc(GL.GL_LESS)
        # FYTA draws the wireframe after the after-mesh copper below (its
        # Copper view draws the copper over the meshed board).
        over_first = self._n_sbar_under_vertices
        over_count = self._n_sbar_vertices - over_first
        if (over_count > 0
                and self._line_program is not None):
            self._draw_series_bars(over_first, over_count)
        # Overlay solid fills before the line batch so wire-mesh overlay
        # outlines (and the pad / layer outlines) sit crisply on top.
        ovl_over_first = self._n_ovl_under_vertices
        ovl_veil = self._n_ovl_veil_vertices            # FYTA: drawn last
        ovl_over_count = self._n_ovl_vertices - ovl_over_first - ovl_veil
        # Blend transparent copper against the visible surface in 2D.
        # Read depth so a far layer cannot tint a nearer opaque one. Leave
        # depth untouched so outlines behind transparent copper stay visible.
        if self._copper_draws and in_2d:
            GL.glEnable(GL.GL_DEPTH_TEST)
            GL.glDepthFunc(GL.GL_LEQUAL)
            GL.glDepthMask(GL.GL_FALSE)
            self._draw_copper(under=False)
            GL.glDepthMask(GL.GL_TRUE)
            GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glDepthFunc(GL.GL_LESS)
        wire = (self._show_mesh_edges and self._line_program is not None
                and self._mesh_has_visible() and self._program is not None)
        if wire and in_2d:
            self._draw_mesh_wireframe()
        if (ovl_over_count > 0
                and self._line_program is not None):
            self._draw_overlay_fills(ovl_over_first, ovl_over_count)
        if self._copper_draws and not in_2d:
            self._draw_copper(under=False)
        if wire and not in_2d:
            # On the surface it traces: equal depth passes.
            GL.glDepthFunc(GL.GL_LEQUAL)
            self._draw_mesh_wireframe()
            GL.glDepthFunc(GL.GL_LESS)
        # FYTA: the veil, over everything that fills, writing no depth (and
        # not at all in the depth-only pass the markers' occlusion uses).
        if (ovl_veil > 0 and self._line_program is not None
                and not getattr(self, "_opaque_depth_only", False)):
            GL.glDepthMask(GL.GL_FALSE)
            try:
                self._draw_overlay_fills(self._n_ovl_vertices - ovl_veil, ovl_veil)
            finally:
                GL.glDepthMask(GL.GL_TRUE)
        if (self._n_line_vertices > 0
                and self._line_program is not None):
            # In 2D, test AND write depth so the outlines sort correctly
            # both against the mesh (a bottom-layer outline is hidden
            # where a higher layer's copper covers it) and against each
            # other (where two layers' thick-line quads overlap near a
            # shared edge, the higher-layer outline wins regardless of
            # submission order). GL_LEQUAL keeps adjacent same-layer
            # quads from self-occluding at joins.
            if in_2d:
                GL.glEnable(GL.GL_DEPTH_TEST)
                GL.glDepthFunc(GL.GL_LEQUAL)
            self._draw_lines()
            if in_2d:
                GL.glDisable(GL.GL_DEPTH_TEST)
                GL.glDepthFunc(GL.GL_LESS)
        if (self._view_mode == "3d"
                and self._n_cyl_vertices > 0
                and self._overlay_program is not None):
            self._draw_cylinders()
        if (self._view_mode == "3d"
                and self._n_pole_vertices > 0
                and self._line_program is not None):
            self._draw_pole_lines()
        if (self._n_arrow_vertices > 0
                and self._line_program is not None):
            self._draw_arrows()
        # Board outline last so it always paints on top of the heatmap,
        # outlines, stubs, and arrows - the user uses this overlay to see
        # the PCB boundary against all the other visuals.
        if (self._n_bdrl_vertices > 0
                and self._line_program is not None):
            self._draw_board_outline()
        # FYTA: the snap grid's lines over everything, so they show on the
        # copper a part is drawn over (2D editor mode, while placing).
        if in_2d and self._overlay_program is not None:
            step = self.snap_line_step()
            if step:
                self._draw_snap_lines(step)

    # ------------------------------------------------------------------
    # GL upload / draw helpers
    # ------------------------------------------------------------------

    def _flush_pending_uploads(self) -> None:
        """If new mesh / values / cmap arrived since the last paint,
        push them to the GPU now (inside the active GL context)."""
        if self._pending_positions is not None:
            self._pos_vbo.bind()
            self._pos_vbo.allocate(self._pending_positions.tobytes(),
                                   self._pending_positions.nbytes)
            self._pos_vbo.release()
            self._pending_positions = None
        if self._pending_indices is not None:
            self._ibo.bind()
            self._ibo.allocate(self._pending_indices.tobytes(),
                               self._pending_indices.nbytes)
            self._ibo.release()
            self._pending_indices = None
        if self._pending_values is not None:
            self._val_vbo.bind()
            self._val_vbo.allocate(self._pending_values.tobytes(),
                                   self._pending_values.nbytes)
            self._val_vbo.release()
            self._pending_values = None
        if self._pending_alpha is not None:
            self._alpha_vbo.bind()
            self._alpha_vbo.allocate(self._pending_alpha.tobytes(),
                                     self._pending_alpha.nbytes)
            self._alpha_vbo.release()
            self._pending_alpha = None
        if self._pending_neutral is not None:
            self._neutral_vbo.bind()
            self._neutral_vbo.allocate(self._pending_neutral.tobytes(),
                                       self._pending_neutral.nbytes)
            self._neutral_vbo.release()
            self._pending_neutral = None
        if self._pending_cmap is not None:
            self._cmap_tex.bind()
            self._cmap_tex.setData(0, QOpenGLTexture.RGBA,
                                    QOpenGLTexture.UInt8,
                                    self._pending_cmap.tobytes())
            self._pending_cmap = None
        if self._pending_line_positions is not None:
            self._line_pos_vbo.bind()
            self._line_pos_vbo.allocate(
                self._pending_line_positions.tobytes(),
                self._pending_line_positions.nbytes,
            )
            self._line_pos_vbo.release()
            self._pending_line_positions = None
        if self._pending_line_colors is not None:
            self._line_col_vbo.bind()
            self._line_col_vbo.allocate(
                self._pending_line_colors.tobytes(),
                self._pending_line_colors.nbytes,
            )
            self._line_col_vbo.release()
            self._pending_line_colors = None
        if self._pending_line_relief is not None:
            if self._pending_line_relief.size:
                self._line_relief_vbo.bind()
                self._line_relief_vbo.allocate(
                    self._pending_line_relief.tobytes(),
                    self._pending_line_relief.nbytes,
                )
                self._line_relief_vbo.release()
            self._pending_line_relief = None
        if self._pending_cyl_positions is not None:
            self._cyl_pos_vbo.bind()
            self._cyl_pos_vbo.allocate(
                self._pending_cyl_positions.tobytes(),
                self._pending_cyl_positions.nbytes,
            )
            self._cyl_pos_vbo.release()
            self._pending_cyl_positions = None
        if self._pending_cyl_colors is not None:
            self._cyl_col_vbo.bind()
            self._cyl_col_vbo.allocate(
                self._pending_cyl_colors.tobytes(),
                self._pending_cyl_colors.nbytes,
            )
            self._cyl_col_vbo.release()
            self._pending_cyl_colors = None
        if self._pending_arrow_positions is not None:
            self._arrow_pos_vbo.bind()
            self._arrow_pos_vbo.allocate(
                self._pending_arrow_positions.tobytes(),
                self._pending_arrow_positions.nbytes,
            )
            self._arrow_pos_vbo.release()
            self._pending_arrow_positions = None
        if self._pending_arrow_colors is not None:
            self._arrow_col_vbo.bind()
            self._arrow_col_vbo.allocate(
                self._pending_arrow_colors.tobytes(),
                self._pending_arrow_colors.nbytes,
            )
            self._arrow_col_vbo.release()
            self._pending_arrow_colors = None
        if self._pending_pole_positions is not None:
            self._pole_pos_vbo.bind()
            self._pole_pos_vbo.allocate(
                self._pending_pole_positions.tobytes(),
                self._pending_pole_positions.nbytes,
            )
            self._pole_pos_vbo.release()
            self._pending_pole_positions = None
        if self._pending_pole_colors is not None:
            self._pole_col_vbo.bind()
            self._pole_col_vbo.allocate(
                self._pending_pole_colors.tobytes(),
                self._pending_pole_colors.nbytes,
            )
            self._pole_col_vbo.release()
            self._pending_pole_colors = None
        if self._pending_stub_positions is not None:
            self._stub_pos_vbo.bind()
            self._stub_pos_vbo.allocate(
                self._pending_stub_positions.tobytes(),
                self._pending_stub_positions.nbytes,
            )
            self._stub_pos_vbo.release()
            self._pending_stub_positions = None
        if self._pending_stub_colors is not None:
            self._stub_col_vbo.bind()
            self._stub_col_vbo.allocate(
                self._pending_stub_colors.tobytes(),
                self._pending_stub_colors.nbytes,
            )
            self._stub_col_vbo.release()
            self._pending_stub_colors = None
        if self._pending_sbar_positions is not None:
            self._sbar_pos_vbo.bind()
            self._sbar_pos_vbo.allocate(
                self._pending_sbar_positions.tobytes(),
                self._pending_sbar_positions.nbytes,
            )
            self._sbar_pos_vbo.release()
            self._pending_sbar_positions = None
        if self._pending_sbar_colors is not None:
            self._sbar_col_vbo.bind()
            self._sbar_col_vbo.allocate(
                self._pending_sbar_colors.tobytes(),
                self._pending_sbar_colors.nbytes,
            )
            self._sbar_col_vbo.release()
            self._pending_sbar_colors = None
        if self._pending_bdrl_positions is not None:
            self._bdrl_pos_vbo.bind()
            self._bdrl_pos_vbo.allocate(
                self._pending_bdrl_positions.tobytes(),
                self._pending_bdrl_positions.nbytes,
            )
            self._bdrl_pos_vbo.release()
            self._pending_bdrl_positions = None
        if self._pending_bdrl_colors is not None:
            self._bdrl_col_vbo.bind()
            self._bdrl_col_vbo.allocate(
                self._pending_bdrl_colors.tobytes(),
                self._pending_bdrl_colors.nbytes,
            )
            self._bdrl_col_vbo.release()
            self._pending_bdrl_colors = None
        if self._pending_ovl_positions is not None:
            self._ovl_pos_vbo.bind()
            self._ovl_pos_vbo.allocate(
                self._pending_ovl_positions.tobytes(),
                self._pending_ovl_positions.nbytes,
            )
            self._ovl_pos_vbo.release()
            self._pending_ovl_positions = None
        if self._pending_ovl_colors is not None:
            self._ovl_col_vbo.bind()
            self._ovl_col_vbo.allocate(
                self._pending_ovl_colors.tobytes(),
                self._pending_ovl_colors.nbytes,
            )
            self._ovl_col_vbo.release()
            self._pending_ovl_colors = None
        for vbo in self._copper_trash:
            vbo.destroy()
        self._copper_trash.clear()
        for buf in self._copper_bufs.values():
            pending = buf.get("pending")
            if pending is None:
                continue
            if buf["vbo"] is None:
                buf["vbo"] = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
                buf["vbo"].create()
            buf["vbo"].bind()
            buf["vbo"].allocate(pending.tobytes(), pending.nbytes)
            buf["vbo"].release()
            buf["pending"] = None
        self._lit.flush()          # FYTA

    def _draw_mesh(self, *, cover: bool = False) -> None:
        """Draw the heatmap mesh. ``cover`` draws only its see-through
        copper, premultiplied and under the caller's blend state (the marker
        layer's cover pass); the occluder-depth pass of that layer
        (``_opaque_depth_only``) draws only its opaque copper."""
        prog = self._program
        prog.bind()
        alpha_pass = 2 if cover else (1 if self._opaque_depth_only else 0)
        if self._u_alpha_pass_loc >= 0:
            GL.glUniform1i(self._u_alpha_pass_loc, alpha_pass)
        prog.setUniformValue(self._u_mvp_loc, self._current_mvp())
        prog.setUniformValue(self._u_levels_loc,
                              float(self._levels[0]),
                              float(self._levels[1]))
        # Raw glUniform1f: PySide6's lone-scalar setUniformValue overload
        # resolves to the int path (GL_INVALID_OPERATION on a float uniform).
        if self._u_relief_loc >= 0:
            GL.glUniform1f(self._u_relief_loc, float(self.relief_z_span()))
        if self._u_z_pivot_loc >= 0:
            GL.glUniform1f(self._u_z_pivot_loc, float(self._relief_pivot_z))
        if self._u_z_scale_loc >= 0:
            GL.glUniform1f(self._u_z_scale_loc,
                           float(self._relief_layer_scale()))
        GL.glUniform4f(self._u_isotherms_loc, *self._isotherms)
        if self._isotherms[3]:
            scale = self._SS_FACTOR if self._ss_ms_fbo is not None and not cover else 1
            GL.glUniform1f(self._u_iso_width_loc, 0.95 * scale * self.devicePixelRatio())
        # Colormap on texture unit 0.
        GL.glActiveTexture(GL.GL_TEXTURE0)
        self._cmap_tex.bind()
        prog.setUniformValue(self._u_cmap_loc, 0)

        # Bind VAO and set up vertex attributes.
        self._vao.bind()
        self._pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._pos_vbo.release()
        self._val_vbo.bind()
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, 1, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._val_vbo.release()
        # Per-vertex alpha (attribute 2). When the host has uploaded an
        # alpha array matching the vertex count, bind it + enable blending
        # so dimmed copper shows the background through; otherwise feed a
        # constant 1.0 and the mesh draws fully opaque exactly as before.
        use_alpha = (self._n_alpha == self._n_vertices and self._n_alpha > 0)
        if use_alpha:
            self._alpha_vbo.bind()
            GL.glEnableVertexAttribArray(2)
            GL.glVertexAttribPointer(2, 1, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
            self._alpha_vbo.release()
            if not cover:
                GL.glEnable(GL.GL_BLEND)
                GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        else:
            GL.glDisableVertexAttribArray(2)
            GL.glVertexAttrib1f(2, 1.0)
        # Per-vertex neutral mask (attribute 3). When present, vertices
        # flagged 1.0 are greyed in the fragment shader; otherwise feed a
        # constant 0.0 so the colormap is used unchanged.
        use_neutral = (self._n_neutral == self._n_vertices
                       and self._n_neutral > 0)
        if use_neutral:
            self._neutral_vbo.bind()
            GL.glEnableVertexAttribArray(3)
            GL.glVertexAttribPointer(3, 1, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
            self._neutral_vbo.release()
        else:
            GL.glDisableVertexAttribArray(3)
            GL.glVertexAttrib1f(3, 0.0)
        self._ibo.bind()
        if (use_alpha and alpha_pass == 0 and self._view_mode != "3d"
                and self._u_alpha_pass_loc >= 0):
            # 2D: the opaque copper first, writing its depth, then the
            # see-through copper, depth-tested but writing none, so it hides
            # nothing behind it - the copper and outlines drawn later show
            # through it, as the lower layers' heatmap does.
            GL.glUniform1i(self._u_alpha_pass_loc, 1)
            self._draw_mesh_elements()
            GL.glUniform1i(self._u_alpha_pass_loc, 3)
            GL.glDepthMask(GL.GL_FALSE)
            self._draw_mesh_elements()
            GL.glDepthMask(GL.GL_TRUE)
        else:
            self._draw_mesh_elements()
        self._ibo.release()
        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        if use_neutral:
            GL.glDisableVertexAttribArray(3)
        if use_alpha:
            GL.glDisableVertexAttribArray(2)
            if not cover:
                GL.glDisable(GL.GL_BLEND)
        self._vao.release()
        self._cmap_tex.release()
        prog.release()

    def _draw_mesh_wireframe(self) -> None:
        """Redraw the heatmap mesh's triangles as line segments to overlay
        the FEM mesh edges on top of the filled heatmap.

        Reuses the line shader (vec3 pos + vec3 colour) with attribute 1
        disabled so every vertex receives the same constant colour set
        via ``glVertexAttrib3f``. ``glPolygonMode(GL_FRONT_AND_BACK,
        GL_LINE)`` plus a GL_TRIANGLES draw is the standard wireframe
        trick - each triangle rasterises as its three edges, sharing the
        edge between adjacent triangles for free.

        Skipped while the relief view is on: the line shader has no value
        attribute, so the wireframe would sit on the flat layer plane
        underneath the lifted surface rather than on it.
        """
        if self.relief_z_span() > 0.0:
            return
        prog = self._line_program
        prog.bind()
        mvp = self._current_mvp()
        if self._mesh_edges_lift:
            mvp.translate(0.0, 0.0, self._mesh_edges_lift)
        prog.setUniformValue(self._line_u_mvp_loc, mvp)
        self._vao.bind()
        self._pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._pos_vbo.release()
        # Constant colour for every wireframe vertex - disable the array
        # for attribute 1 and supply a generic value. Dark grey reads on
        # top of viridis without overpowering it.
        GL.glDisableVertexAttribArray(1)
        GL.glVertexAttrib3f(1, 0.08, 0.08, 0.08)
        GL.glPolygonMode(GL.GL_FRONT_AND_BACK, GL.GL_LINE)
        GL.glLineWidth(1.0)
        self._ibo.bind()
        self._draw_mesh_elements()
        self._ibo.release()
        GL.glPolygonMode(GL.GL_FRONT_AND_BACK, GL.GL_FILL)
        GL.glDisableVertexAttribArray(0)
        self._vao.release()
        prog.release()

    def _draw_lines(self) -> None:
        """Draw the layer / pad / stub outline batch as GL_LINES.

        The thick-line program's geometry shader widens each segment into
        a screen-space quad ``_OUTLINE_WIDTH_PX`` device px wide - a width
        that stays constant in pixels at every zoom. glLineWidth past 1.0
        raises GL_INVALID_VALUE on Core profile drivers, so the width has
        to be built as geometry rather than set as line state."""
        prog = self._thick_line_program
        if prog is None:
            return
        prog.bind()
        prog.setUniformValue(self._thick_u_mvp_loc, self._current_mvp())
        # u_half_px MUST be set with raw glUniform*: PySide6 mis-resolves
        # the lone-scalar QOpenGLShaderProgram.setUniformValue overload to
        # the int glUniform path, which is GL_INVALID_OPERATION on a float
        # uniform (the vec2 and mat4 overloads resolve fine). u_viewport
        # uses a raw call too, just to keep the two together. The program
        # is bound, so the raw glUniform calls target it.
        #
        # u_viewport is the final on-screen size - NDC is resolution
        # independent, so the offset yields _OUTLINE_WIDTH_PX final pixels
        # whether the scene renders direct or into the supersample buffer.
        dpr = self.devicePixelRatio()
        GL.glUniform2f(self._thick_u_viewport_loc,
                       float(max(1.0, self.width() * dpr)),
                       float(max(1.0, self.height() * dpr)))
        GL.glUniform1f(self._thick_u_half_px_loc,
                       float(_OUTLINE_WIDTH_PX) * 0.5)
        # Relief lift - the same uniforms and mapping as _draw_mesh, so the
        # outline stays on the lifted copper edge (identity when off).
        GL.glUniform2f(self._thick_u_levels_loc,
                       float(self._levels[0]), float(self._levels[1]))
        GL.glUniform1f(self._thick_u_relief_loc,
                       float(self.relief_z_span()))
        GL.glUniform1f(self._thick_u_z_pivot_loc,
                       float(self._relief_pivot_z))
        GL.glUniform1f(self._thick_u_z_scale_loc,
                       float(self._relief_layer_scale()))

        self._line_vao.bind()
        self._line_pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._line_pos_vbo.release()
        self._line_col_vbo.bind()
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, 4, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._line_col_vbo.release()
        use_relief = (self._n_line_relief == self._n_line_vertices
                      and self._n_line_relief > 0)
        if use_relief:
            self._line_relief_vbo.bind()
            GL.glEnableVertexAttribArray(2)
            GL.glVertexAttribPointer(2, 2, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
            self._line_relief_vbo.release()
        else:
            GL.glDisableVertexAttribArray(2)
            GL.glVertexAttrib2f(2, 0.0, 0.0)

        # Blend by the per-vertex alpha (FYTA: faded Board Features rows).
        blend_was_on = bool(GL.glIsEnabled(GL.GL_BLEND))
        saved = [int(GL.glGetIntegerv(q)) for q in (
            GL.GL_BLEND_SRC_RGB, GL.GL_BLEND_DST_RGB,
            GL.GL_BLEND_SRC_ALPHA, GL.GL_BLEND_DST_ALPHA)]
        if not blend_was_on:
            GL.glEnable(GL.GL_BLEND)
        GL.glBlendFuncSeparate(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA,
                               GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA)
        if self._swipe_runs is None or self._swipe_line_split is None:
            GL.glDrawArrays(GL.GL_LINES, 0, self._n_line_vertices)
        else:
            self._swipe_passes(self._swipe_line_split, self._n_line_vertices,
                               lambda a, b: GL.glDrawArrays(GL.GL_LINES, a, b - a))
        GL.glBlendFuncSeparate(*saved)
        if not blend_was_on:
            GL.glDisable(GL.GL_BLEND)

        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        if use_relief:
            GL.glDisableVertexAttribArray(2)
        self._line_vao.release()
        prog.release()

    def _draw_cylinders(self) -> None:
        """Draw the via-cylinder triangle batch via the RGBA overlay
        shader. Uses the 4-channel colour path (not the flat line shader)
        so barrel sections with no rail current can be pushed at reduced
        alpha and fade out; blending is enabled around the draw so those
        sections read as a faint ghost against whatever is behind them."""
        prog = self._overlay_program
        prog.bind()
        prog.setUniformValue(self._overlay_u_mvp_loc, self._current_mvp())

        self._cyl_vao.bind()
        self._cyl_pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._cyl_pos_vbo.release()
        self._cyl_col_vbo.bind()
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, 4, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._cyl_col_vbo.release()

        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, self._n_cyl_vertices)
        GL.glDisable(GL.GL_BLEND)

        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        self._cyl_vao.release()
        prog.release()

    def _draw_stubs(self) -> None:
        """Draw the stub-copper triangle batch via the line shader.

        Flat-coloured polygons of copper the FEM excluded as dead-end
        stubs. Drawn in 2D and 3D so the user always sees the copper
        is there, even though there's no heatmap value for it.
        """
        prog = self._line_program
        prog.bind()
        prog.setUniformValue(self._line_u_mvp_loc, self._current_mvp())

        self._stub_vao.bind()
        self._stub_pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._stub_pos_vbo.release()
        self._stub_col_vbo.bind()
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._stub_col_vbo.release()

        GL.glDrawArrays(GL.GL_TRIANGLES, 0, self._n_stub_vertices)

        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        self._stub_vao.release()
        prog.release()

    def _draw_overlay_fills(self, first: int, count: int) -> None:
        """Draw a slice of the solid-fill overlay triangle batch via the
        dedicated RGBA overlay shader. ``first`` and ``count`` are vertex
        indices; both must be multiples of 3 so each draw covers whole
        triangles.

        Flat-coloured polygons for the Overlays control. The leading
        ``_n_ovl_under_vertices`` (bottom-side board features in 2D) are
        drawn before the heatmap mesh; the rest after, on top. Alpha
        blending is enabled around the draw so the per-row Transparency
        control fades the geometry without affecting any other batch."""
        prog = self._overlay_program
        prog.bind()
        prog.setUniformValue(self._overlay_u_mvp_loc, self._current_mvp())

        self._ovl_vao.bind()
        self._ovl_pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._ovl_pos_vbo.release()
        self._ovl_col_vbo.bind()
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, 4, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._ovl_col_vbo.release()

        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        GL.glDrawArrays(GL.GL_TRIANGLES, first, count)
        GL.glDisable(GL.GL_BLEND)

        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        self._ovl_vao.release()
        prog.release()

    def _draw_copper(self, *, under: bool | None,
                     cover: bool = False) -> None:
        """Draw the per-layer all-copper buffers routed to one pass (see
        :class:`CopperDraw`), in list order. Each layer is one buffer bind
        plus a multi-draw per colour, so the cost of a frame follows what is
        visible and hidden layers cost nothing.

        ``under=None`` takes both passes. ``cover`` draws only see-through
        colours, premultiplied and under the caller's blend state (the
        marker layer's cover pass); while ``_opaque_depth_only`` is set only
        opaque colours draw."""
        prog = self._copper_program
        if prog is None:
            return
        draws = [d for d in self._copper_draws
                 if under is None or bool(d.under) == under]
        if not draws:
            return
        if self._view_mode == "3d":
            # Keep translucent copper back-to-front as the camera orbits.
            draws.sort(key=lambda d: d.z, reverse=self.from_bottom)
        opaque_only = self._opaque_depth_only and not cover
        prog.bind()
        prog.setUniformValue(self._copper_u_mvp_loc, self._current_mvp())
        self._copper_vao.bind()
        GL.glEnableVertexAttribArray(0)
        if not cover:
            GL.glEnable(GL.GL_BLEND)
            GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        in_2d = self._view_mode != "3d"
        for d in draws:
            if cover or opaque_only:
                passes = [p for p in d.passes
                          if (float(p[0][3]) < 0.999) == cover]
                if not passes:
                    continue
            else:
                passes = d.passes
            buf = self._copper_bufs.get(d.key)
            if buf is None or buf["vbo"] is None or buf["n"] <= 0:
                continue
            n = buf["n"]
            buf["vbo"].bind()
            GL.glVertexAttribPointer(0, 2, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
            buf["vbo"].release()
            # Raw glUniform*: PySide6's scalar setUniformValue overload
            # resolves to the int path (see _draw_lines).
            GL.glUniform1f(self._copper_u_z_loc, float(d.z))
            # An explicit depth layer overrides the read-only 2D pass.
            write_z = (in_2d and d.depth and not d.under
                       and not cover and not opaque_only)
            if write_z:
                GL.glDepthFunc(GL.GL_ALWAYS)
                GL.glDepthMask(GL.GL_TRUE)
            for rgba, firsts, counts in passes:
                a = float(rgba[3])
                k = a if cover else 1.0      # cover: premultiplied
                GL.glUniform4f(self._copper_u_color_loc, float(rgba[0]) * k,
                               float(rgba[1]) * k, float(rgba[2]) * k, a)
                if firsts is None:
                    GL.glDrawArrays(GL.GL_TRIANGLES, 0, n)
                elif len(firsts) == 1:
                    GL.glDrawArrays(GL.GL_TRIANGLES, int(firsts[0]),
                                    int(counts[0]))
                elif len(firsts):
                    GL.glMultiDrawArrays(GL.GL_TRIANGLES, firsts, counts,
                                         len(firsts))
            if write_z:
                GL.glDepthMask(GL.GL_FALSE)
                GL.glDepthFunc(GL.GL_LEQUAL)
        if not cover:
            GL.glDisable(GL.GL_BLEND)
        GL.glDisableVertexAttribArray(0)
        self._copper_vao.release()
        prog.release()

    def _draw_series_bars(self, first: int, count: int) -> None:
        """Draw a slice of the series-bar triangle batch via the line
        shader. ``first`` and ``count`` are vertex indices; both must be
        multiples of 3 so each draw covers whole triangles."""
        prog = self._line_program
        prog.bind()
        prog.setUniformValue(self._line_u_mvp_loc, self._current_mvp())

        self._sbar_vao.bind()
        self._sbar_pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._sbar_pos_vbo.release()
        self._sbar_col_vbo.bind()
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._sbar_col_vbo.release()

        GL.glDrawArrays(GL.GL_TRIANGLES, first, count)

        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        self._sbar_vao.release()
        prog.release()

    def _draw_board_outline(self) -> None:
        """Draw the board-outline ribbon as flat-coloured triangles via the
        RGBA overlay shader. Pre-triangulated by the caller as a fixed-mm-
        wide ribbon so the line thickness reads boldly on any driver. Alpha
        blending is enabled around the draw so the board-outline row's
        Transparency control fades the ribbon without affecting any other
        batch."""
        prog = self._overlay_program
        prog.bind()
        prog.setUniformValue(self._overlay_u_mvp_loc, self._current_mvp())

        self._bdrl_vao.bind()
        self._bdrl_pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._bdrl_pos_vbo.release()
        self._bdrl_col_vbo.bind()
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, 4, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._bdrl_col_vbo.release()

        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, self._n_bdrl_vertices)
        GL.glDisable(GL.GL_BLEND)

        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        self._bdrl_vao.release()
        prog.release()

    def _draw_arrows(self) -> None:
        """Draw the current-arrow batch as GL_LINES via the line shader."""
        prog = self._line_program
        prog.bind()
        prog.setUniformValue(self._line_u_mvp_loc, self._current_mvp())

        self._arrow_vao.bind()
        self._arrow_pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._arrow_pos_vbo.release()
        self._arrow_col_vbo.bind()
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._arrow_col_vbo.release()

        GL.glLineWidth(1.0)
        GL.glDrawArrays(GL.GL_LINES, 0, self._n_arrow_vertices)

        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        self._arrow_vao.release()
        prog.release()

    def _draw_pole_lines(self) -> None:
        """Draw the relief-pole centre lines as 1 px GL_LINES via the line
        shader (see :meth:`set_pole_lines`)."""
        prog = self._line_program
        prog.bind()
        prog.setUniformValue(self._line_u_mvp_loc, self._current_mvp())

        self._pole_vao.bind()
        self._pole_pos_vbo.bind()
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._pole_pos_vbo.release()
        self._pole_col_vbo.bind()
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._pole_col_vbo.release()

        GL.glLineWidth(1.0)
        GL.glDrawArrays(GL.GL_LINES, 0, self._n_pole_vertices)

        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        self._pole_vao.release()
        prog.release()

    # ------------------------------------------------------------------
    # QPainter overlay (markers + title + legend)
    # ------------------------------------------------------------------

    def _draw_overlays(self) -> None:
        painter = QPainter(self.paint_device())
        painter.setRenderHint(QPainter.Antialiasing, True)
        self._draw_editor_selection(painter)
        self._draw_editor_marquee(painter)
        self._draw_mesh_failure_outline(painter)
        self._draw_roi_highlights(painter)
        self._draw_primitive_selection(painter)
        self._draw_pending_links(painter)
        self._draw_series_links(painter)
        self._draw_overlay_labels(painter, on_top=False)
        if self.draw_callouts is not None:
            self.draw_callouts(painter)
        if self._marker_program is not None:
            # Native GL between the painter passes keeps the stacking the
            # QPainter glyphs had (above the labels / links drawn so far,
            # below the on-top labels and chips), while depth-testing the
            # glyphs against the scene depth still in this framebuffer -
            # or, with see-through copper, compositing the marker layer
            # paintGL rendered (see _render_marker_layer).
            inst = self._mk_inst
            if inst is None:
                inst = self._build_marker_instances()
            if self._mk_layer_ready or inst.shape[0]:
                painter.beginNativePainting()
                try:
                    if self._mk_layer_ready:
                        self._composite_marker_layer()
                    else:
                        self._draw_markers_gl(inst)
                finally:
                    painter.endNativePainting()
        else:
            self._draw_markers(painter, self._markers)
        # Common markers stay in the GL pass. Clip each run's additional
        # vias separately, including pads that straddle the divider.
        if self._swipe_runs is not None:
            cut = round(self.width() * self._swipe_fraction)
            for groups, x, width in ((self._swipe_reference_markers, 0, cut),
                                     (self._swipe_markers, cut, self.width() - cut)):
                if groups and width:
                    painter.save()
                    painter.setClipRect(x, 0, width, self.height())
                    self._draw_markers(painter, groups)
                    painter.restore()
        # Second label pass: ``on_top`` labels (e.g. via-span text) sit
        # above the marker dots so they stay legible inside the via.
        self._draw_overlay_labels(painter, on_top=True)
        self._draw_board_origin(painter)
        self._draw_relief_axis(painter)
        self._draw_current_cuts(painter)
        self._draw_measurement_line(painter)
        self._draw_scale_bar(painter)
        self._draw_cursor_readout(painter)
        self._draw_overlay_chip(
            painter, self._overlay_top_left_html, anchor_right=False
        )
        # Top-right corner: structured legend takes precedence over the
        # plain-HTML chip so per-row click handling stays consistent.
        # Reset the hit-test list each paint - only the chip drawn this
        # frame contributes rects.
        self._legend_row_rects = []
        if self._overlay_top_right_legend:
            self._draw_legend_chip(painter)
        else:
            self._draw_overlay_chip(
                painter, self._overlay_top_right_html, anchor_right=True
            )
        painter.end()

    def editor_grid_step(self) -> float:
        """Background pitch in mm, at the camera target in a 3D view."""
        mpp = self._mm_per_pixel
        if self._view_mode == "3d":
            half_angle = math.radians(self._cam_fov_deg) * 0.5
            mpp = 2.0 * self._cam_distance * math.tan(half_angle) / max(self.height(), 1)
        # Match the white snap lines when placing or dragging a part.
        if self._snap_pitch_mm is not None:
            return grid_multiple(self._snap_pitch_mm, self._SNAP_LINE_MIN_PX * mpp)
        # For the air region use a 1, 2, 5 multiple of the snap pitch.
        # With snapping off, keep a coarser metric reference grid.
        snap = self.editor_snap_mm
        if snap is not None and snap > 0:
            minimum = max(1.0, self._SNAP_LINE_MIN_PX * mpp / snap)
        else:
            snap = 1.0
            minimum = 70.0 * max(float(mpp), 1e-9)
        base = 10.0 ** math.floor(math.log10(minimum))
        for multiple in (1.0, 2.0, 5.0):
            if base * multiple >= minimum:
                return snap * base * multiple
        return snap * base * 10.0

    def _draw_editor_grid(self) -> None:
        """Faint world-mm grid for editor mode, drawn in GL right after the
        clear so the copper and every other pass paints over it (it is a
        background, not an overlay). 2D only - a grid drawn over the stacked
        layers in 3D would just be visual noise. The spacing snaps to a
        1/2/5×10ⁿ mm value chosen so adjacent lines land roughly 70 px apart
        at the current zoom; every 5th line is drawn slightly brighter as a
        coarse reference.

        Lines are thin world-space quads (1 screen px wide) rather than
        GL_LINES, so they keep the same weight under supersampling. The
        line shader is opaque, so the faint colours are pre-blended with
        the editor background they are drawn onto."""
        mpp = max(float(self._mm_per_pixel), 1e-9)
        step_mm = self.editor_grid_step()
        x_min, x_max, y_min, y_max = self.view_range()
        major_every = 5
        bg = np.asarray(self._bg_editor, dtype=np.float32)

        def _blend(rgb: tuple[int, int, int], a: int) -> np.ndarray:
            c = np.asarray(rgb, dtype=np.float32) / 255.0
            k = a / 255.0
            return bg * (1.0 - k) + c * k

        thin_c = _blend((120, 150, 210), 45)
        thick_c = _blend((140, 170, 230), 90)
        hw = 0.5 * mpp   # half a screen pixel, in mm

        xs = np.arange(math.ceil(x_min / step_mm),
                       math.floor(x_max / step_mm) + 1)
        ys = np.arange(math.ceil(y_min / step_mm),
                       math.floor(y_max / step_mm) + 1)
        n_lines = len(xs) + len(ys)
        if n_lines == 0:
            return
        pos = np.zeros((n_lines, 6, 3), dtype=np.float32)
        col = np.empty((n_lines, 6, 3), dtype=np.float32)
        # Quad corners (two triangles) per line.
        if len(xs):
            x = xs * step_mm
            x0, x1 = x - hw, x + hw
            pos[:len(xs), :, 0] = np.stack([x0, x1, x1, x0, x1, x0], axis=1)
            pos[:len(xs), :, 1] = np.array(
                [y_min, y_min, y_max, y_min, y_max, y_max])
            col[:len(xs)] = np.where(
                (xs % major_every == 0)[:, None, None], thick_c, thin_c)
        if len(ys):
            y = ys * step_mm
            y0, y1 = y - hw, y + hw
            pos[len(xs):, :, 0] = np.array(
                [x_min, x_max, x_max, x_min, x_max, x_min])
            pos[len(xs):, :, 1] = np.stack([y0, y0, y1, y0, y1, y1], axis=1)
            col[len(xs):] = np.where(
                (ys % major_every == 0)[:, None, None], thick_c, thin_c)
        self._draw_grid_quads(pos.reshape(-1, 3), col.reshape(-1, 3))

    # FYTA: the snap grid's lines over the board, white and near solid so
    # they read on any copper colour; every 5th line fully solid.
    _SNAP_LINE_RGBA = (1.0, 1.0, 1.0, 0.55)
    _SNAP_LINE_MAJOR_RGBA = (1.0, 1.0, 1.0, 0.9)

    def _draw_snap_lines(self, step_mm: float) -> None:
        """FYTA: the snap grid every *step_mm* across the view as thin
        white lines (1 px) drawn over the board, so they show on the copper
        the part is drawn over. 2D only."""
        mpp = max(float(self._mm_per_pixel), 1e-9)
        x_min, x_max, y_min, y_max = self.view_range()
        xs = np.arange(math.ceil(x_min / step_mm), math.floor(x_max / step_mm) + 1)
        ys = np.arange(math.ceil(y_min / step_mm), math.floor(y_max / step_mm) + 1)
        n = len(xs) + len(ys)
        if n == 0:
            return
        hw = 0.5 * mpp     # half a screen pixel, in mm
        pos = np.zeros((n, 6, 3), dtype=np.float32)
        col = np.empty((n, 6, 4), dtype=np.float32)
        minor = np.asarray(self._SNAP_LINE_RGBA, dtype=np.float32)
        major = np.asarray(self._SNAP_LINE_MAJOR_RGBA, dtype=np.float32)
        if len(xs):
            x = xs * step_mm
            pos[:len(xs), :, 0] = np.stack([x - hw, x + hw, x + hw, x - hw, x + hw, x - hw],
                                           axis=1)
            pos[:len(xs), :, 1] = np.array([y_min, y_min, y_max, y_min, y_max, y_max])
            col[:len(xs)] = np.where((xs % 5 == 0)[:, None, None], major, minor)
        if len(ys):
            y = ys * step_mm
            pos[len(xs):, :, 0] = np.array([x_min, x_max, x_max, x_min, x_max, x_min])
            pos[len(xs):, :, 1] = np.stack([y - hw, y - hw, y + hw, y - hw, y + hw, y + hw],
                                           axis=1)
            col[len(xs):] = np.where((ys % 5 == 0)[:, None, None], major, minor)
        self._draw_grid_quads(pos.reshape(-1, 3), col.reshape(-1, 4))

    def _draw_grid_quads(self, pos: np.ndarray, col: np.ndarray) -> None:
        """Draw world-space triangles (*pos*, a colour per vertex) in the
        grid's own buffers: RGB through the opaque line shader, RGBA
        through the overlay shader, blended."""
        pos = np.ascontiguousarray(pos, dtype=np.float32)
        col = np.ascontiguousarray(col, dtype=np.float32)
        rgba = col.shape[1] == 4
        if rgba:
            prog = self._overlay_program
            prog.bind()
            prog.setUniformValue(self._overlay_u_mvp_loc, self._current_mvp())
            GL.glEnable(GL.GL_BLEND)
            GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        else:
            prog = self._line_program
            prog.bind()
            prog.setUniformValue(self._line_u_mvp_loc, self._current_mvp())
        self._grid_vao.bind()
        self._grid_pos_vbo.bind()
        self._grid_pos_vbo.allocate(pos.tobytes(), pos.nbytes)
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._grid_pos_vbo.release()
        self._grid_col_vbo.bind()
        self._grid_col_vbo.allocate(col.tobytes(), col.nbytes)
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(1, col.shape[1], GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        self._grid_col_vbo.release()
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, pos.shape[0])
        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        self._grid_vao.release()
        if rgba:
            GL.glDisable(GL.GL_BLEND)
        prog.release()

    def _draw_editor_selection(self, painter: QPainter) -> None:
        """Yellow box around each editor-mode component selection - the
        component's world-space bounding box projected to the screen, so
        it tracks pan / zoom (and the camera in 3D). Same yellow + pixel
        thickness as the selected source / sink marker's box. A marquee
        selection draws one box per enclosed component."""
        if not self._editor_mode or not self._editor_selection_bboxes:
            return
        painter.save()
        pen = QPen(QColor("#ffff00"))
        pen.setWidthF(_EDITOR_SELECTION_BOX_PX)
        pen.setJoinStyle(Qt.MiterJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        for x0, y0, x1, y1 in self._editor_selection_bboxes:
            poly = QPolygonF()
            behind = False
            for wx, wy in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
                px, py = self.world_to_screen(wx, wy, 0.0)
                if px < -1e8 or py < -1e8:   # a corner is behind the camera
                    behind = True
                    break
                poly.append(QPointF(px, py))
            if not behind:
                painter.drawPolygon(poly)
        painter.restore()

    def _draw_editor_marquee(self, painter: QPainter) -> None:
        """Dashed rubber-band rectangle for an in-flight marquee drag.

        Drawn in widget pixels (the band follows the cursor, and a marquee
        drag never pans) with a faint translucent fill so the swept area
        reads at a glance against the copper underneath."""
        if self._marquee_px is None:
            return
        x0, y0, x1, y1 = self._marquee_px
        if self._marquee_snap is not None and self._editor_mode:
            # FYTA: the corners on the host's snap grid, as they will be
            # placed.
            try:
                corners = [self._marquee_snap(*self.screen_to_world(px, py))
                           for px, py in ((x0, y0), (x1, y1))]
                (x0, y0), (x1, y1) = (self.world_to_screen(wx, wy)
                                      for wx, wy in corners)
            except Exception:  # noqa: BLE001 - draw the band as dragged
                logging.getLogger(__name__).debug("Marquee snap failed", exc_info=True)
        rect = QRectF(QPointF(min(x0, x1), min(y0, y1)),
                      QPointF(max(x0, x1), max(y0, y1)))
        painter.save()
        painter.setBrush(QColor(255, 255, 0, 28))
        pen = QPen(QColor("#ffff00"))
        pen.setWidthF(1.0)
        pen.setCosmetic(True)
        pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.drawRect(rect)
        painter.restore()

    def _draw_mesh_failure_outline(self, painter: QPainter) -> None:
        """Dashed red outline around copper that failed FEM meshing."""
        if self._mesh_failure_rings is None:
            return
        painter.save()
        pen = QPen(QColor("#ff4444"))
        pen.setWidthF(max(_EDITOR_SELECTION_BOX_PX, 2.0))
        pen.setStyle(Qt.DashLine)
        pen.setJoinStyle(Qt.MiterJoin)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        for ring in self._mesh_failure_rings:
            if len(ring) < 2:
                continue
            poly = QPolygonF()
            ok = True
            for wx, wy in ring:
                px, py = self.world_to_screen(wx, wy, 0.0)
                if px < -1e8 or py < -1e8:
                    ok = False
                    break
                poly.append(QPointF(px, py))
            if not ok or poly.size() < 2:
                continue
            painter.drawPolygon(poly)
        painter.restore()

    # Copper ROI overlay colours: widen / parallel / via, and the blocked
    # (not feasible as drawn) variant of any of them.
    _ROI_COLORS: dict[str, str] = {
        "widen": "#00e5ff", "parallel": "#ff4fd8", "via": "#ffd600",
    }
    _ROI_BLOCKED_COLOR: str = "#9e9e9e"

    def _draw_roi_highlights(self, painter: QPainter) -> None:
        """Copper ROI suggestions: a solid line along an edge worth widening,
        a dashed outline round a region worth a parallel layer, a ring on a
        via worth doubling - each tagged with its rank in the list."""
        items = self._roi_highlights
        if not items:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        font = painter.font()
        font.setBold(True)
        painter.setFont(font)

        def _proj(wx, wy):
            px, py = self.world_to_screen(wx, wy, 0.0)
            if px < -1e8 or py < -1e8:
                return None
            return QPointF(px, py)

        # Unselected first, so the selected one is drawn on top.
        for item in sorted(items, key=lambda it: bool(it.get("selected"))):
            sel = bool(item.get("selected"))
            color = QColor(self._ROI_BLOCKED_COLOR if item.get("blocked")
                           else self._ROI_COLORS.get(item.get("kind"), "#ffffff"))
            pen = QPen(QColor("#ffffff") if sel else color)
            pen.setCosmetic(True)
            pen.setWidthF(5.0 if sel else 3.0)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            kind = item.get("kind")
            if kind == "parallel":
                pen.setStyle(Qt.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            if kind == "via":
                c = _proj(item.get("x", 0.0), item.get("y", 0.0))
                if c is not None:
                    r = 11.0 if sel else 8.0
                    painter.drawEllipse(c, r, r)
            elif kind == "parallel":
                for ring in item.get("rings") or []:
                    pts = [p for p in (_proj(x, y) for x, y in ring)
                           if p is not None]
                    if len(pts) >= 3:
                        painter.drawPolygon(QPolygonF(pts))
            else:
                pts = [p for p in (_proj(x, y)
                                   for x, y in item.get("coords") or [])
                       if p is not None]
                if len(pts) >= 2:
                    painter.drawPolyline(QPolygonF(pts))
            anchor = _proj(item.get("x", 0.0), item.get("y", 0.0))
            if anchor is not None and item.get("rank"):
                text = str(item["rank"])
                rect = QRectF(anchor.x() + 8, anchor.y() - 22, 20, 18)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(0, 0, 0, 170))
                painter.drawRoundedRect(rect, 4, 4)
                painter.setPen(QPen(QColor("#ffffff") if sel else color))
                painter.drawText(rect, Qt.AlignCenter, text)
        painter.restore()

    def _draw_primitive_selection(self, painter: QPainter) -> None:
        """Dashed yellow outline around the click-selected copper primitive.
        World-mm rings (set via :meth:`set_primitive_selection_outline`)
        projected to screen each frame, so the dashes track pan / zoom and
        the 3D camera. Works in any view mode; same yellow + thickness as
        the editor-mode selection box.

        Projection is one numpy pass over every ring; rings wholly off
        screen or behind the 3D camera are culled, and consecutive points
        landing on the same pixel are dropped, so a Tab-expanded whole-net
        outline costs roughly what is visible rather than what is selected."""
        xy = getattr(self, "_primitive_selection_xy", None)
        starts = getattr(self, "_primitive_selection_starts", None)
        if xy is None or starts is None or not len(xy):
            return
        xs, ys = self._project_points_screen(xy[:, 0], xy[:, 1])
        n = len(xs)
        ends = np.append(starts[1:], n)
        # Per-ring screen bbox, and whether any point fell behind the camera.
        min_x = np.minimum.reduceat(xs, starts)
        max_x = np.maximum.reduceat(xs, starts)
        min_y = np.minimum.reduceat(ys, starts)
        max_y = np.maximum.reduceat(ys, starts)
        w, h = float(self.width()), float(self.height())
        on_screen = ((min_x > -1e8) & (min_y > -1e8)
                     & (max_x >= 0.0) & (min_x <= w)
                     & (max_y >= 0.0) & (min_y <= h))
        if not on_screen.any():
            return
        # Drop a point when it rounds to the same pixel as its predecessor
        # in the same ring (ring starts are always kept).
        rx = np.rint(xs)
        ry = np.rint(ys)
        keep = np.ones(n, dtype=bool)
        keep[1:] = (rx[1:] != rx[:-1]) | (ry[1:] != ry[:-1])
        keep[starts] = True
        painter.save()
        pen = QPen(QColor("#ffff00"))
        pen.setWidthF(_EDITOR_SELECTION_BOX_PX)
        pen.setStyle(Qt.DashLine)
        pen.setJoinStyle(Qt.MiterJoin)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        for i in np.flatnonzero(on_screen):
            s, e = int(starts[i]), int(ends[i])
            m = keep[s:e]
            px = xs[s:e][m].tolist()
            py = ys[s:e][m].tolist()
            if len(px) < 2:
                continue
            painter.drawPolygon(QPolygonF(
                [QPointF(x, y) for x, y in zip(px, py)]))
        painter.restore()

    def _draw_board_origin(self, painter: QPainter) -> None:
        """Draw the board origin glyph - a circle with a cross through it,
        a fixed size in pixels - at world (0 mm, 0 mm), projected through
        :meth:`world_to_screen` so it tracks pan / zoom and the 3D camera.
        White over a dark halo so it reads on copper and background alike.
        Nothing is drawn when the origin is behind the 3D camera or off
        screen."""
        if not self._show_board_origin:
            return
        x_px, y_px = self.world_to_screen(0.0, 0.0)
        r = 7.0
        arm = 12.0
        if (x_px < -arm or y_px < -arm
                or x_px > self.width() + arm
                or y_px > self.height() + arm):
            return
        c = QPointF(x_px, y_px)
        painter.save()
        painter.setBrush(Qt.NoBrush)
        for colour, width in (("#000000", 3.0), ("#ffffff", 1.2)):
            pen = QPen(QColor(colour))
            pen.setWidthF(width)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.drawEllipse(c, r, r)
            painter.drawLine(QPointF(x_px - arm, y_px),
                             QPointF(x_px + arm, y_px))
            painter.drawLine(QPointF(x_px, y_px - arm),
                             QPointF(x_px, y_px + arm))
        painter.restore()

    # Scale bar chip (FYTA): the same box as the title and legend chips, the
    # length above a bracket.
    _SCALE_BAR_MARGIN: float = 8.0
    _SCALE_BAR_PAD_X: float = 8.0
    _SCALE_BAR_PAD_TOP: float = 3.0
    _SCALE_BAR_GAP: float = 3.0
    _SCALE_BAR_TICK: float = 6.0
    _SCALE_BAR_PAD_BOTTOM: float = 6.0

    def scale_bar_layout(self) -> tuple[QRectF, float, str] | None:
        """FYTA: ``(chip rect in widget px, bar length in px, label)`` for
        the scale bar, or None when it isn't drawn: hidden, in 3D, or
        with nothing loaded.

        The chip is centred along the bottom of the view (left of a right
        inset), moved sideways to stay clear of the host's bottom-left
        widget and the bottom-right title chip; with no room between them
        it sits above the title chip, right-aligned with it."""
        if (not self._show_scale_bar or self._view_mode != "2d"
                or self._data_bounds is None):
            return None
        from fypa.viewer.scale_bar import pick_length
        picked = pick_length(float(self._mm_per_pixel), self._scale_bar_imperial)
        if picked is None:
            return None
        length_mm, label = picked
        bar_px = length_mm / float(self._mm_per_pixel)
        fm = QFontMetricsF(QFont("Segoe UI", 9))
        text_w = fm.horizontalAdvance(label)
        chip_w = max(bar_px, text_w) + 2 * self._SCALE_BAR_PAD_X
        chip_h = (self._SCALE_BAR_PAD_TOP + fm.height() + self._SCALE_BAR_GAP
                  + self._SCALE_BAR_TICK + self._SCALE_BAR_PAD_BOTTOM)
        m = self._SCALE_BAR_MARGIN
        view_w = self.width() - self._legend_right_inset
        left = m + (self._bottom_left_inset if self._bottom_left_inset > 0 else 0.0)
        right = view_w - m
        title = self.bottom_right_chip_rect()
        if title is not None:
            right = min(right, title.left() - m)
        bottom = self.height() - m
        if right - left >= chip_w:
            x = min(max((view_w - chip_w) / 2.0, left), right - chip_w)
            y = bottom - chip_h
        else:
            x = (title.right() if title is not None else view_w - m) - chip_w
            y = (title.top() - m if title is not None else bottom) - chip_h
        return QRectF(x, y, chip_w, chip_h), bar_px, label

    def _draw_scale_bar(self, painter: QPainter) -> None:
        """FYTA: draw the scale bar chip (see :meth:`scale_bar_layout`)."""
        layout = self.scale_bar_layout()
        if layout is None:
            return
        rect, bar_px, label = layout
        font = QFont("Segoe UI", 9)
        fm = QFontMetricsF(font)
        painter.save()
        painter.setPen(QColor("#666"))
        painter.setBrush(QBrush(QColor(34, 34, 34, 240)))
        painter.drawRect(rect)
        painter.setFont(font)
        painter.setPen(QColor("#e6e6e6"))
        text_top = rect.top() + self._SCALE_BAR_PAD_TOP
        painter.drawText(QRectF(rect.left(), text_top, rect.width(), fm.height()),
                         int(Qt.AlignHCenter | Qt.AlignVCenter), label)
        # The bracket: a tick at each end joined along the bottom, its
        # ends exactly *bar_px* apart.
        pen = QPen(QColor("#ffffff"))
        pen.setWidthF(1.0)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.setRenderHint(QPainter.Antialiasing, False)
        x0 = rect.center().x() - bar_px / 2.0
        x1 = x0 + bar_px
        y0 = text_top + fm.height() + self._SCALE_BAR_GAP
        y1 = y0 + self._SCALE_BAR_TICK
        painter.drawPolyline(QPolygonF([QPointF(x0, y0), QPointF(x0, y1),
                                        QPointF(x1, y1), QPointF(x1, y0)]))
        painter.restore()

    def _draw_cursor_readout(self, painter: QPainter) -> None:
        """FYTA: the chip beside the cursor (see :meth:`set_cursor_readout`):
        a small crosshair on the snapped point, white over a dark halo, and
        the text in the scale bar's box below right of it, kept in view."""
        if self._cursor_readout is None or not self._cursor_inside:
            return
        text, at = self._cursor_readout
        if at is not None:
            x_px, y_px = self.world_to_screen(at[0], at[1])
        else:
            x_px, y_px = self._last_hover_pixel
        if x_px < -1e8 or y_px < -1e8:
            return
        painter.save()
        if at is not None:
            arm = 6.0
            for colour, width in (("#000000", 3.0), ("#ffffff", 1.2)):
                pen = QPen(QColor(colour))
                pen.setWidthF(width)
                pen.setCosmetic(True)
                painter.setPen(pen)
                painter.drawLine(QPointF(x_px - arm, y_px), QPointF(x_px + arm, y_px))
                painter.drawLine(QPointF(x_px, y_px - arm), QPointF(x_px, y_px + arm))
        font = QFont("Segoe UI", 9)
        fm = QFontMetricsF(font)
        lines = text.split("\n")
        w = max(fm.horizontalAdvance(s) for s in lines) + 12.0
        h = fm.height() * len(lines) + 6.0
        x = x_px + 14.0
        y = y_px + 14.0
        if x + w > self.width() - self._legend_right_inset - 4.0:
            x = x_px - 14.0 - w
        if y + h > self.height() - 4.0:
            y = y_px - 14.0 - h
        rect = QRectF(x, y, w, h)
        painter.setPen(QColor("#666"))
        painter.setBrush(QBrush(QColor(34, 34, 34, 230)))
        painter.drawRect(rect)
        painter.setFont(font)
        painter.setPen(QColor("#e6e6e6"))
        for i, s in enumerate(lines):
            painter.drawText(QRectF(x + 6.0, y + 3.0 + i * fm.height(), w - 12.0, fm.height()),
                             int(Qt.AlignLeft | Qt.AlignVCenter), s)
        painter.restore()

    def _draw_relief_axis(self, painter: QPainter) -> None:
        """Draw the relief axis (see :meth:`set_relief_axis`): a vertical
        ruler from the bottom to the top of the relief, with a tick and a
        value at each entry of ``ticks`` and the unit above it. White over
        a dark halo so it reads on copper and background alike. Ticks
        and values sit on the side of the ruler facing away from the
        copper. Skipped when the ruler is seen too nearly end-on to carry
        labels."""
        placed = self.relief_axis_world()
        if placed is None:
            return
        x, y, z_base, z_top = placed
        ticks, unit, (x_min, x_max, y_min, y_max) = self._relief_axis
        bx, by = self.world_to_screen(x, y, z_base)
        tx, ty = self.world_to_screen(x, y, z_top)
        if min(bx, by, tx, ty) < -1e8:
            return
        length = math.hypot(tx - bx, ty - by)
        if length < 24.0:
            return
        base, top = QPointF(bx, by), QPointF(tx, ty)
        tick_len = 6.0
        # Unit normal of the ruler on screen, turned to point away from
        # the middle of the copper: the side the ticks and values go on.
        nx, ny = (ty - by) / length, -(tx - bx) / length
        mx_px, my_px = self.world_to_screen(
            0.5 * (x_min + x_max), 0.5 * (y_min + y_max),
            0.5 * (z_base + z_top))
        if mx_px > -1e8 and (nx * (mx_px - 0.5 * (bx + tx))
                              + ny * (my_px - 0.5 * (by + ty))) > 0.0:
            nx, ny = -nx, -ny
        painter.save()
        painter.setBrush(Qt.NoBrush)
        font = QFont(painter.font())
        font.setPixelSize(12)
        fm = QFontMetricsF(font)
        cap = fm.capHeight() if fm.capHeight() > 0 else fm.ascent()
        # Tick positions along the ruler, bottom to top. Labels closer
        # together than a line of text are dropped (the tick stays).
        marks: list[tuple[float, float, str]] = []
        last_d: float | None = None
        for t, text in sorted(ticks):
            if not 0.0 <= t <= 1.0:
                continue
            mx = bx + (tx - bx) * t
            my = by + (ty - by) * t
            if last_d is not None and (t * length - last_d) < fm.height():
                text = ""
            else:
                last_d = t * length
            marks.append((mx, my, text))
        for colour, width in (("#000000", 3.5), ("#ffffff", 1.4)):
            pen = QPen(QColor(colour))
            pen.setWidthF(width)
            pen.setCosmetic(True)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.drawLine(base, top)
            for mx, my, _text in marks:
                painter.drawLine(QPointF(mx, my),
                                 QPointF(mx + nx * tick_len,
                                         my + ny * tick_len))
        # Text as an outlined path: a dark rim keeps it legible on any
        # colour without a backing box hiding the copper.
        path = QPainterPath()
        for mx, my, text in marks:
            if not text:
                continue
            w = fm.horizontalAdvance(text)
            # Centre of the text box, just past the end of its tick.
            reach = tick_len + 4.0 + 0.5 * (abs(nx) * w + abs(ny) * cap)
            path.addText(QPointF(mx + nx * reach - 0.5 * w,
                                 my + ny * reach + 0.5 * cap), font, text)
        if unit:
            w = fm.horizontalAdvance(unit)
            # Past the top end, in line with the ruler.
            ux, uy = (tx - bx) / length, (ty - by) / length
            reach = 8.0 + 0.5 * (abs(ux) * w + abs(uy) * cap)
            path.addText(QPointF(tx + ux * reach - 0.5 * w,
                                 ty + uy * reach + 0.5 * cap), font, unit)
        rim = QPen(QColor("#000000"))
        rim.setWidthF(3.0)
        rim.setJoinStyle(Qt.RoundJoin)
        painter.strokePath(path, rim)
        painter.fillPath(path, QBrush(QColor("#ffffff")))
        painter.restore()

    def _draw_current_cuts(self, painter: QPainter) -> None:
        """Draw the host's current cuts: each a magenta line (a colour no
        heatmap scheme uses) on a dark rim, an arrow from its middle showing
        the positive direction (to the right of first -> second point), and
        its label in a dark box past the line's right-hand end on screen -
        the end the user usually leaves in a gap, so the label sits off the
        copper and stays with the line at any zoom. A label that would
        cover another label or any cut's line moves aside
        (:func:`_place_label_rect`). The text is drawn
        as text (hinted, pixel-aligned), not as outline paths, so it stays
        sharp. Warning rows (a partial cut) are orange."""
        cuts = self._current_cuts
        if not cuts:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        font = QFont(painter.font())
        font.setPixelSize(13)
        font.setWeight(QFont.DemiBold)
        fm = QFontMetricsF(font)
        line_h = float(math.ceil(fm.height()))
        pad_x, pad_y = 5.0, 3.0
        bounds = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
        placed: list[QRectF] = []
        labels: list[tuple[QRectF, list]] = []
        pending: list[tuple[list[QRectF], list]] = []
        segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
        painter.setBrush(Qt.NoBrush)
        for cut in cuts:
            (ax, ay), (bx, by) = cut["a"], cut["b"]
            length = math.hypot(bx - ax, by - ay)
            if length <= 0.0:
                continue
            a_px = self.world_to_screen(ax, ay)
            b_px = self.world_to_screen(bx, by)
            mx, my = 0.5 * (ax + bx), 0.5 * (ay + by)
            m_px = self.world_to_screen(mx, my)
            # Positive direction in world, projected so a flipped view
            # still points the right way on screen.
            n_px = self.world_to_screen(mx + (by - ay) / length,
                                        my - (bx - ax) / length)
            if min(a_px[0], b_px[0], m_px[0], n_px[0]) < -1e8:
                continue
            ux, uy = n_px[0] - m_px[0], n_px[1] - m_px[1]
            un = math.hypot(ux, uy)
            if un <= 0.0:
                continue
            ux, uy = ux / un, uy / un
            seg_px = math.hypot(b_px[0] - a_px[0], b_px[1] - a_px[1])
            # The arrow shrinks with the line when zoomed out, and goes
            # when the line is too short to carry one.
            arrow_px = min(30.0, 0.3 * seg_px)
            strokes = [(QPointF(*a_px), QPointF(*b_px))]
            if arrow_px >= 8.0:
                mid = QPointF(m_px[0], m_px[1])
                tip = QPointF(m_px[0] + ux * arrow_px,
                              m_px[1] + uy * arrow_px)
                head = 0.3 * arrow_px
                strokes += [
                    (mid, tip),
                    (tip, QPointF(tip.x() - ux * head - uy * head * 0.6,
                                  tip.y() - uy * head + ux * head * 0.6)),
                    (tip, QPointF(tip.x() - ux * head + uy * head * 0.6,
                                  tip.y() - uy * head - ux * head * 0.6)),
                ]
            for colour, width in (("#000000", 4.0), ("#ff4fd8", 2.0)):
                pen = QPen(QColor(colour))
                pen.setWidthF(width)
                pen.setCosmetic(True)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                for p0, p1 in strokes:
                    painter.drawLine(p0, p1)
            segments += [((p0.x(), p0.y()), (p1.x(), p1.y()))
                         for p0, p1 in strokes]
            lines = cut.get("lines") or []
            if not lines:
                continue
            box_w = math.ceil(
                max(fm.horizontalAdvance(t) for t, _w in lines) + 2 * pad_x)
            box_h = math.ceil(line_h * len(lines) + 2 * pad_y)
            # Past an end, along the line, clear of it: the right-hand end
            # first, then the other.
            cands = []
            ends = (b_px, a_px) if b_px[0] >= a_px[0] else (a_px, b_px)
            for end, other in (ends, ends[::-1]):
                dx, dy = end[0] - other[0], end[1] - other[1]
                dn = math.hypot(dx, dy)
                dx, dy = (dx / dn, dy / dn) if dn > 0.0 else (1.0, 0.0)
                reach = 10.0 + 0.5 * (abs(dx) * box_w + abs(dy) * box_h)
                cands.append(QRectF(round(end[0] + dx * reach - 0.5 * box_w),
                                    round(end[1] + dy * reach - 0.5 * box_h),
                                    box_w, box_h))
            pending.append((cands, lines))
        # Labels after every line, placed clear of all of them and of each
        # other, so no cut's line runs under a label.
        for cands, lines in pending:
            rect = _place_label_rect(cands, placed, segments, bounds)
            placed.append(rect)
            labels.append((rect, lines))
        painter.setFont(font)
        for rect, lines in labels:
            border = QPen(QColor("#ff4fd8"))
            border.setWidthF(1.0)
            border.setCosmetic(True)
            painter.setPen(border)
            painter.setBrush(QBrush(QColor(18, 18, 18, 225)))
            painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5),
                                    4.0, 4.0)
            base = rect.top() + pad_y + fm.ascent()
            for i, (text, warn) in enumerate(lines):
                painter.setPen(QColor("#ffb74d" if warn else "#ffffff"))
                painter.drawText(QPointF(rect.left() + pad_x,
                                         round(base + i * line_h)), text)
        painter.restore()

    def _draw_measurement_line(self, painter: QPainter) -> None:
        """Draw the host-supplied measurement line (Shift-drag voltage
        probe) as a thin white segment in pixel space, plus a small
        filled circle at the origin endpoint so the anchor point is
        obvious at a glance. World-mm endpoints are projected through
        :meth:`world_to_screen` so the line tracks pan/zoom and the 3D
        camera correctly."""
        if self._measurement_line is None:
            return
        x0_mm, y0_mm, x1_mm, y1_mm = self._measurement_line
        x0_px, y0_px = self.world_to_screen(x0_mm, y0_mm)
        x1_px, y1_px = self.world_to_screen(x1_mm, y1_mm)
        # world_to_screen returns -1e9 sentinels for behind-camera points
        # in 3D - drop the line entirely if either endpoint is invalid.
        if min(x0_px, x1_px) < -1e8 or min(y0_px, y1_px) < -1e8:
            return
        painter.save()
        p0, p1 = QPointF(x0_px, y0_px), QPointF(x1_px, y1_px)
        if self._measurement_cut:
            # A current cut being drawn (Shift+Ctrl): yellow on a dark rim,
            # smoothed, so it reads apart from the white measure and on
            # yellow copper.
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setBrush(Qt.NoBrush)
            for colour, width in (("#000000", 4.0), ("#ffd54a", 2.0)):
                pen = QPen(QColor(colour))
                pen.setWidthF(width)
                pen.setCosmetic(True)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                painter.drawLine(p0, p1)
            pen = QPen(QColor("#000000"))
            pen.setWidthF(1.5)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(QBrush(QColor("#ffd54a")))
            painter.drawEllipse(p0, 4.0, 4.0)
            painter.restore()
            return
        painter.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(QColor("#ffffff"))
        pen.setWidthF(1.0)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawLine(p0, p1)
        # Origin marker: small filled white disc anchored at (x0, y0).
        # 3 px radius reads at any zoom level without obscuring the
        # underlying copper.
        painter.setBrush(QBrush(QColor("#ffffff")))
        painter.drawEllipse(QPointF(x0_px, y0_px), 3.0, 3.0)
        painter.restore()

    def _draw_overlay_labels(self, painter: QPainter,
                              on_top: bool = False) -> None:
        """Draw the overlay text labels (reference designators) as world-
        anchored text that tracks pan / zoom. The font size follows each
        label's world-mm height; labels too small to read at the current
        zoom are skipped (keeps the canvas uncluttered and the painter
        cheap on dense boards).

        ``on_top`` selects which pass to draw: ``False`` for labels that
        sit beneath the marker dots (silkscreen designators), ``True``
        for labels that need to sit above them (via-span text inside the
        via). Labels opt in to the top pass with ``on_top: True`` in the
        label dict; everything else defaults to the under pass.
        """
        if not self._overlay_labels:
            return
        mpp = max(float(self._mm_per_pixel), 1e-9)
        w, h = self.width(), self.height()
        painter.save()
        font = QFont(painter.font())
        # Batch-project every anchor for this pass in one call - in 3D this
        # builds the MVP once instead of once per label (world_to_screen rebuilds
        # it every call). _project_points_screen matches world_to_screen element
        # for element, so culling / positioning below is unchanged; only the
        # projection is vectorised (matches how _draw_markers already works).
        pass_labels = [lab for lab in self._overlay_labels
                       if bool(lab.get("on_top", False)) == on_top]
        n_pass = len(pass_labels)
        if n_pass:
            _xs = np.fromiter((float(l["x"]) for l in pass_labels),
                              np.float64, n_pass)
            _ys = np.fromiter((float(l["y"]) for l in pass_labels),
                              np.float64, n_pass)
            z_key = "bottom_z" if self.from_bottom else "z"
            _zs = np.fromiter((float(l.get(z_key, l.get("z", 0.0)) or 0.0)
                               for l in pass_labels), np.float64, n_pass)
            _px_arr, _py_arr = self._project_points_screen(_xs, _ys, _zs)
        # FYTA: a label with a "face" (+1 up, -1 down: printed on a face of
        # the board) shows in 3D only while that face is toward the camera.
        cam_z = self._camera_position()[2] if self._view_mode == "3d" else None
        for _i, lab in enumerate(pass_labels):
            text = lab.get("text") or ""
            if not text:
                continue
            face = lab.get("face")
            if face and cam_z is not None and (cam_z - float(_zs[_i])) * face <= 0:
                continue
            px, py = float(_px_arr[_i]), float(_py_arr[_i])
            if px < -1e8 or py < -1e8:
                continue  # behind the 3D camera
            if px < -200 or px > w + 200 or py < -200 or py > h + 200:
                continue
            size_px = float(lab.get("height_mm", 1.0) or 1.0) / mpp
            if size_px < 5.0:
                continue  # too small to read at this zoom - skip
            font.setPixelSize(int(round(min(size_px, 48.0))))
            painter.setFont(font)
            painter.setPen(QPen(QColor(lab.get("color", "#d0d0d0"))))
            rot = float(lab.get("rotation_deg", 0.0) or 0.0) % 360.0
            centered = bool(lab.get("center", False))
            if centered:
                fm = QFontMetricsF(font)
                tw = fm.horizontalAdvance(text)
                # Cap-height-based vertical centre - keeps the glyph body
                # visually centred on the anchor instead of dropping the
                # baseline onto it.
                th = fm.capHeight() if fm.capHeight() > 0 else fm.ascent()
                dx = -tw * 0.5
                dy = th * 0.5
            else:
                dx = 0.0
                dy = 0.0
            if lab.get("wire"):
                path = QPainterPath()
                path.addText(QPointF(dx, dy), font, text)
                painter.save()
                painter.translate(px, py)
                painter.rotate(-rot)
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(path)
                painter.restore()
            elif rot != 0.0 or lab.get("mirrored"):
                painter.save()
                painter.translate(px, py)
                painter.rotate(-rot)  # screen y is down; Altium rotates CCW
                if lab.get("mirrored"):
                    painter.scale(-1., 1.)
                painter.drawText(QPointF(dx, dy), text)
                painter.restore()
            else:
                painter.drawText(QPointF(px + dx, py + dy), text)
        painter.restore()

    def _draw_markers(self, painter: QPainter, groups: list[MarkerGroup]) -> None:
        """QPainter glyphs - the fallback when the GL marker program is
        unavailable (always on top; see :meth:`_draw_markers_gl`)."""
        if not groups:
            return
        mpp = max(float(self._mm_per_pixel), 1e-9)
        for group in groups:
            if group.xs.size == 0:
                continue
            fill = QBrush(QColor(group.color))
            pen = QPen(QColor(group.edge_color))
            pen.setWidthF(group.edge_width)
            painter.setBrush(fill)
            painter.setPen(pen)
            default_size = float(group.size)
            zs = group.zs
            wdiams = group.world_diameters_mm
            obrounds = group.world_obrounds
            min_px = float(group.min_pixel_diameter)
            # Per-marker layer-colour ring (drawn as an enlarged glyph
            # behind the marker so the colour peeks out as a band around
            # its edge). Only consulted when both a width and a colour
            # list are supplied.
            ring_colors = group.ring_colors
            ring_w = float(group.ring_width)
            rings_on = ring_w > 0.0 and ring_colors is not None
            # Project + size + viewport-cull the whole group in numpy - one MVP
            # matmul (3D) or affine (2D) instead of a per-marker world_to_screen
            # Python call, and the QPainter loop below runs only over the
            # on-screen survivors. World-space sizing scales each marker with
            # zoom but never below ``min_pixel_diameter``.
            px_arr, py_arr = self._project_points_screen(group.xs, group.ys, zs)
            if wdiams is not None:
                sizes = np.maximum(
                    np.asarray(wdiams, dtype=np.float64) / mpp, min_px)
            else:
                sizes = np.full(group.xs.size, default_size, dtype=np.float64)
            w_px = float(self.width())
            h_px = float(self.height())
            visible = ((px_arr >= -sizes) & (px_arr <= w_px + sizes)
                       & (py_arr >= -sizes) & (py_arr <= h_px + sizes))
            for i in np.nonzero(visible)[0]:
                i = int(i)
                px = float(px_arr[i])
                py = float(py_arr[i])
                size = float(sizes[i])
                wx = float(group.xs[i])
                wy = float(group.ys[i])
                wz = float(zs[i]) if zs is not None else 0.0
                # Slotted-drill marker: draw a capsule sized + oriented to the
                # slot. The long-axis endpoints are projected through the same
                # world→screen transform as the centre, so the on-screen length
                # and angle stay correct under any pan / zoom / y-flip; the
                # short axis (width) scales with zoom, floored at min_px.
                ob = obrounds[i] if obrounds is not None else None
                if ob is not None:
                    length_mm, width_mm, rot_deg, rounded = ob
                    th = math.radians(rot_deg)
                    hx = 0.5 * length_mm * math.cos(th)
                    hy = 0.5 * length_mm * math.sin(th)
                    sx1, sy1 = self.world_to_screen(wx + hx, wy + hy, wz)
                    sx2, sy2 = self.world_to_screen(wx - hx, wy - hy, wz)
                    length_px = math.hypot(sx1 - sx2, sy1 - sy2)
                    width_px = max(float(width_mm) / mpp, min_px)
                    ang = math.atan2(sy1 - sy2, sx1 - sx2)
                    self._draw_obround(painter, px, py, length_px,
                                       width_px, ang, rounded)
                    continue
                rc = ring_colors[i] if rings_on else None
                if rc:
                    # Stroke the SAME-size glyph with a thick layer-colour
                    # pen, then draw the opaque marker on top. A stroke has
                    # uniform perpendicular width on every edge (unlike a
                    # scaled-up fill, which balloons the corners), so the
                    # band reads as an even outline; the marker covers its
                    # inner half, leaving a ~ring_w band of layer colour.
                    # Round joins keep triangle/diamond corners clean.
                    ring_pen = QPen(QColor(rc))
                    ring_pen.setWidthF(2.0 * ring_w)
                    ring_pen.setJoinStyle(Qt.RoundJoin)
                    painter.setPen(ring_pen)
                    painter.setBrush(Qt.NoBrush)
                    self._draw_symbol(painter, px, py, group.symbol, size)
                    painter.setBrush(fill)
                    painter.setPen(pen)
                self._draw_symbol(painter, px, py, group.symbol, size)

    @staticmethod
    def _draw_obround(painter: QPainter, px: float, py: float,
                      length_px: float, width_px: float,
                      angle_rad: float, rounded: bool = True) -> None:
        """Draw a slot marker centred at ``(px, py)`` with the given
        screen-space length, width and orientation. ``rounded`` selects an
        obround / stadium (radius = width / 2, matching Altium's rounded slot
        and the filled overlay) versus a square-cornered rectangle (Altium's
        "Rectangular" hole). Used for slotted drill markers."""
        r = 0.5 * max(width_px, 0.0)
        length_px = max(length_px, width_px)  # never shorter than a circle
        painter.save()
        painter.translate(px, py)
        painter.rotate(math.degrees(angle_rad))
        rect = QRectF(-0.5 * length_px, -r, length_px, 2.0 * r)
        if rounded:
            painter.drawRoundedRect(rect, r, r)
        else:
            painter.drawRect(rect)
        painter.restore()

    @staticmethod
    def _draw_symbol(painter: QPainter, px: float, py: float,
                     symbol: str, size: float) -> None:
        """Draw a single marker centred at (px, py) at the given pixel
        size. Pixel-mode: marker doesn't scale with zoom."""
        r = size * 0.5
        if symbol == "o":
            painter.drawEllipse(QPointF(px, py), r, r)
        elif symbol == "s":
            painter.drawRect(QRectF(px - r, py - r, size, size))
        elif symbol == "d":
            poly = QPolygonF([
                QPointF(px, py - r),
                QPointF(px + r, py),
                QPointF(px, py + r),
                QPointF(px - r, py),
            ])
            painter.drawPolygon(poly)
        elif symbol == "star":
            # 5-pointed star - outer radius r, inner radius r*0.4.
            outer = r
            inner = r * 0.4
            poly = QPolygonF()
            for k in range(10):
                angle = -math.pi / 2.0 + k * math.pi / 5.0
                rad = outer if (k % 2 == 0) else inner
                poly.append(QPointF(px + rad * math.cos(angle),
                                    py + rad * math.sin(angle)))
            painter.drawPolygon(poly)
        elif symbol == "tri_up":
            # Equilateral upward-pointing triangle, apex at top.
            painter.drawPolygon(QPolygonF([
                QPointF(px,             py - r),
                QPointF(px + r * 0.866, py + r * 0.5),
                QPointF(px - r * 0.866, py + r * 0.5),
            ]))
        elif symbol == "tri_down":
            # Equilateral downward-pointing triangle, apex at bottom.
            painter.drawPolygon(QPolygonF([
                QPointF(px,             py + r),
                QPointF(px + r * 0.866, py - r * 0.5),
                QPointF(px - r * 0.866, py - r * 0.5),
            ]))
        elif symbol in ("tri_up_box", "tri_down_box"):
            # Tight selection box around a tri_up / tri_down glyph of the
            # same `size`. The triangle is NOT centred within its `size`
            # square (apex at ±r, base at ∓0.5r), so a plain centred
            # square leaves a gap one side and clips the apex on the
            # other - this draws the triangle's true bounding rectangle
            # instead, plus a hairline pad so the box stroke clears the
            # triangle's own outline.
            pad = 2.0
            half_w = r * 0.866 + pad
            if symbol == "tri_up_box":
                y0, y1 = py - r - pad, py + r * 0.5 + pad
            else:
                y0, y1 = py - r * 0.5 - pad, py + r + pad
            painter.drawRect(QRectF(px - half_w, y0, 2.0 * half_w, y1 - y0))
        elif symbol == "bolt":
            # Lightning bolt - 7-point concave polygon. Geometry lifted
            # from the Material Design ``flash_on`` icon and normalised
            # to ±1 from the marker centre.
            pts = (
                (-0.50, -1.00),
                (-0.20, -0.20),
                ( 0.10, -0.20),
                ( 0.50, -1.00),
                ( 0.20,  0.10),
                ( 0.50,  0.10),
                (-0.20,  1.00),
            )
            painter.drawPolygon(QPolygonF([
                QPointF(px + dx * r, py + dy * r) for dx, dy in pts
            ]))
        elif symbol == "flame":
            painter.drawPolygon(QPolygonF([
                QPointF(px + dx * r, py + dy * r) for dx, dy in _FLAME_PTS
            ]))
        elif symbol == "target":
            # Bullseye - outer filled circle in the marker's brush
            # colour, with a small contrasting centre dot stamped on
            # top so it reads as a target / "here" pin at any zoom.
            painter.drawEllipse(QPointF(px, py), r, r)
            pen = painter.pen()
            painter.save()
            painter.setBrush(QBrush(pen.color()))
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPointF(px, py), r * 0.35, r * 0.35)
            painter.restore()
        else:
            painter.drawEllipse(QPointF(px, py), r, r)

    def _overlay_chip_layout(self, html: str, anchor_right: bool):
        """The chip's laid-out document and its rect in widget px, or None
        when there is no text."""
        if not html:
            return None
        # Cache the parsed + laid-out QTextDocument keyed on the HTML. The chip
        # content is static while panning/zooming (only its position moves), so
        # this skips the setHtml + adjustSize reparse every frame; only
        # drawContents (the actual paint) runs per frame. The cache is capped -
        # the HTML changes when the probe readout does, but only a couple of
        # chips are ever live.
        cache = getattr(self, "_overlay_chip_doc_cache", None)
        if cache is None:
            cache = self._overlay_chip_doc_cache = {}
        entry = cache.get(html)
        if entry is None:
            doc = QTextDocument()
            doc.setDefaultFont(QFont("Segoe UI", 9))
            # Force light text - the dark chip background otherwise eats the
            # default near-black foreground.
            doc.setDefaultStyleSheet(
                "body, p, table, td, span { color: #e6e6e6; }")
            doc.setHtml(f'<span style="color:#e4edf9">{html}</span>')
            doc.adjustSize()
            if len(cache) > 8:
                cache.clear()
            entry = cache[html] = (doc, doc.size())
        doc, size = entry
        margin = 8
        chip_w = size.width() + 12
        chip_h = size.height() + 6
        if anchor_right or self._overlay_text_right:
            x = self.width() - chip_w - margin - self._legend_right_inset
        else:
            x = margin
        if not anchor_right and self._overlay_text_right:
            # FYTA: bottom-right corner, so the legend keeps the top right.
            y = max(margin, self.height() - chip_h - margin)
        else:
            y = margin
        return doc, QRectF(x, y, chip_w, chip_h)

    def bottom_right_chip_rect(self) -> QRectF | None:
        """Where the title chip sits when it is in the bottom-right corner
        (set_overlay_text_right), or None when it isn't there or is empty.
        Lets the host stack its own widgets above it."""
        if not self._overlay_text_right:
            return None
        layout = self._overlay_chip_layout(self._overlay_top_left_html, False)
        return None if layout is None else layout[1]

    def _draw_overlay_chip(self, painter: QPainter, html: str,
                           anchor_right: bool) -> None:
        layout = self._overlay_chip_layout(html, anchor_right)
        if layout is None:
            return
        doc, rect = layout
        x, y, chip_w, chip_h = rect.x(), rect.y(), rect.width(), rect.height()
        # Background + border in one drawRect. Setting BOTH pen and
        # brush explicitly here is critical - _draw_markers leaves the
        # painter's brush set to whatever the last marker group used
        # (e.g. the yellow Vias-tab "Go" highlight), and drawRect would
        # otherwise re-fill the chip interior with that leftover brush.
        painter.save()
        painter.setPen(QColor("#666"))
        painter.setBrush(QBrush(QColor(34, 34, 34, 240)))
        painter.drawRect(QRectF(x, y, chip_w, chip_h))
        # Text.
        painter.translate(x + 6, y + 3)
        doc.drawContents(painter)
        painter.restore()

    # Top-right legend chip - manual layout (instead of QTextDocument) so
    # we can compute exact per-row rects for click hit-testing and draw a
    # diagonal slash across rows whose ``hidden`` flag is set. Layout
    # mirrors the table the plain-HTML legend used: glyph swatch column,
    # gap, label column, with uniform row height.
    _LEGEND_MARGIN: float = 8.0     # chip-to-widget-edge padding
    _LEGEND_PAD_X: float = 6.0      # chip interior horizontal padding
    _LEGEND_PAD_Y: float = 3.0      # chip interior vertical padding
    _LEGEND_SWATCH_W: float = 16.0  # glyph column width
    _LEGEND_LABEL_GAP: float = 6.0  # px between glyph and label

    def _draw_legend_chip(self, painter: QPainter) -> None:
        rows = self._overlay_top_right_legend
        if not rows:
            return
        label_font = QFont("Segoe UI", 9)
        glyph_font = QFont("Segoe UI", 11)
        label_fm = QFontMetricsF(label_font)
        glyph_fm = QFontMetricsF(glyph_font)
        row_h = max(label_fm.height(), glyph_fm.height()) + 2.0

        label_w = 0.0
        for r in rows:
            label_w = max(label_w, label_fm.horizontalAdvance(r.label))

        content_w = (self._LEGEND_SWATCH_W + self._LEGEND_LABEL_GAP
                     + label_w)
        chip_w = content_w + 2 * self._LEGEND_PAD_X
        chip_h = row_h * len(rows) + 2 * self._LEGEND_PAD_Y
        x = (self.width() - chip_w - self._LEGEND_MARGIN
             - self._legend_right_inset)
        y = self._LEGEND_MARGIN

        painter.save()
        painter.setPen(QColor("#666"))
        painter.setBrush(QBrush(QColor(34, 34, 34, 240)))
        painter.drawRect(QRectF(x, y, chip_w, chip_h))

        for i, r in enumerate(rows):
            row_y = y + self._LEGEND_PAD_Y + i * row_h
            self._legend_row_rects.append(
                (QRectF(x, row_y, chip_w, row_h), r.key))

            glyph_rect = QRectF(x + self._LEGEND_PAD_X, row_y,
                                self._LEGEND_SWATCH_W, row_h)
            if r.symbol:
                painter.save()
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(QColor(r.color)))
                c = glyph_rect.center()
                self._draw_symbol(painter, c.x(), c.y(), r.symbol,
                                  min(glyph_fm.height() * 0.8, row_h - 2.0))
                painter.restore()
            else:
                painter.setFont(glyph_font)
                painter.setPen(QColor(r.color))
                painter.drawText(glyph_rect,
                                 Qt.AlignVCenter | Qt.AlignHCenter, r.glyph)

            label_rect = QRectF(
                x + self._LEGEND_PAD_X + self._LEGEND_SWATCH_W
                + self._LEGEND_LABEL_GAP,
                row_y, label_w, row_h)
            painter.setFont(label_font)
            painter.setPen(QColor("#e6e6e6"))
            painter.drawText(label_rect,
                             Qt.AlignVCenter | Qt.AlignLeft, r.label)

            if r.hidden:
                # Diagonal slash matching the eye-icon off-state - drawn
                # across the row's interior so both the swatch and label
                # read as "visibility off". Same bright neutral tone as
                # the label text so it stays visible on any swatch colour.
                slash_pen = QPen(QColor("#e6e6e6"))
                slash_pen.setWidthF(1.6)
                slash_pen.setCapStyle(Qt.RoundCap)
                painter.setPen(slash_pen)
                painter.setBrush(Qt.NoBrush)
                m = 2.0
                x0 = x + self._LEGEND_PAD_X - m
                x1 = x + chip_w - self._LEGEND_PAD_X + m
                y0 = row_y + row_h - m
                y1 = row_y + m
                painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))
        painter.restore()

    def _legend_row_key_at(self, pos) -> str | None:
        """Return the key of the legend row under ``pos`` (a QPointF in
        widget pixels), or ``None`` if the point doesn't land on a row."""
        for rect, key in self._legend_row_rects:
            if rect.contains(pos):
                return key
        return None

    # ------------------------------------------------------------------
    # Mouse interaction (matches Altium's PCB view conventions)
    #   Both modes: RightDrag = pan, Wheel = zoom, LeftClick = clicked,
    #               MiddleDrag vertical = exponential zoom
    #   3D mode also: Shift+RightDrag = rotate (orbit around the board
    #               point under the cursor). In 3D, pan, wheel and middle
    #               zoom also act on that point (see _pick_point_3d).
    #   Left-drag (any mode) is just drag-detection so the click-clears-
    #   highlight handler can ignore accidental tiny drags.
    # ------------------------------------------------------------------

    # Pixels of drag per degree of yaw/pitch in 3D rotate mode.
    _ROTATE_PIXELS_PER_DEG: float = 4.0
    # 2D middle-button zoom sensitivity: number of pixels of vertical
    # drag that doubles / halves the visible mm/pixel. Drag UP zooms IN
    # (smaller mm/pixel), drag DOWN zooms OUT.
    _MIDDLE_ZOOM_PIXELS_PER_DOUBLING: float = 150.0

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton:
            # Top-right legend chip: a click on a row toggles that marker
            # category's visibility. Handled before anything else so it
            # never starts a pan / marker-drag gesture.
            row_key = self._legend_row_key_at(ev.position())
            if row_key is not None:
                self.legendRowClicked.emit(row_key)
                # Suppress the matching release so the empty-space click
                # handler doesn't also fire (see _legend_press_consumed).
                self._legend_press_consumed = True
                ev.accept()
                return
            # Editor mode: a left press that lands on a draggable free
            # marker becomes a marker drag rather than a pan / click. Same
            # for a What-If punched via while punching.
            if (self._marker_drag_allowed()
                    and self._view_mode == "2d"
                    and self._editor_drag_hit_test is not None):
                wx, wy = self.screen_to_world(ev.position().x(),
                                              ev.position().y())
                try:
                    on_marker = bool(self._editor_drag_hit_test(wx, wy))
                except Exception:
                    on_marker = False
                if on_marker:
                    self._editor_drag_active = True
                    self._press_origin = None
                    self._is_panning = False
                    self._apply_editor_cursor("closed")
                    self.editorDragStarted.emit(wx, wy)
                    ev.accept()
                    return
            # FYTA: a 3D editor handle under the press is dragged.
            if self._on_editor_handle(ev.position()):
                self._editor_handle_drag = True
                self._press_origin = None
                self._is_panning = False
                self._apply_editor_cursor("closed")
                self.editorHandleDragStarted.emit(float(ev.position().x()),
                                                  float(ev.position().y()))
                ev.accept()
                return
            self._press_origin = QPointF(ev.position())
            self._press_center = (self._view_center_x, self._view_center_y)
            self._is_panning = False
            # Editor-mode marquee: the press landed on empty space (the
            # marker hit-test above already claimed a press over a marker),
            # so this drag becomes a rubber band. Latch the modifiers now -
            # the user may release Shift mid-drag and still expect the
            # gesture they started.
            self._marquee_px = None
            mods = ev.modifiers()
            self._marquee_mods = (bool(mods & Qt.ShiftModifier),
                                  bool(mods & Qt.ControlModifier))
            ev.accept()
            return
        if ev.button() == Qt.RightButton:
            # Right-button pans (both modes); Shift+Right rotates in 3D.
            # 3D: both act on the board point under the cursor - the pan
            # keeps it under the cursor, the orbit pivots on it - so
            # re-base the target to its depth first (no visible change).
            if self._view_mode == "3d":
                pivot = self._pick_point_3d(ev.position().x(),
                                            ev.position().y())
                self._rebase_target_to(pivot)
                self._right_press_pivot = pivot
            self._right_press_origin = QPointF(ev.position())
            self._right_press_center = (
                self._view_center_x, self._view_center_y,
            )
            self._right_press_target = self._cam_target
            self._right_press_yaw = self._cam_yaw_deg
            self._right_press_pitch = self._cam_pitch_deg
            self._right_press_mpp = self._mm_per_pixel
            self._right_press_shift = bool(ev.modifiers() & Qt.ShiftModifier)
            self._right_is_dragging = False
            ev.accept()
            return
        if ev.button() == Qt.MiddleButton:
            # Hold-and-drag zoom in either mode. Vertical drag scales
            # exponentially (drag up = zoom in, drag down = zoom out).
            pos = ev.position()
            self._middle_press_origin = QPointF(pos)
            if self._view_mode == "2d":
                # 2D: pivot around the world point under the press cursor.
                self._middle_press_world = self.screen_to_world(pos.x(), pos.y())
                self._middle_press_mpp = self._mm_per_pixel
            else:
                # 3D: move the camera toward / away from the board point
                # under the press cursor.
                pivot = self._pick_point_3d(pos.x(), pos.y())
                self._rebase_target_to(pivot)
                self._middle_press_pivot = pivot
                self._middle_press_target = self._cam_target
                self._middle_press_distance = self._cam_distance
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        pos = ev.position()
        self._cursor_inside = True
        # Editor-mode free-marker drag - report the cursor world position
        # to the host and skip every pan / hover code path below.
        if self._editor_drag_active:
            wx, wy = self.screen_to_world(pos.x(), pos.y())
            self._last_hover_pixel = (float(pos.x()), float(pos.y()))
            self.editorDragMoved.emit(wx, wy)
            return
        if self._editor_handle_drag:                # FYTA: a 3D handle
            self.editorHandleDragMoved.emit(float(pos.x()), float(pos.y()))
            return
        # Hover cursor (priority: ongoing gesture > legend chip hover >
        # editor free-marker hover > default). Skip entirely while a
        # press is in flight so a pan/drag doesn't fight the cursor
        # update.
        if (self._press_origin is None
                and self._right_press_origin is None
                and self._middle_press_origin is None):
            if self._legend_row_key_at(pos) is not None:
                self._apply_editor_cursor("pointing")
            elif (self._marker_drag_allowed()
                    and self._view_mode == "2d"
                    and self._editor_drag_hit_test is not None):
                hx, hy = self.screen_to_world(pos.x(), pos.y())
                try:
                    over = bool(self._editor_drag_hit_test(hx, hy))
                except Exception:
                    over = False
                self._apply_editor_cursor("open" if over else "default")
            elif self._on_editor_handle(pos):        # FYTA: over a 3D handle
                self._apply_editor_cursor("open")
            else:
                self._apply_editor_cursor("default")
        # Left-button drag is no longer wired to pan. We only track its
        # drag-distance so the click-clears-highlight handler can ignore
        # accidental movements.
        if self._press_origin is not None:
            dx_px = pos.x() - self._press_origin.x()
            dy_px = pos.y() - self._press_origin.y()
            if not self._is_panning and (
                abs(dx_px) > self._CLICK_DRAG_THRESHOLD_PX
                or abs(dy_px) > self._CLICK_DRAG_THRESHOLD_PX
            ):
                self._is_panning = True
            # Past the threshold in 2D editor mode the drag is a marquee.
            # ``_is_panning`` already suppresses the release-click, so the
            # band costs nothing but the repaint.
            if (self._is_panning
                    and (self._editor_mode or self._punch_mode)
                    and self._view_mode == "2d"):
                self._marquee_px = (float(self._press_origin.x()),
                                    float(self._press_origin.y()),
                                    float(pos.x()), float(pos.y()))
                self.update()
                if self._editor_mode:
                    wx0, wy0 = self.screen_to_world(self._marquee_px[0],
                                                    self._marquee_px[1])
                    wx1, wy1 = self.screen_to_world(pos.x(), pos.y())
                    self.editorMarqueeMoved.emit(wx0, wy0, wx1, wy1)

        # --- Right-button drag ---
        # 2D: pan the orthographic view.
        # 3D: pan the camera target (no shift) or rotate (Shift held).
        if self._right_press_origin is not None:
            dx_px = pos.x() - self._right_press_origin.x()
            dy_px = pos.y() - self._right_press_origin.y()
            if not self._right_is_dragging and (
                abs(dx_px) > self._CLICK_DRAG_THRESHOLD_PX
                or abs(dy_px) > self._CLICK_DRAG_THRESHOLD_PX
            ):
                self._right_is_dragging = True
            if self._right_is_dragging and self._view_mode == "2d":
                cx0, cy0 = self._right_press_center
                mpp = self._right_press_mpp
                new_cx = cx0 - dx_px * mpp * self._x_direction
                new_cy = cy0 + dy_px * mpp
                self.set_view_center_scale(new_cx, new_cy, mpp)
            elif self._right_is_dragging and self._view_mode == "3d":
                if self._right_press_shift:
                    # Rotate. Yaw is INVERTED relative to the raw dx so
                    # the model orbits with the drag (drag-right makes
                    # the right-hand side of the board come toward the
                    # camera, matching Altium / SolidWorks convention).
                    # Pitch follows the drag direction directly: drag
                    # down → camera tilts to look more top-down.
                    new_yaw = (self._right_press_yaw
                               - dx_px / self._ROTATE_PIXELS_PER_DEG)
                    new_pitch = (self._right_press_pitch
                                  + dy_px / self._ROTATE_PIXELS_PER_DEG)
                    # Clamp so we never flip past straight-up or straight-
                    # down (avoids gimbal-style camera roll surprises).
                    # Exactly +/-90 is fine: _orbit_up_vector keeps the
                    # camera's up defined there.
                    new_pitch = max(-90.0, min(90.0, new_pitch))
                    # Orbit the board point under the press cursor, which
                    # stays put on screen (as CAD tools do).
                    self._orbit_about(self._right_press_pivot,
                                      self._right_press_target,
                                      self._right_press_yaw,
                                      self._right_press_pitch,
                                      new_yaw, new_pitch)
                else:
                    # Pan: shift the camera target in the view plane.
                    # The press re-based the target to the depth of the
                    # board point under the cursor, so mm per pixel at
                    # the target depth (2 * dist * tan(fov/2) / height)
                    # keeps that point under the cursor, however far in
                    # the view is zoomed.
                    h_px = max(1, self.height())
                    mm_per_px = (2.0 * self._cam_distance * math.tan(
                        math.radians(self._cam_fov_deg) * 0.5)) / h_px
                    right, up, _back = self._camera_basis()
                    self._cam_target = _v3_combine(
                        self._right_press_target,
                        (-dx_px * mm_per_px, right), (dy_px * mm_per_px, up))
                self.viewChanged.emit()
                self.update()

        # --- Middle-button drag = exponential zoom (both modes) ---
        # Vertical drag from the press origin determines the zoom
        # factor; negative dy (drag UP) zooms in, positive zooms out.
        if self._middle_press_origin is not None:
            dy_px = pos.y() - self._middle_press_origin.y()
            factor = pow(2.0,
                         dy_px / self._MIDDLE_ZOOM_PIXELS_PER_DOUBLING)
            if self._view_mode == "2d":
                # Pivot around the world point under the press cursor.
                anchor = self._middle_press_origin
                self._zoom_2d_about(anchor.x(), anchor.y(), *self._middle_press_world,
                                    self._middle_press_mpp * factor)
            else:  # 3D
                self._zoom_3d_about(self._middle_press_pivot,
                                    self._middle_press_target,
                                    self._middle_press_distance, factor)
                self.viewChanged.emit()
                self.update()

        # Always emit hover (caller throttles + skips during drag).
        self._last_hover_pixel = (float(pos.x()), float(pos.y()))
        wx, wy = self.screen_to_world(pos.x(), pos.y())
        inside = (0 <= pos.x() < self.width()
                  and 0 <= pos.y() < self.height())
        self.mouseHoveredAt.emit(wx, wy, inside)

    def mouseReleaseEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton:
            if self._legend_press_consumed:
                # Matching release for a legend-row click - swallow it so
                # the host's empty-space ``clicked`` handler doesn't fire.
                self._legend_press_consumed = False
                ev.accept()
                return
            if self._editor_drag_active:
                self._editor_drag_active = False
                wx, wy = self.screen_to_world(ev.position().x(),
                                              ev.position().y())
                self._apply_editor_cursor("open")
                self.editorDragReleased.emit(wx, wy)
                ev.accept()
                return
            if self._editor_handle_drag:            # FYTA: a 3D handle
                self._editor_handle_drag = False
                self._apply_editor_cursor("open")
                self.editorHandleDragReleased.emit(float(ev.position().x()),
                                                   float(ev.position().y()))
                ev.accept()
                return
            was_panning = self._is_panning
            band = self._marquee_px
            self._press_origin = None
            self._is_panning = False
            if band is not None:
                # Commit the marquee. The band is in widget pixels; convert
                # both corners to world mm here so the host never has to
                # know about the widget's coordinate system.
                self._marquee_px = None
                self.update()
                wx0, wy0 = self.screen_to_world(band[0], band[1])
                wx1, wy1 = self.screen_to_world(band[2], band[3])
                additive, toggle = self._marquee_mods
                if self._editor_mode:
                    self.editorMarqueeSelected.emit(
                        wx0, wy0, wx1, wy1, additive, toggle)
                else:
                    self.punchBandSwept.emit(wx0, wy0, wx1, wy1, additive)
                ev.accept()
                return
            if not was_panning:
                wx, wy = self.screen_to_world(ev.position().x(),
                                                ev.position().y())
                self.clicked.emit(wx, wy)
            ev.accept()
            return
        if ev.button() == Qt.RightButton:
            self._right_press_origin = None
            self._right_is_dragging = False
            ev.accept()
            return
        if ev.button() == Qt.MiddleButton:
            self._middle_press_origin = None
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def contextMenuEvent(self, ev) -> None:
        # Swallow the default right-click context menu - right-button
        # drag is the pan gesture in both 2D and 3D modes, so a popup
        # would only get in the way.
        ev.accept()

    def _zoom_2d_about(self, px, py, wx, wy, mpp) -> None:
        """Keep (wx, wy) under the same pixel on either side of the board."""
        mpp = max(min(mpp, 1e6), 1e-9)
        cx = wx - (px - self.width() * 0.5) * mpp * self._x_direction
        cy = wy + (py - self.height() * 0.5) * mpp
        self.set_view_center_scale(cx, cy, mpp)

    def wheelEvent(self, ev) -> None:
        delta = ev.angleDelta().y()
        if delta == 0:
            return
        # 120 = one wheel click; 1.2x zoom factor per click.
        factor = pow(1.0 / 1.2, delta / 120.0)
        if self._view_mode == "3d":
            # 3D: zoom toward / away from the board point under the
            # cursor, which stays put on screen (as 2D does).
            pos = ev.position()
            pivot = self._pick_point_3d(pos.x(), pos.y())
            self._rebase_target_to(pivot)
            self._zoom_3d_about(pivot, self._cam_target,
                                self._cam_distance, factor)
            self.viewChanged.emit()
            self.update()
            ev.accept()
            return
        # 2D: zoom around the cursor - keep the world point under the
        # mouse fixed across the scale change.
        pos = ev.position()
        wx_before, wy_before = self.screen_to_world(pos.x(), pos.y())
        self._zoom_2d_about(pos.x(), pos.y(), wx_before, wy_before, self._mm_per_pixel * factor)
        ev.accept()
