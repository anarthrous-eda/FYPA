"""First-use setup tests. No network, CUDA libraries or real user settings."""

import hashlib
import io
import os
import time
from concurrent.futures import CancelledError
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from urllib import request as http_request
from urllib.error import URLError
from zipfile import ZipFile

import pytest

from fypa import cuda_setup as setup


def test_windows_downloads_match_pins():
    pins = Path("packaging/cuda-windows.txt").read_text(encoding="utf-8").splitlines()
    names = {line.replace("==", "-")
             for line in pins if line and not line.startswith("#")}
    assert {w.path.split("/")[-1].removesuffix("-py3-none-win_amd64.whl").replace("_", "-")
            for w in setup._WHEELS} == names
    assert set(setup._DLL_HASHES) == {dll for w in setup._WHEELS for dll in w.dlls}
    assert setup.DOWNLOAD_MIB == 812


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("FYPA_CUDSS_ROOT", raising=False)
    monkeypatch.setattr(setup, "supported", lambda: True)
    monkeypatch.setattr(setup, "_probe", lambda cancelled: "Test GPU")
    monkeypatch.setattr(setup.shutil, "disk_usage", lambda path: SimpleNamespace(free=3 << 30))
    distribution = metadata.distribution

    def no_nvidia(name):
        if name == "nvidia-cudss-cu12":
            raise metadata.PackageNotFoundError(name)
        return distribution(name)

    monkeypatch.setattr(metadata, "distribution", no_nvidia)
    data = io.BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("nvidia/cu12/bin/test.dll", b"dll")
        archive.writestr("test-1.dist-info/licenses/LICENSE.txt", b"notice")
        archive.writestr("nvidia/cu12/bin/unexpected.dll", b"discard")
        archive.writestr("../unsafe.py", b"discard")
    image = data.getvalue()
    wheel = setup._Wheel("test", "cu12", "xx/test-1-py3-none-win_amd64.whl",
                         len(image), hashlib.sha256(image).hexdigest(), ("test.dll",))
    monkeypatch.setattr(setup, "_WHEELS", (wheel,))
    monkeypatch.setattr(setup, "_DLL_HASHES", {"test.dll": hashlib.sha256(b"dll").hexdigest()})
    root = setup._destination() / "nvidia"
    state = SimpleNamespace(root=root, dll=root / "cu12/bin/test.dll", data=image,
                            downloads=[], tests=[], messages=[])

    def download(url, timeout):
        assert url == "https://files.pythonhosted.org/packages/" + wheel.path
        assert timeout > 0
        state.downloads.append(url)
        return io.BytesIO(state.data)

    def test_device(folder, cancelled):
        assert (folder / "cu12/bin/test.dll").read_bytes() == b"dll"
        state.tests.append(folder)

    monkeypatch.setattr(http_request, "urlopen", download)
    monkeypatch.setattr(setup, "_test_solver", test_device)
    state.run = lambda **kw: setup.setup(lambda msg, pct: state.messages.append(msg),
                                         lambda: False, **kw)
    return state


def test_setup_stages_before_publish_then_reuses_offline(runtime):
    assert runtime.run() == "Test GPU"
    assert runtime.tests[0] != runtime.root and not runtime.tests[0].exists()
    assert setup.library_root() == runtime.root
    assert (runtime.root / "cu12/LICENSE.txt").read_bytes() == b"notice"
    assert not list(runtime.root.parent.rglob("unexpected.dll"))
    assert not list(runtime.root.parent.parent.rglob("unsafe.py"))
    assert runtime.run(allow_download=False) == "Test GPU"
    assert runtime.run() == "Test GPU"
    assert runtime.tests[1:] == [runtime.root] * 2
    assert len(runtime.downloads) == 1


