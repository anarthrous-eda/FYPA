"""The OpenGL format of the board view, set before the first window opens."""
from __future__ import annotations

from PySide6.QtGui import QSurfaceFormat

from fypa.gpu_preference import prefer_fast_card

_installed = False


def _install_default_surface_format() -> None:
    """Request an OpenGL 3.3 Core context BEFORE the first QOpenGLWidget
    is constructed. Idempotent - call from the module that creates the
    widget once at application startup."""
    global _installed
    if _installed:
        return
    _installed = True
    prefer_fast_card()
    fmt = QSurfaceFormat()
    fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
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
