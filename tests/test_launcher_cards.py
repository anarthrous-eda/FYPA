"""The launcher's mode cards carry FYTA's actions (Open Design, Open (Clean),
Try an example board), each opening in its card's mode, and both windows'
File menus have one Open Design pair in place of the Altium / KiCad imports.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def launcher(qapp, monkeypatch):
    from fypa.viewer import prefs, settings_tab
    monkeypatch.setattr(prefs, "_apply_performance_prefs", lambda: None)
    monkeypatch.setattr(settings_tab, "_apply_performance_prefs", lambda: None)
    from fypa.viewer.launcher import LauncherWindow
    w = LauncherWindow()
    yield w
    w.close()
    w.deleteLater()
    qapp.processEvents()


def _button(w, name):
    from PySide6.QtWidgets import QPushButton
    b = w.findChild(QPushButton, name)
    assert b is not None, name
    return b


@pytest.mark.parametrize("mode", ["dc", "ac"])
@pytest.mark.parametrize("index, clean", [(0, False), (1, True)])
def test_card_buttons_open_in_their_mode(launcher, monkeypatch, mode, index, clean):
    from fypa.viewer import launcher as launcher_mod
    from fypa.viewer.product_mode import store_mode, stored_mode
    store_mode("ac" if mode == "dc" else "dc")
    picked: list[bool] = []
    opened: list[tuple[Path, bool]] = []

    def fake_pick(_parent, _start="", *, clean=False):
        picked.append(clean)
        return Path("board.kicad_pro")

    monkeypatch.setattr(launcher_mod, "pick_design", fake_pick)
    monkeypatch.setattr(launcher_mod, "open_design_at",
                        lambda _w, p, *, clean=False: opened.append((p, clean)))
    b = _button(launcher, f"action{index}{mode.upper()}")
    b.click()
    assert stored_mode() == mode
    assert picked == [clean]
    assert opened == [(Path("board.kicad_pro"), clean)]


def test_example_link_lists_the_shipped_boards(launcher, monkeypatch):
    from PySide6 import QtWidgets

    from fypa.viewer import launcher as launcher_mod
    from fypa.viewer.product_mode import store_mode, stored_mode
    store_mode("ac")
    seen: list[list[str]] = []
    opened: list[Path] = []

    # A real menu would block (patching QMenu.exec on the class does not
    # reach PySide's own call), so the launcher's lazy import gets this one.
    class _PickFirst(QtWidgets.QMenu):
        def exec(self, *_a):
            seen.append([a.text() for a in self.actions()])
            return self.actions()[0]

    monkeypatch.setattr(QtWidgets, "QMenu", _PickFirst)
    monkeypatch.setattr(launcher_mod, "_open_altium_project_at",
                        lambda _w, p, _pcb=None, **_k: opened.append(p))
    _button(launcher, "moreDC").click()
    assert stored_mode() == "dc"
    assert seen and "Sandbox (Altium)" in seen[0]
    assert opened and opened[0].name == "Sandbox.PrjPcb" and opened[0].is_file()


def test_examples_are_only_the_listed_ones():
    from fypa.examples import example_designs
    names = {p.name for _label, p, _desc in example_designs()}
    assert names <= {"Sandbox.PrjPcb", "KiCad_Sandbox.kicad_pcb",
                     "KiCad_HeavyCopper.kicad_pcb", "KiCad_CapMounting.kicad_pcb"}
    assert {"Sandbox.PrjPcb", "KiCad_HeavyCopper.kicad_pcb",
            "KiCad_CapMounting.kicad_pcb"} <= names


def test_file_menu_has_one_open_design_pair(launcher):
    from PySide6.QtGui import QAction
    acts = {a.text().replace("&", ""): a for a in launcher.findChildren(QAction)}
    assert acts["Open Design…"].shortcut().toString() == "Ctrl+O"
    assert acts["Open Design (Clean)…"].shortcut().toString() == "Ctrl+Shift+L"
    assert not [t for t in acts if "Import Altium" in t or "Import KiCad" in t
                or "Open Project File" in t]


def test_design_filters_pick_the_importer_by_file_type():
    from fypa.viewer.project_open import CLEAN_DESIGN_FILTER, DESIGN_FILTER
    for ext in ("*.PrjPcb", "*.PcbDoc", "*.kicad_pro", "*.kicad_pcb"):
        assert ext in DESIGN_FILTER.split(";;")[0]
        assert ext in CLEAN_DESIGN_FILTER.split(";;")[0]
    assert "*.fypa" in DESIGN_FILTER and "*.fypa" not in CLEAN_DESIGN_FILTER


def test_open_design_at_routes_fypa_to_the_project_opener(monkeypatch):
    from fypa.viewer import project_open as po
    calls: list[tuple] = []
    monkeypatch.setattr(po, "_open_project_file_at",
                        lambda _w, p: calls.append(("fypa", p.name)))
    monkeypatch.setattr(po, "_open_altium_project_at",
                        lambda _w, p, _pcb, *, clean=False:
                        calls.append(("design", p.name, clean)))
    po.open_design_at(None, Path("x.FYPA"))
    po.open_design_at(None, Path("b.kicad_pro"), clean=True)
    po.open_design_at(None, Path("p.PrjPcb"))
    assert calls == [("fypa", "x.FYPA"), ("design", "b.kicad_pro", True),
                     ("design", "p.PrjPcb", False)]
