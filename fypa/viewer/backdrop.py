# Adapted from FYTA fyta/viewer/bench_overlay.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
"""Dotted canvas background and world-aligned edit grid."""

from __future__ import annotations

from PySide6.QtGui import QVector4D
from PySide6.QtOpenGL import QOpenGLShader, QOpenGLShaderProgram
from OpenGL import GL
from fypa.viewer import theme
from fypa.gl_mesh_viewer import _SS_BLIT_VERTEX_SHADER_SRC

_BACKGROUND = """
#version 330 core
in vec2 v_uv;
uniform vec2 viewport;
uniform bool light;
uniform bool blue;
uniform bool editing;
uniform mat4 screen_to_board;
uniform float step_mm;
out vec4 frag_color;

// Distances in logical pixels keep both axes thin on a tilted plane, including
// when the scene is supersampled. Fade lines before they merge at the horizon.
float grid_lines(vec2 cell, vec2 unitsPerPixel) {
    vec2 gap = 1. / max(unitsPerPixel, vec2(1e-7));
    vec2 pixels = abs(fract(cell + .5) - .5) * gap;
    vec2 weight = (1. - smoothstep(.05, 1.05, pixels)) * smoothstep(4., 12., gap);
    return max(weight.x, weight.y);
}

float grid_opacity() {
    vec4 plane = screen_to_board * vec4(v_uv * 2. - 1., 0., 1.);
    vec2 cell = plane.xy / (max(plane.w, 1e-7) * step_mm);
    vec2 dx = dFdx(cell) / (dFdx(v_uv.x) * viewport.x);
    vec2 dy = dFdy(cell) / (dFdy(v_uv.y) * viewport.y);
    vec2 unitsPerPixel = sqrt(dx * dx + dy * dy);
    float minor = grid_lines(cell, unitsPerPixel);
    float major = grid_lines(cell / 5., unitsPerPixel / 5.);
    return plane.w > 0. ? max(.095 * minor, .19 * major) : 0.;
}

void main() {
    vec2 uv = vec2(v_uv.x, 1. - v_uv.y);
    float d = length((uv - vec2(.45, .42)) / vec2(.55, .58)) * .70710678;
    vec3 a = editing ? vec3(34,51,69) : vec3(57,59,62);
    vec3 b = editing ? vec3(20,34,49) : vec3(37,39,41);
    vec3 c = editing ? vec3(11,19,30) : vec3(21,22,24);
    vec3 ink = editing ? vec3(165,193,225) : vec3(190);
    if (light) {
        a = vec3(253);
        b = editing ? vec3(233,241,249) : vec3(239,240,241);
        c = editing ? vec3(208,222,237) : vec3(220,222,225);
        ink = vec3(50,79,129);
    }
    if (blue) { a += vec3(-9,-4,0); b += vec3(-10,-4,3); c += vec3(-7,-3,2); }
    vec3 colour = mix(mix(a,b,min(d/.44, 1.)),c,clamp((d-.44)/.4,0.,1.));
    if (editing) {
        if (step_mm > 0.) colour = mix(colour, ink, grid_opacity());
    } else {
        float r = length(mod(uv * viewport, 22.) - 11.);
        float dotAlpha = (light ? .125 : .0784) * (1. - smoothstep(.65,1.45,r));
        colour = mix(colour, ink, dotAlpha);
    }
    // Break up eight-bit bands in the long, shallow gradient.
    float noise = fract(52.982 * fract(dot(gl_FragCoord.xy, vec2(.06711,.00584))));
    frag_color = vec4((colour + noise - .5) / 255., 1.);
}
"""


def board_plane_inverse(viewer):
    """Map screen coordinates to the editor's XY plane in either projection."""
    matrix = viewer._current_mvp()
    # The board is at z = 0. Drop depth but keep clip w so the inverse
    # accounts for perspective. A board exactly edge-on has no visible plane.
    depth = QVector4D(0, 0, 1, 0)
    matrix.setColumn(2, depth)
    matrix.setRow(2, depth)
    return matrix.inverted()


class Backdrop:
    def __init__(self, viewer):
        self.viewer = viewer
        self.vao = None
        self.viewer.draw_backdrop = self.draw

    def draw(self):
        v = self.viewer
        # A new blit VAO means the widget has recreated its GL context.
        if self.vao is not v._ss_blit_vao:
            program = QOpenGLShaderProgram()
            program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, _SS_BLIT_VERTEX_SHADER_SRC)
            program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, _BACKGROUND)
            if not program.link():
                raise RuntimeError(program.log())
            self.program = program
            self.vao = v._ss_blit_vao
        p = self.program
        p.bind()
        GL.glUniform2f(p.uniformLocation("viewport"), v.width(), v.height())
        GL.glUniform1i(p.uniformLocation("light"), int(theme.current_theme_mode() == "light"))
        GL.glUniform1i(p.uniformLocation("editing"), int(v._editor_mode))
        GL.glUniform1i(p.uniformLocation("blue"), int(theme.current_colour_scheme() == "blue"))
        if v._editor_mode:
            inverse, visible = board_plane_inverse(v)
            p.setUniformValue(p.uniformLocation("screen_to_board"), inverse)
            GL.glUniform1f(p.uniformLocation("step_mm"), v.editor_grid_step() if visible else 0)
        self.vao.bind()
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, 3)
        self.vao.release()
        p.release()
