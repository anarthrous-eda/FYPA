"""Importing an Altium .PcbDoc without its .PrjPcb (board only).

The board is the design key (``prjpcb_path`` and ``pcbdoc_path`` are both the
PcbDoc), only the board half of the extract runs, the setup lives in its own
``.board-only.fypa-setup.json``, and the import steers the user to the
project: always when FYPA finds it, and with a "don't show again" warning
when it does not.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from fypa import design_source as DS

REPO_ROOT = Path(__file__).resolve().parents[1]
SANDBOX = REPO_ROOT / "ExampleDesigns" / "Sandbox"


def _project(folder: Path, name: str, *docs: str) -> Path:
    prj = folder / name
    prj.write_text("[Design]\n" + "".join(f"DocumentPath={d}\n" for d in docs)
                   + "OutputDocumentPath1=\n", encoding="utf-8")
    return prj


# --- telling a board-only design apart -----------------------------------------
@pytest.mark.parametrize("path, board_only", [
    ("d/B.PcbDoc", True), ("d/B.PCBDOC", True), ("d/B.PrjPcb", False),
    ("d/B.kicad_pcb", False), ("g/g.fypa-gerber", False), ("", False),
    (None, False),
])
def test_is_board_only_path(path, board_only):
    assert DS.is_board_only_path(path) is board_only


def test_board_only_metadata_is_still_altium():
    md = {"prjpcb_path": "d/B.PcbDoc", "pcbdoc_path": "d/B.PcbDoc"}
    assert DS.is_board_only(md)
    assert DS.source_kind(md) == "altium" and DS.tool_name(md) == "Altium"
    assert not DS.is_board_only({"prjpcb_path": "d/B.PrjPcb"})
    assert DS.is_live_design_path("d/B.PcbDoc")       # Reload + change watch


# --- finding the board's project -------------------------------------------------
def test_find_owning_project_beside_the_board(tmp_path):
    board = tmp_path / "Main.PcbDoc"
    board.write_bytes(b"\x00binary")
    _project(tmp_path, "Other.PrjPcb", "Other.PcbDoc")
    owner = _project(tmp_path, "Main.PrjPcb", "Main.SchDoc", "Main.PcbDoc")
    assert DS.find_owning_project(board) == owner
    assert DS.project_lists_board(owner, board)


def test_find_owning_project_one_folder_up(tmp_path):
    (tmp_path / "PCB").mkdir()
    board = tmp_path / "PCB" / "Rev2.PcbDoc"
    board.write_bytes(b"")
    owner = _project(tmp_path, "Proj.PrjPcb", "PCB\\Rev2.PcbDoc")
    assert DS.find_owning_project(board) == owner


def test_find_owning_project_none(tmp_path):
    board = tmp_path / "Lonely.PcbDoc"
    board.write_bytes(b"")
    _project(tmp_path, "Proj.PrjPcb", "Something.PcbDoc")
    # OutputDocumentPath lines are not documents.
    (tmp_path / "Odd.PrjPcb").write_text("OutputDocumentPath1=Lonely.PcbDoc\n")
    assert DS.find_owning_project(board) is None


def test_summary_names_what_is_missing():
    text = DS.board_only_summary()
    for head, _body in DS.BOARD_ONLY_MISSING:
        assert head.lower() in text
    assert ".PrjPcb" in text


# --- the extract -----------------------------------------------------------------
@pytest.mark.skipif(not (SANDBOX / "Sandbox.PcbDoc").exists(),
                    reason="Sandbox example not present")
def test_board_only_extract_reads_the_board_and_no_schematic():
    from fypa.altium.extract import extract_project
    board = extract_project(SANDBOX / "Sandbox.PcbDoc")
    full = extract_project(SANDBOX / "Sandbox.PrjPcb")
    assert board.prjpcb_path == SANDBOX / "Sandbox.PcbDoc"
    assert board.pcbdoc_path == (SANDBOX / "Sandbox.PcbDoc").resolve()
    assert board.sch_components == () and board.compiled_netlist is None
    assert board.schdoc_paths == {} and board.sch_sheet_symbols == ()
    assert len(board.tracks) == len(full.tracks)
    assert [c.designator for c in board.pcb_components] == \
        [c.designator for c in full.pcb_components]


@pytest.mark.skipif(not (SANDBOX / "Sandbox.PcbDoc").exists(),
                    reason="Sandbox example not present")
def test_board_only_has_no_variants():
    from fypa.altium.variants import read_variants
    assert not read_variants(SANDBOX / "Sandbox.PcbDoc").variants


def test_fingerprint_is_the_board_alone(tmp_path):
    from fypa.cli import _project_file_fingerprints, _resolve_pcbdoc
    board = tmp_path / "B.PcbDoc"
    board.write_bytes(b"DocumentPath=Other.SchDoc\n")   # never parsed as text
    (tmp_path / "Other.SchDoc").write_bytes(b"")
    assert list(_project_file_fingerprints(board)) == [str(board.resolve())]
    assert _resolve_pcbdoc(board, None) == board


# --- the setup file ------------------------------------------------------------------
def test_board_only_setup_has_its_own_file(tmp_path):
    from fypa.setup_sidecar import sidecar_path
    board = tmp_path / "B.PcbDoc"
    prj = tmp_path / "B.PrjPcb"
    assert sidecar_path(prj, board).name == "B.fypa-setup.json"
    assert sidecar_path(board, board).name == "B.board-only.fypa-setup.json"


def test_board_only_and_project_setups_never_meet(tmp_path, monkeypatch):
    import fypa.cli as cli
    from fypa.project_file import EditorDirective
    from fypa.setup_sidecar import load_setup, save_setup
    monkeypatch.setattr(cli, "_CACHE_DIR", tmp_path / "cache")
    board = tmp_path / "B.PcbDoc"
    board.write_bytes(b"")
    prj = _project(tmp_path, "B.PrjPcb", "B.PcbDoc")

    def directive(des: str) -> EditorDirective:
        return EditorDirective(kind="component", role="SINK", designator=des,
                               single_net=False, p_net="+3V3", n_net="GND",
                               current=0.5)

    save_setup(prj, board, [directive("U1")], [])
    assert load_setup(board, board) is None             # project's not seen
    save_setup(board, board, [directive("U2")], [])
    assert [d.designator for d in load_setup(prj, board).directives] == ["U1"]
    assert [d.designator for d in load_setup(board, board).directives] == ["U2"]


def test_import_setup_from_a_pcbdoc_finds_either_file(tmp_path):
    from fypa.setup_sidecar import load_setup_file
    board = tmp_path / "B.PcbDoc"
    board.write_bytes(b"")
    msg = load_setup_file(board)
    assert isinstance(msg, str) and "B.fypa-setup.json" in msg
    (tmp_path / "B.board-only.fypa-setup.json").write_text("{not json")
    msg = load_setup_file(board)
    assert isinstance(msg, str) and "B.board-only.fypa-setup.json" in msg


# --- Recent list, issues, report ---------------------------------------------------
def test_recent_entry_is_marked_board_only():
    from fypa.viewer.prefs import recent_project_label, recent_project_tooltip
    from fypa.viewer.recent_panel import _chip_kind
    entry = {"kind": "altium", "prjpcb_path": "C:/d/Board.PcbDoc",
             "pcbdoc_path": "C:/d/Board.PcbDoc"}
    assert recent_project_label(entry) == "Board.PcbDoc - d [board only]"
    assert "Board only" in recent_project_tooltip(entry)
    assert _chip_kind(entry) == "altium"


def test_board_only_design_carries_a_note():
    from fypa.design_issues import NOTE, collect_design_issues
    issues = collect_design_issues({"prjpcb_path": "B.PcbDoc"})
    note = [i for i in issues if i.kind == "board-only"]
    assert len(note) == 1 and note[0].severity == NOTE
    assert not any(i.kind == "board-only"
                   for i in collect_design_issues({"prjpcb_path": "B.PrjPcb"}))


def test_report_header_says_board_only():
    from fypa.report.model import Report, ReportSettings, design_rows
    r = Report(project_name="B", prjpcb_path="d/B.PcbDoc",
               pcbdoc_path="d/B.PcbDoc", generated="2026-11-28 12:00",
               fypa_version="x", settings=ReportSettings(), rails=[],
               design_findings=[])
    rows = dict(design_rows(r))
    assert "PCB" not in rows and "without its project" in rows["Source"]


# --- the import prompts -------------------------------------------------------------
@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture()
def prompts(monkeypatch, qapp):
    """Script the two dialogs and the board-only-warning preference."""
    from fypa.viewer import board_only_prompt as BP
    from fypa.viewer import prefs
    state = {"show": True, "found": None, "none": None, "asked": [],
             "picked": None}
    monkeypatch.setattr(prefs, "load_show_board_only_warning",
                        lambda: state["show"])
    monkeypatch.setattr(prefs, "save_show_board_only_warning",
                        lambda v: state.__setitem__("show", bool(v)))

    def found(_parent, _pcb, _prj):
        state["asked"].append("found")
        return state["found"]

    def none(_parent, _pcb):
        state["asked"].append("none")
        return state["none"]

    monkeypatch.setattr(BP, "_ask_project_found", found)
    monkeypatch.setattr(BP, "_ask_no_project", none)
    monkeypatch.setattr(BP, "_pick_project", lambda _p, _b: state["picked"])
    return BP, state


def test_project_found_is_always_offered(tmp_path, prompts):
    BP, state = prompts
    board = tmp_path / "B.PcbDoc"
    board.write_bytes(b"")
    prj = _project(tmp_path, "B.PrjPcb", "B.PcbDoc")
    state["show"] = False                     # the warning is switched off...
    state["found"] = BP.USE_PROJECT
    assert BP.resolve_board_only_import(None, board) == (prj, board)
    assert state["asked"] == ["found"]        # ...the project prompt is not
    state["found"] = BP.BOARD_ONLY
    assert BP.resolve_board_only_import(None, board) == (board, board)
    state["found"] = BP.CANCEL
    assert BP.resolve_board_only_import(None, board) is None


def test_no_project_warning_and_dont_show_again(tmp_path, prompts):
    BP, state = prompts
    board = tmp_path / "B.PcbDoc"
    board.write_bytes(b"")
    state["none"] = (BP.CANCEL, True)
    assert BP.resolve_board_only_import(None, board) is None
    assert state["show"]                      # a cancel saves nothing
    state["none"] = (BP.BOARD_ONLY, True)
    assert BP.resolve_board_only_import(None, board) == (board, board)
    assert not state["show"]
    state["asked"].clear()
    assert BP.resolve_board_only_import(None, board) == (board, board)
    assert state["asked"] == []               # not asked again


def test_choose_project_by_hand(tmp_path, prompts):
    BP, state = prompts
    board = tmp_path / "B.PcbDoc"
    board.write_bytes(b"")
    (tmp_path / "x").mkdir()
    other = _project(tmp_path / "x", "Other.PrjPcb", "Other.PcbDoc")
    state["none"] = (BP.CHOOSE_PROJECT, False)
    state["picked"] = other
    # A project that doesn't list this board: its own board picker decides.
    assert BP.resolve_board_only_import(None, board) == (other, None)
    state["picked"] = None
    assert BP.resolve_board_only_import(None, board) is None


def test_warning_text_lists_what_is_missing():
    from fypa.viewer.board_only_prompt import no_project_text, project_found_text
    text = no_project_text(Path("d/B.PcbDoc"))
    assert "B.PcbDoc" in text and "import that instead" in text
    for head, _body in DS.BOARD_ONLY_MISSING:
        assert head in text
    assert "B.PrjPcb" in project_found_text(Path("d/B.PcbDoc"),
                                            Path("d/B.PrjPcb"))


# --- KiCad: a board without its schematic -------------------------------------
def _kicad(folder: Path, *, schematic: bool) -> Path:
    board = folder / "Board.kicad_pcb"
    board.write_text("(kicad_pcb)")
    (folder / "Board.kicad_pro").write_text("{}")
    if schematic:
        (folder / "Board.kicad_sch").write_text("(kicad_sch)")
    return board


def test_kicad_without_schematic_is_told_apart(tmp_path):
    board = _kicad(tmp_path, schematic=False)
    assert DS.is_kicad_without_schematic(board)
    assert DS.is_kicad_without_schematic(tmp_path / "Board.kicad_pro")
    assert DS.kicad_schematic_path(board).name == "Board.kicad_sch"
    (tmp_path / "Board.kicad_sch").write_text("(kicad_sch)")
    assert not DS.is_kicad_without_schematic(board)
    assert not DS.is_kicad_without_schematic(tmp_path / "X.PcbDoc")
    assert not DS.is_board_only_path(board)            # never an Altium board


def test_kicad_no_schematic_note_comes_from_the_metadata():
    from fypa.design_issues import NOTE, collect_design_issues
    md = {"prjpcb_path": "d/Board.kicad_pcb", "source_kind": "kicad",
          "kicad_no_schematic": True}
    note = [i for i in collect_design_issues(md) if i.kind == "kicad-no-schematic"]
    assert len(note) == 1 and note[0].severity == NOTE
    assert "Board.kicad_sch" in note[0].message
    md.pop("kicad_no_schematic")
    assert not any(i.kind == "kicad-no-schematic"
                   for i in collect_design_issues(md))


def test_kicad_metadata_records_the_missing_schematic(tmp_path):
    from fypa.altium.loader import build_solve_metadata
    from fypa.kicad.extract import extract_kicad_project
    ex_pcb = REPO_ROOT / "ExampleDesigns" / "KiCad_Sandbox" / "KiCad_Sandbox.kicad_pcb"
    if not ex_pcb.exists():
        pytest.skip("KiCad example not present")
    import shutil
    board = tmp_path / ex_pcb.name
    shutil.copy(ex_pcb, board)
    from fypa.altium.loader import load_project
    assert extract_kicad_project(board).sch_components == ()
    md = build_solve_metadata(load_project(board))
    assert md.get("kicad_no_schematic") is True
    assert "kicad_no_schematic" not in build_solve_metadata(load_project(ex_pcb))


def test_kicad_recent_entry_is_marked_without_schematic(tmp_path):
    from fypa.viewer.prefs import recent_project_label
    board = _kicad(tmp_path, schematic=False)
    entry = {"kind": "altium", "prjpcb_path": str(board),
             "pcbdoc_path": str(board)}
    assert recent_project_label(entry).endswith("[KiCad, no schematic]")
    (tmp_path / "Board.kicad_sch").write_text("(kicad_sch)")
    assert recent_project_label(entry).endswith("[KiCad]")


def test_kicad_warning_uses_the_shared_setting(tmp_path, monkeypatch, qapp):
    from fypa.viewer import board_only_prompt as BP
    from fypa.viewer import prefs
    state = {"show": True, "answer": (True, False), "asked": 0}
    monkeypatch.setattr(prefs, "load_show_board_only_warning",
                        lambda: state["show"])
    monkeypatch.setattr(prefs, "save_show_board_only_warning",
                        lambda v: state.__setitem__("show", bool(v)))

    def ask(_p, _b):
        state["asked"] += 1
        return state["answer"]

    monkeypatch.setattr(BP, "_ask_kicad_no_schematic", ask)
    with_sch = _kicad(tmp_path, schematic=True)
    assert BP.confirm_kicad_without_schematic(None, with_sch)
    assert state["asked"] == 0                 # has its schematic: no prompt
    (tmp_path / "Board.kicad_sch").unlink()
    state["answer"] = (False, True)
    assert not BP.confirm_kicad_without_schematic(None, with_sch)
    assert state["show"]                       # a cancel saves nothing
    state["answer"] = (True, True)
    assert BP.confirm_kicad_without_schematic(None, with_sch)
    assert not state["show"]
    assert BP.confirm_kicad_without_schematic(None, with_sch)
    assert state["asked"] == 2                 # switched off: not asked again
    assert "Board.kicad_sch" in BP.kicad_no_schematic_text(with_sch)


def test_choose_pcbdoc_is_the_board_itself(tmp_path, qapp):
    from fypa.viewer.solve_worker import _choose_pcbdoc
    board = tmp_path / "B.PcbDoc"
    board.write_bytes(b"")
    assert _choose_pcbdoc(None, board) == (True, board)


def test_setup_chooser_disables_only_the_schematic_route(qapp):
    from fypa.viewer import setup_chooser as SC
    dlg = SC.SetupChooserDialog(None, board_only=True)
    assert not dlg.card_buttons[SC.ROUTE_ALTIUM].isEnabled()
    for route in (SC.ROUTE_BOARD, SC.ROUTE_AUTO, SC.ROUTE_MANUAL):
        assert dlg.card_buttons[route].isEnabled()