@pytest.mark.parametrize("kind", ["tampered", "oversized", "short", "offline", "cancel", "gpu"])
def test_incomplete_setup_never_publishes(runtime, monkeypatch, kind):
    def fail(*a, **kw):
        if kind == "offline":
            raise URLError("offline")
        raise RuntimeError("GPU test failed")

    if kind == "tampered":
        runtime.data = b"x" + runtime.data[1:]
    elif kind == "oversized":
        runtime.data += b"x"
    elif kind == "short":
        runtime.data = runtime.data[:-1]
    elif kind == "offline":
        monkeypatch.setattr(http_request, "urlopen", fail)
    elif kind == "gpu":
        monkeypatch.setattr(setup, "_test_solver", fail)
    with pytest.raises(CancelledError if kind == "cancel" else (ValueError, RuntimeError)):
        setup.setup(lambda *a: None, lambda: kind == "cancel" and bool(runtime.downloads))
    assert not setup.installed()
    assert not list(runtime.root.parent.parent.iterdir())
    assert not runtime.tests


def test_corruption_repaired_only_on_explicit_setup(runtime):
    runtime.run()
    runtime.dll.write_bytes(b"bad")
    with pytest.raises(RuntimeError, match="repair"):
        runtime.run(allow_download=False)
    assert len(runtime.downloads) == len(runtime.tests) == 1
    assert runtime.run() == "Test GPU"
    assert runtime.dll.read_bytes() == b"dll"
    assert len(runtime.downloads) == 2
    assert list(runtime.root.parent.parent.glob("incomplete-*/runtime/nvidia"))


def test_failed_repair_preserves_previous_directory(runtime, monkeypatch):
    runtime.run()
    runtime.dll.write_bytes(b"bad")
    previous = Path.rename

    def rename(source, target):
        if source.parent.name.startswith("setup-") and target == runtime.root.parent:
            raise PermissionError("test destination busy")
        return previous(source, target)

    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(PermissionError, match="busy"):
        runtime.run()
    assert runtime.dll.read_bytes() == b"bad"


def test_explicit_root_never_overwritten(runtime, tmp_path, monkeypatch):
    manual = tmp_path / "manual"
    monkeypatch.setenv("FYPA_CUDSS_ROOT", str(manual))
    with pytest.raises(RuntimeError, match="FYPA_CUDSS_ROOT"):
        runtime.run()
    (manual / "cu12/bin").mkdir(parents=True)
    (manual / "cu12/bin/test.dll").write_bytes(b"dll")
    assert runtime.run() == "Test GPU"
    assert runtime.tests == [manual] and not runtime.downloads


def test_missing_driver_fails_before_download(runtime, monkeypatch):
    def no_driver(cancelled):
        raise RuntimeError("Check the graphics driver.")

    monkeypatch.setattr(setup, "_probe", no_driver)
    with pytest.raises(RuntimeError, match="graphics driver"):
        runtime.run()
    assert not runtime.downloads and not runtime.root.parent.exists()


