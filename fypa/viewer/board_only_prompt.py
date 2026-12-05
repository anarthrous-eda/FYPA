"""Importing an Altium ``.PcbDoc`` on its own: steer the user to the project.

File > Import Altium Design accepts a ``.PcbDoc`` as well as a ``.PrjPcb``,
for the user who has the board but not its project. A board-only import has
no schematic (:mod:`fypa.design_source`), so before it starts:

* **The board's project is found** beside it (or one folder up): always ask,
  with *Import Project* as the default. No "don't show again" - it costs one
  click and usually catches a mis-pick.
* **No project is found**: explain what a board-only import leaves out, with
  a "Don't show this again" box (Settings > General options turns it back on)
  and a way to pick the project by hand.

:func:`resolve_board_only_import` returns what to import, or ``None`` when the
user cancelled.

A KiCad project is one folder of same-named files, so picking its
``.kicad_pro`` or ``.kicad_pcb`` reads the same design and there is no
project to redirect to. What can be missing is the schematic:
:func:`confirm_kicad_without_schematic` warns when ``<board>.kicad_sch`` is not
beside the board, under the same "don't show again" setting.
"""
from __future__ import annotations

from html import escape
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox, QFileDialog, QMessageBox

from fypa.design_source import (
    BOARD_ONLY_MISSING,
    BOARD_ONLY_STILL_READ,
    find_owning_project,
    project_lists_board,
)

# Outcomes of the two prompts (the button the user pressed).
USE_PROJECT = "project"
BOARD_ONLY = "board"
CHOOSE_PROJECT = "choose"
CANCEL = "cancel"


def project_found_text(pcbdoc: Path, project: Path) -> str:
    return (
        f"<p><b>{escape(pcbdoc.name)}</b> belongs to the Altium project "
        f"<b>{escape(project.name)}</b>.</p>"
        "<p>Importing the project also reads its schematics: the PDN "
        "parameters that set up sources, sinks and regulators, the assembly "
        "variants, and the part values used to find 0 Ω links. Importing the "
        "board on its own leaves all of that out.</p>"
        f"<p style='color:gray;'>{escape(str(project))}</p>")


def no_project_text(pcbdoc: Path) -> str:
    items = "".join(f"<li><b>{escape(head)}</b> - {escape(body)}</li>"
                    for head, body in BOARD_ONLY_MISSING)
    return (
        f"<p>You picked a PCB document, <b>{escape(pcbdoc.name)}</b>, rather "
        "than an Altium project (.PrjPcb), and FYPA found no project for it "
        "in its folder or the folder above.</p>"
        "<p>FYPA can analyse the board on its own, but these come only from "
        "the project and its schematics and will be missing:</p>"
        f"<ul style='margin-left:-20px;'>{items}</ul>"
        f"<p>{escape(BOARD_ONLY_STILL_READ)} Set them up on the board, with "
        "Auto setup or on the Sources &amp; Sinks tab.</p>"
        "<p><b>If you have the .PrjPcb, import that instead.</b></p>")


def _ask_project_found(parent, pcbdoc: Path, project: Path) -> str:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Question)
    box.setWindowTitle("Import the project instead?")
    box.setTextFormat(Qt.RichText)
    box.setText(project_found_text(pcbdoc, project))
    use = box.addButton("Import Project", QMessageBox.AcceptRole)
    board = box.addButton("Import Board Only", QMessageBox.ActionRole)
    box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(use)
    box.exec()
    clicked = box.clickedButton()
    if clicked is use:
        return USE_PROJECT
    if clicked is board:
        return BOARD_ONLY
    return CANCEL


