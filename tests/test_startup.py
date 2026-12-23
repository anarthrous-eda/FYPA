"""The launcher opens before the solver and the viewer are loaded
(:mod:`fypa.startup`), and everything that needs them waits for them."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from fypa import startup  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]

# Runs the real start-up in a process of its own (this one has everything
# imported already) and reports what it saw. Settings go to an INI file.
_RUN = """
import json, sys
from PySide6 import QtCore
real = QtCore.QSettings
class Settings(real):
    def __init__(self, *a):
        super().__init__(sys.argv[2], real.Format.IniFormat)
QtCore.QSettings = Settings
from pathlib import Path
from fypa import startup
startup._log_file = Path(sys.argv[2]).with_name("fypa.log")
import fypa.viewer.app as app
from PySide6.QtWidgets import QApplication
heavy = ("numpy", "scipy", "shapely", "matplotlib", "OpenGL", "pdnsolver",
         "fypa.cli", "fypa.viewer.window")
seen = {}
show = app.LauncherWindow.show
def shown(self):
    show(self)
    seen["at_show"] = [m for m in heavy if m in sys.modules]
    def use():
        if sys.argv[1] == "open":
            from fypa.viewer import project_open
            project_open._open_solution_at(self, Path("missing.pkl"))
        elif sys.argv[1] == "settings":
            self.tabs.setCurrentIndex(1)
        elif sys.argv[1] == "quit":
            self.close()
            return
        elif startup._thread is not None or self._settings_placeholder is not None:
            QtCore.QTimer.singleShot(50, use)
            return
        seen["after"] = [m for m in heavy if m not in sys.modules]
        seen["settings"] = self._solve_settings is not None
        seen["tab"] = [self.tabs.currentIndex(), self.tabs.count(),
                       self.tabs.tabText(1)]
        self.close()
    # Just after the load has begun.
    QtCore.QTimer.singleShot(app._LOAD_DELAY_MS + 30, use)
app.LauncherWindow.show = shown
from PySide6.QtWidgets import QMessageBox
for name in ("critical", "warning", "information"):
    setattr(QMessageBox, name, lambda *a, **k: None)
seen["exit"] = startup.show_launcher()
seen["load_error"] = repr(startup.load_error)
print(json.dumps(seen))
"""


@pytest.mark.parametrize("use", ["wait", "open", "settings", "quit"])
def test_launcher_opens_before_the_rest_is_loaded(tmp_path, use):
    out = subprocess.run(
        [sys.executable, "-c", _RUN, use, str(tmp_path / "s.ini")],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen",
             "LOCALAPPDATA": str(tmp_path)})
    assert out.returncode == 0, out.stderr
    seen = json.loads(out.stdout.splitlines()[-1])
    assert seen["exit"] == 0
    assert seen["at_show"] == []
    assert seen["load_error"] == "None"
    if use != "quit":
        assert seen["after"] == []
        assert seen["settings"]
        assert seen["tab"] == [1 if use == "settings" else 0, 2, "Settings"]


def test_finish_loading_without_a_load_does_nothing():
    startup.finish_loading()


def test_packaged_build_keeps_the_font_list(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("MPLCONFIGDIR", "temporary")
    startup.keep_matplotlib_cache()
    assert os.environ["MPLCONFIGDIR"] == "temporary"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    startup.keep_matplotlib_cache()
    assert Path(os.environ["MPLCONFIGDIR"]) == tmp_path / "FYPA" / "matplotlib"


def test_card_pictures_match_their_svgs():
    from PySide6.QtGui import QImage

    from fypa.viewer import product_mode as pm
    for name, width in pm.CARD_ART_WIDTHS.items():
        image = QImage(str((pm.ASSETS / name).with_suffix(".png")))
        assert image.width() == width * pm.CARD_ART_SCALE, name
        assert image.text(pm.CARD_ART_HASH_KEY) == pm.card_art_hash(
            pm.ASSETS / name), f"{name} changed: run tools/build_card_art.py"
