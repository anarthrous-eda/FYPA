"""Local NVIDIA setup, shared by the launcher and every board window."""
from __future__ import annotations

import logging
import os
from concurrent.futures import CancelledError

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QHBoxLayout, QLabel, QProgressBar,
    QPushButton, QVBoxLayout, QWidget,
)

from fypa import cuda_setup
from fypa.solve_subprocess import subprocess_solve_enabled
from fypa.viewer import prefs
from fypa.viewer.heap import top_level_widgets

log = logging.getLogger(__name__)


class _SetupThread(QThread):
    progress = Signal(str, int)

    def __init__(self, parent, allow_download):
        super().__init__(parent)
        self.allow_download = allow_download
        self.device = ""
        self.error = ""

    def run(self):
        try:
            self.device = cuda_setup.setup(
                self.progress.emit, self.isInterruptionRequested, allow_download=self.allow_download)
        except CancelledError:
            pass
        except Exception as exc:
            log.exception("NVIDIA setup failed")
            self.error = str(exc) or type(exc).__name__


class _SetupDialog(QDialog):
    """Keep the event loop running, but prevent a solve starting mid-switch."""

    def __init__(self, parent, *, allow_download):
        super().__init__(parent)
        self.setWindowTitle("Set up NVIDIA CUDA" if allow_download else "Test NVIDIA CUDA")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        self.status = QLabel("Checking this computer…")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        layout.addWidget(self.bar)
        self.cancel = QPushButton("Cancel")
        self.cancel.clicked.connect(self.reject)
        layout.addWidget(self.cancel, alignment=Qt.AlignmentFlag.AlignRight)
        self.job = _SetupThread(self, allow_download)
        self.job.progress.connect(self._progress)
        self.job.finished.connect(self.accept)

    def _progress(self, message, percent):
        if self.cancel.isEnabled():
            self.status.setText(message)
            self.bar.setRange(0, 0 if percent < 0 else 100)
            if percent >= 0:
                self.bar.setValue(percent)

    def reject(self):
        # Escape, the window close button and Cancel all wait for cleanup.
        self.cancel.setEnabled(False)
        if self.job.isRunning():
            self.job.requestInterruption()
            self.status.setText("Cancelling setup…")
            return
        super().reject()

    def run(self):
        self.job.start()
        try:
            self.exec()
        finally:
            if self.job.isRunning():
                self.job.requestInterruption()
                self.job.wait()
            self.deleteLater()
        if not self.cancel.isEnabled():
            return "", ""
        return self.job.device, self.job.error


class _CudaSession(QObject):
    """Change the backend and its cache selector together, before any import."""

    changed = Signal()

    def __init__(self, app):
        super().__init__(app)
        self.override = os.getenv("FYPA_CUDSS")
        self.forced_child = subprocess_solve_enabled()
        self.device = ""
        self.error = ""
        self.enabled = self.override == "1"
        if self.override is None and not self.forced_child and prefs.load_cuda_enabled():
            if cuda_setup.supported() and cuda_setup.installed():
                self.enabled = True
                os.environ["FYPA_CUDSS"] = "1"
            else:
                self.error = "CUDA files are missing. Enable again to set up this computer."
        app.aboutToQuit.connect(self._restore)

    def _restore(self):
        if self.override is None:
            os.environ.pop("FYPA_CUDSS", None)

    def select(self, enabled, parent):
        if self.forced_child or self.override is not None:
            return
        if any(getattr(w, "_solve_worker", None) is not None
               for w in top_level_widgets()):
            self.error = "Wait for the current solve or import to finish, then try again."
            self.changed.emit()
            return
        self.error = ""
        if enabled:
            device, error = _SetupDialog(parent, allow_download=not self.enabled).run()
            if not device:
                self.error = error or ("GPU test cancelled." if self.enabled else "Setup cancelled.")
                if not error or not self.enabled:
                    self.changed.emit()
                    return
                # A failed re-test should also restore the CPU and its cache.
                enabled = False
            self.device = device
        self.enabled = enabled
        if enabled:
            os.environ["FYPA_CUDSS"] = "1"
        else:
            os.environ.pop("FYPA_CUDSS", None)
            from fypa import _cudss
            _cudss.close()
        prefs.save_cuda_enabled(enabled)
        self.changed.emit()