def _ask_no_project(parent, pcbdoc: Path) -> tuple[str, bool]:
    """``(outcome, don't show again ticked)``."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("Import a board without its project")
    box.setTextFormat(Qt.RichText)
    box.setText(no_project_text(pcbdoc))
    dont_show = QCheckBox("Don't show this again (Settings > General options)")
    box.setCheckBox(dont_show)
    choose = box.addButton("Choose Project…", QMessageBox.ActionRole)
    board = box.addButton("Continue with Board Only", QMessageBox.AcceptRole)
    box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(board)
    box.exec()
    clicked = box.clickedButton()
    if clicked is choose:
        outcome = CHOOSE_PROJECT
    elif clicked is board:
        outcome = BOARD_ONLY
    else:
        outcome = CANCEL
    return outcome, dont_show.isChecked()


def _pick_project(parent, pcbdoc: Path) -> Path | None:
    from fypa.viewer.theme import _file_dialog_options
    path_str, _ = QFileDialog.getOpenFileName(
        parent, "Choose the Altium project", str(pcbdoc.parent),
        "Altium project (*.PrjPcb);;All files (*)",
        options=_file_dialog_options())
    return Path(path_str) if path_str else None


def resolve_board_only_import(parent, pcbdoc: Path
                              ) -> tuple[Path, Path | None] | None:
    """Ask how to import the picked ``.PcbDoc``.

    Returns ``(design path, board)`` for the import: ``(pcbdoc, pcbdoc)`` for
    board only, ``(project, pcbdoc)`` for its project, ``(project, None)`` for
    a project picked by hand that does not list this board (the import then
    asks which of its boards to use). ``None`` when the user cancelled.
    """
    from fypa.viewer.prefs import (load_show_board_only_warning,
                                   save_show_board_only_warning)
    pcbdoc = Path(pcbdoc)
    owner = find_owning_project(pcbdoc)
    if owner is not None:
        answer = _ask_project_found(parent, pcbdoc, owner)
        if answer == USE_PROJECT:
            return owner, pcbdoc
        if answer == BOARD_ONLY:
            return pcbdoc, pcbdoc
        return None

    if not load_show_board_only_warning():
        return pcbdoc, pcbdoc
    answer, dont_show = _ask_no_project(parent, pcbdoc)
    if answer == CANCEL:
        return None
    if dont_show:
        _switch_warning_off(parent, save_show_board_only_warning)
    if answer == BOARD_ONLY:
        return pcbdoc, pcbdoc
    project = _pick_project(parent, pcbdoc)
    if project is None:
        return None
    return project, (pcbdoc if project_lists_board(project, pcbdoc) else None)


# --- KiCad: a board without its schematic --------------------------------------

def kicad_no_schematic_text(board: Path) -> str:
    from fypa.design_source import (KICAD_NO_SCHEMATIC_MISSING,
                                    KICAD_NO_SCHEMATIC_STILL_READ,
                                    kicad_schematic_path)
    items = "".join(f"<li><b>{escape(head)}</b> - {escape(body)}</li>"
                    for head, body in KICAD_NO_SCHEMATIC_MISSING)
    sch = kicad_schematic_path(board).name
    return (
        f"<p>FYPA found no schematic for <b>{escape(board.name)}</b>: "
        f"<b>{escape(sch)}</b> is not in the board's folder, so the board will "
        "be read on its own.</p>"
        "<p>Most of what FYPA needs is on the board, as Update PCB from "
        "Schematic copies symbol fields onto the footprints. Without the "
        "schematic these will be missing:</p>"
        f"<ul style='margin-left:-20px;'>{items}</ul>"
        f"<p>{escape(KICAD_NO_SCHEMATIC_STILL_READ)}</p>"
        f"<p><b>If you have the schematic, put {escape(sch)} (and its "
        "sub-sheets) beside the board and import again.</b></p>")


def _ask_kicad_no_schematic(parent, board: Path) -> tuple[bool, bool]:
    """``(continue, don't show again ticked)``."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("Import a KiCad board without its schematic")
    box.setTextFormat(Qt.RichText)
    box.setText(kicad_no_schematic_text(board))
    dont_show = QCheckBox("Don't show this again (Settings > General options)")
    box.setCheckBox(dont_show)
    go = box.addButton("Continue without Schematic", QMessageBox.AcceptRole)
    box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(go)
    box.exec()
    return box.clickedButton() is go, dont_show.isChecked()


def confirm_kicad_without_schematic(parent, board: Path) -> bool:
    """For a KiCad board with no ``.kicad_sch`` beside it: warn (unless the
    shared board-only warning is switched off) and return whether to go on.
    A board with its schematic returns ``True`` without asking."""
    from fypa.design_source import is_kicad_without_schematic
    from fypa.viewer.prefs import (load_show_board_only_warning,
                                   save_show_board_only_warning)
    if not is_kicad_without_schematic(board) or not load_show_board_only_warning():
        return True
    go, dont_show = _ask_kicad_no_schematic(parent, Path(board))
    if go and dont_show:
        _switch_warning_off(parent, save_show_board_only_warning)
    return go


def _switch_warning_off(parent, save) -> None:
    save(False)
    sync = getattr(parent, "_settings_board_only_check", None)
    if sync is not None:
        sync.setChecked(False)


__all__ = ["confirm_kicad_without_schematic", "kicad_no_schematic_text",
           "no_project_text", "project_found_text", "resolve_board_only_import"]
