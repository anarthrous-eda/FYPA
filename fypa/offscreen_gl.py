"""An OpenGL view rendered off screen and shown as an image, so the window it
sits in keeps Qt's ordinary drawing.

A QOpenGLWidget anywhere in a window switches the whole window to OpenGL
composition: every widget on every tab is then presented through a GL swap
chain, and while the window is being resized Windows stretches the last frame
to the new size until the next one is ready, so the whole UI jumps about.
:class:`OffscreenGLWidget` renders into a framebuffer object on a context of
its own, reads the frame back and paints it like any other image: only this
view uses OpenGL, and the overlay widgets on it (view cube, toolbar, find bar)
are ordinary children composed by the window as usual.

It stands in for the parts of QOpenGLWidget that GLMeshViewer uses:
``initializeGL`` / ``resizeGL`` / ``paintGL`` called with the context current
and the framebuffer bound, ``defaultFramebufferObject()``, ``format()`` and
``setUpdateBehavior()``. QPainter draws into the framebuffer through
:meth:`paint_device` (the GL paint engine, so native GL between painter passes
lands in the same buffer and depth-tests against the scene). The framebuffer
is kept between frames, as QOpenGLWidget's PartialUpdate does: a subclass with
a ``_frame_dirty`` flag gets no GL work and no read-back on a paint that only
re-exposes the image (a child overlay moving over it).
"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import (
    QImage,
    QOffscreenSurface,
    QOpenGLContext,
    QPainter,
    QSurfaceFormat,
)
from PySide6.QtOpenGL import (
    QOpenGLFramebufferObject,
    QOpenGLFramebufferObjectFormat,
    QOpenGLPaintDevice,
)
from PySide6.QtWidgets import QWidget

#: OpenGL's colour buffer bit (GL_COLOR_BUFFER_BIT), for the resolve blit.
_GL_COLOR_BUFFER_BIT = 0x00004000


class _FboPaintDevice(QOpenGLPaintDevice):
    """The GL paint engine's target: rebinds the view's framebuffer when the
    engine takes the context back (after native painting)."""

    def __init__(self, owner: OffscreenGLWidget) -> None:
        super().__init__()
        self._owner = owner

    def ensureActiveTarget(self) -> None:  # noqa: N802 (Qt override)
        self._owner._bind_target()


class OffscreenGLWidget(QWidget):
    """A QWidget that draws with OpenGL off screen (see the module notes)."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        # Every pixel is the frame's (or the fill before there is one).
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._context: QOpenGLContext | None = None
        self._surface: QOffscreenSurface | None = None
        #: None until the first paint tries; False when OpenGL is unavailable.
        self._gl_ok: bool | None = None
        self._initialized = False
        self._fbo: QOpenGLFramebufferObject | None = None        # drawn into
        self._resolve: QOpenGLFramebufferObject | None = None    # read back
        self._fbo_size = QSize()
        self._device: _FboPaintDevice | None = None
        self._image: QImage | None = None
        self._update_behavior = None

    # -- QOpenGLWidget's API, as GLMeshViewer uses it ----------------------

    def initializeGL(self) -> None:  # noqa: N802 (Qt naming)
        pass

    def resizeGL(self, w: int, h: int) -> None:  # noqa: N802 (Qt naming)
        pass

    def paintGL(self) -> None:  # noqa: N802 (Qt naming)
        pass

    def setUpdateBehavior(self, behavior) -> None:  # noqa: N802 (Qt naming)
        """Kept for QOpenGLWidget parity: the framebuffer is always kept."""
        self._update_behavior = behavior

    def format(self) -> QSurfaceFormat:  # noqa: A003 (Qt naming)
        if self._context is not None:
            return self._context.format()
        return QSurfaceFormat.defaultFormat()

    def defaultFramebufferObject(self) -> int:  # noqa: N802 (Qt naming)
        return int(self._fbo.handle()) if self._fbo is not None else 0

    def context(self) -> QOpenGLContext | None:
        return self._context

    def makeCurrent(self) -> None:  # noqa: N802 (Qt naming)
        if self._context is not None:
            self._bind_target()

    def doneCurrent(self) -> None:  # noqa: N802 (Qt naming)
        if self._context is not None:
            self._context.doneCurrent()

    def grabFramebuffer(self) -> QImage:  # noqa: N802 (Qt naming)
        """Render a frame now and return it (an empty image without OpenGL)."""
        if self.width() <= 0 or self.height() <= 0 or not self._ensure_context():
            return QImage()
        if hasattr(self, "_frame_dirty"):
            self._frame_dirty = True
        self._render()
        return QImage(self._image) if self._image is not None else QImage()

    def paint_device(self) -> QOpenGLPaintDevice:
        """Where a QPainter draws during :meth:`paintGL` (QOpenGLWidget's
        ``QPainter(self)``)."""
        if self._device is None:
            raise RuntimeError("paint_device() is only valid inside paintGL()")
        return self._device

    # -- Plumbing ----------------------------------------------------------

    def _device_size(self) -> QSize:
        # The same rounding GLMeshViewer uses for its viewports.
        dpr = self.devicePixelRatio()
        return QSize(max(1, int(self.width() * dpr)), max(1, int(self.height() * dpr)))

    def _ensure_context(self) -> bool:
        """Create the context and its surface once (as QOpenGLWidget does,
        from the default format)."""
        if self._gl_ok is not None:
            return self._gl_ok
        ctx = QOpenGLContext(self)
        ctx.setFormat(QSurfaceFormat.defaultFormat())
        if not ctx.create():
            self._gl_ok = False
            return False
        surface = QOffscreenSurface(self.screen())
        surface.setFormat(ctx.format())
        surface.create()
        if not surface.isValid() or not ctx.makeCurrent(surface):
            self._gl_ok = False
            return False
        self._context, self._surface = ctx, surface
        self._gl_ok = True
        return True

    def _bind_target(self) -> None:
        ctx, surface = self._context, self._surface
        if ctx is None or surface is None:
            return
        if QOpenGLContext.currentContext() is not ctx:
            ctx.makeCurrent(surface)
        if self._fbo is not None:
            self._fbo.bind()

    def _make_framebuffers(self, ctx: QOpenGLContext, size: QSize
                           ) -> tuple[QOpenGLFramebufferObject, QOpenGLFramebufferObject]:
        """A multisample framebuffer with depth and stencil, as
        QOpenGLWidget allocates, and a plain one to resolve it into."""
        self._fbo = self._resolve = None
        fmt = QOpenGLFramebufferObjectFormat()
        fmt.setAttachment(QOpenGLFramebufferObject.Attachment.CombinedDepthStencil)
        fmt.setSamples(max(0, int(ctx.format().samples())))
        fbo = QOpenGLFramebufferObject(size, fmt)
        resolve = QOpenGLFramebufferObject(size, QOpenGLFramebufferObjectFormat())
        self._fbo, self._resolve = fbo, resolve
        self._fbo_size = QSize(size)
        dev = _FboPaintDevice(self)
        dev.setSize(size)
        dev.setDevicePixelRatio(self.devicePixelRatio())
        dev.setDotsPerMeterX(self.logicalDpiX() / 0.0254)
        dev.setDotsPerMeterY(self.logicalDpiY() / 0.0254)
        self._device = dev
        return fbo, resolve

    def _render(self) -> None:
        """Bring the framebuffer up to date and read the frame back."""
        ctx, surface = self._context, self._surface
        if ctx is None or surface is None:
            return                          # no OpenGL: paintEvent fills
        size = self._device_size()
        ctx.makeCurrent(surface)
        fbo, resolve = self._fbo, self._resolve
        resized = size != self._fbo_size
        if resized or fbo is None or resolve is None:
            fbo, resolve = self._make_framebuffers(ctx, size)
            resized = True
        f = ctx.functions()
        fbo.bind()
        f.glViewport(0, 0, size.width(), size.height())
        if not self._initialized:
            self._initialized = True
            self.initializeGL()
            resized = True
        if resized:
            self.resizeGL(self.width(), self.height())
            if hasattr(self, "_frame_dirty"):
                self._frame_dirty = True    # new buffer: nothing kept in it
        elif self._image is not None and not getattr(self, "_frame_dirty", True):
            return                          # the kept frame is still right
        fbo.bind()
        f.glViewport(0, 0, size.width(), size.height())
        self.paintGL()
        QOpenGLFramebufferObject.blitFramebuffer(resolve, fbo, _GL_COLOR_BUFFER_BIT)
        image = resolve.toImage(True)
        # Opaque, as QOpenGLWidget is composed: keep the colour as rendered
        # and ignore whatever alpha the scene left in the buffer.
        if image.format() in (QImage.Format.Format_RGBA8888,
                              QImage.Format.Format_RGBA8888_Premultiplied):
            image.reinterpretAsFormat(QImage.Format.Format_RGBX8888)
        elif image.format() in (QImage.Format.Format_ARGB32,
                                QImage.Format.Format_ARGB32_Premultiplied):
            image.reinterpretAsFormat(QImage.Format.Format_RGB32)
        image.setDevicePixelRatio(self.devicePixelRatio())
        self._image = image

    def paintEvent(self, e) -> None:  # noqa: N802 (Qt override)
        if self.width() > 0 and self.height() > 0 and self._ensure_context():
            self._render()
        p = QPainter(self)
        if self._image is not None:
            p.drawImage(0, 0, self._image)
        else:
            p.fillRect(self.rect(), self.palette().window())
        p.end()