def cuda_session() -> _CudaSession:
    app = QApplication.instance()
    session = getattr(app, "_fypa_cuda_session", None)
    if session is None:
        session = app._fypa_cuda_session = _CudaSession(app)
    return session


class CudaSettings(QWidget):
    def __init__(self, subprocess_check: QCheckBox):
        super().__init__()
        self.session = cuda_session()
        self.subprocess_check = subprocess_check
        self._child_label = subprocess_check.text()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 6, 0, 0)
        row = QHBoxLayout()
        self.check = QCheckBox("Use NVIDIA CUDA (experimental)")
        self.check.setToolTip(
            "FYPA checks double-precision GPU results and retries on the CPU if needed. "
            "Small and electrothermal solves use the CPU. Mesh quality stays unchanged.")
        self.check.clicked.connect(self._select)
        row.addWidget(self.check)
        self.test = QPushButton("Test GPU")
        self.test.clicked.connect(lambda: self._select(True))
        row.addWidget(self.test)
        row.addStretch()
        layout.addLayout(row)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.help_link = QLabel()
        self.help_link.setOpenExternalLinks(True)
        self.help_link.setWordWrap(True)
        layout.addWidget(self.help_link)
        self.session.changed.connect(self.refresh)
        self.refresh()

    def _select(self, enabled):
        self.session.select(enabled, self)

    def refresh(self):
        state = self.session
        enabled = state.enabled and not state.forced_child
        self.check.setChecked(enabled)
        self.check.setEnabled(cuda_setup.supported() and state.override is None
                              and not state.forced_child)
        self.test.setVisible(enabled and self.check.isEnabled())
        with QSignalBlocker(self.subprocess_check):
            self.subprocess_check.setChecked(not enabled and prefs.load_solve_in_subprocess())
        self.subprocess_check.setEnabled(not enabled)
        self.subprocess_check.setText(
            self._child_label + (" (paused for CUDA)" if enabled else ""))
        link = ""
        if not cuda_setup.supported():
            message = "GPU acceleration is available on 64-bit Windows."
        elif state.forced_child:
            message = "FYPA_SOLVE_SUBPROCESS forces CPU solves for this session."
        elif state.override is not None:
            backend = "CUDA" if enabled else "CPU"
            message = (f"{backend} requested by --backend or FYPA_CUDSS. "
                       "Launch normally to change this setting.")
        elif enabled:
            device = state.device or "NVIDIA CUDA"
            message = (f"{device} enabled for large DC solves. Small and electrothermal "
                       "solves use the CPU. The first GPU solve can take longer.")
            if state.error:
                message = state.error + " " + message
        else:
            message = ("Accelerate large DC solves. First use checks your GPU and downloads "
                       f"{cuda_setup.DOWNLOAD_MIB} MiB from PyPI if needed. Allow 2 GiB free.")
            if prefs.load_solve_in_subprocess():
                message += " CUDA temporarily pauses the subprocess option."
            if state.error:
                message = state.error + " FYPA will use the CPU.\n" + message
                if "graphics driver" in state.error or "NVIDIA driver" in state.error:
                    link = '<a href="https://www.nvidia.com/en-us/drivers/">NVIDIA drivers</a>'
                elif "Visual C++" in state.error:
                    link = ('<a href="https://learn.microsoft.com/en-us/cpp/windows/'
                            'latest-supported-vc-redist">Microsoft Visual C++ downloads</a>')
        self.status.setText(message)
        self.help_link.setText(link)
        self.help_link.setVisible(bool(link))