def test_no_download_without_space(runtime, monkeypatch):
    monkeypatch.setattr(setup.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    with pytest.raises(OSError, match="2 GiB"):
        runtime.run()
    assert not runtime.downloads


def test_unsupported_platform_never_runs_setup(monkeypatch):
    monkeypatch.setattr(setup, "supported", lambda: False)
    with pytest.raises(RuntimeError, match="64-bit Windows"):
        setup.setup(lambda *args: None, lambda: False)


@pytest.fixture
def ui(monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("FYPA_CUDSS", "0")
    monkeypatch.delenv("FYPA_CUDSS")
    monkeypatch.delenv("FYPA_SOLVE_SUBPROCESS", raising=False)
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication, QCheckBox
    from fypa.viewer import cuda_settings, prefs

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(app, "_fypa_cuda_session", None, raising=False)
    monkeypatch.setattr(setup, "supported", lambda: True)
    monkeypatch.setattr(setup, "installed", lambda: True)
    calls = []

    def install(progress, cancelled, *, allow_download):
        calls.append(allow_download)
        progress("Testing", 80)
        return "Test GPU"

    monkeypatch.setattr(setup, "setup", install)
    controls = []

    def create():
        control = cuda_settings.CudaSettings(QCheckBox("Subprocess"))
        controls.append(control)
        return control

    yield SimpleNamespace(app=app, create=create, calls=calls, prefs=prefs)
    for control in controls:
        control.subprocess_check.deleteLater()
        control.deleteLater()
    if app._fypa_cuda_session is not None:
        app._fypa_cuda_session.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_setting_shared_between_windows_preserves_subprocess_choice(ui):
    from fypa.altium.loader import SolveSettings
    from fypa.viewer.solve_worker import _SolveWorker

    ui.prefs.save_solve_in_subprocess(True)
    first, other = ui.create(), ui.create()
    assert not first.check.isChecked() and "812 MiB" in first.status.text()
    first.check.click()
    assert os.getenv("FYPA_CUDSS") == "1" and ui.prefs.load_cuda_enabled()
    assert other.check.isChecked() and "Test GPU" in other.status.text()
    assert not other.subprocess_check.isEnabled() and ui.prefs.load_solve_in_subprocess()
    assert not _SolveWorker(Path("test"), SolveSettings())._use_subprocess
    other.test.click()
    assert ui.calls == [True, False]
    other.check.click()
    assert not first.check.isChecked() and not ui.prefs.load_cuda_enabled()
    assert not os.getenv("FYPA_CUDSS") and first.subprocess_check.isChecked()
    assert _SolveWorker(Path("test"), SolveSettings())._use_subprocess


@pytest.mark.parametrize("installed", [True, False])
def test_restart_applies_local_choice_without_downloading(ui, monkeypatch, installed):
    ui.prefs.save_cuda_enabled(True)
    monkeypatch.setattr(setup, "installed", lambda: installed)
    control = ui.create()
    assert control.check.isChecked() == installed
    assert (os.getenv("FYPA_CUDSS") == "1") == installed
    assert not ui.calls
    if not installed:
        assert "missing" in control.status.text() and "812 MiB" in control.status.text()


@pytest.mark.parametrize("override", ["0", "1", "child"])
def test_session_override_does_not_change_saved_choice(ui, monkeypatch, override):
    ui.prefs.save_cuda_enabled(True)
    if override == "child":
        monkeypatch.setenv("FYPA_SOLVE_SUBPROCESS", "1")
    else:
        monkeypatch.setenv("FYPA_CUDSS", override)
    control = ui.create()
    assert not control.check.isEnabled() and control.test.isHidden()
    assert control.check.isChecked() == (override == "1")
    assert ui.prefs.load_cuda_enabled() and not ui.calls


def test_failed_setup_or_retest_restores_cpu(ui, monkeypatch):
    def failed(*args, **kwargs):
        raise RuntimeError("Check the graphics driver.")

    control = ui.create()
    control._solve_worker = object()
    control.check.click()
    assert not ui.calls and not control.check.isChecked()
    control._solve_worker = None
    control.check.click()
    assert control.check.isChecked()
    monkeypatch.setattr(setup, "setup", failed)
    control.test.click()
    assert not control.check.isChecked() and not ui.prefs.load_cuda_enabled()
    assert not control.help_link.isHidden() and not os.getenv("FYPA_CUDSS")
    control.check.click()
    assert not control.check.isChecked() and "CPU" in control.status.text()


def test_cancel_dialog_waits_for_cleanup(ui, monkeypatch):
    from PySide6.QtCore import QTimer

    cleaned = []

    def wait_for_cancel(progress, cancelled, **kwargs):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if cancelled():
                cleaned.append(True)
                raise CancelledError
            time.sleep(0.005)
        raise TimeoutError

    monkeypatch.setattr(setup, "setup", wait_for_cancel)
    control = ui.create()
    QTimer.singleShot(20, lambda: ui.app.activeModalWidget().cancel.click())
    control.check.click()
    assert cleaned and "cancelled" in control.status.text()
    assert not control.check.isChecked() and not ui.prefs.load_cuda_enabled()
    assert not os.getenv("FYPA_CUDSS")
