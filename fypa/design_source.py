"""Which CAD tool a loaded design came from, for wording and coordinates.

A solve's metadata names its design by ``prjpcb_path`` (an Altium ``.PrjPcb``,
an Altium ``.PcbDoc`` imported on its own - see :func:`is_board_only_path` -
a KiCad ``.kicad_pcb``, an Allegro ``.brd`` or a Gerber import's pseudo-path)
and, for the non-Altium kinds, a ``source_kind``. Viewer code asks here rather
than testing suffixes itself, so the kinds are told apart in one place.

No Qt imports: also used by the report and the CLI.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fypa.allegro import ALLEGRO_SUFFIXES, is_allegro_path
from fypa.kicad import is_kicad_path

ALTIUM = "altium"
KICAD = "kicad"
GERBER = "gerber"
ALLEGRO = "allegro"

# The design tool to name in a message. A Gerber import has no tool to go back
# to; it is "Altium" only where callers already branch on Gerber first.
TOOL_NAMES = {ALTIUM: "Altium", KICAD: "KiCad", ALLEGRO: "Allegro", GERBER: "Altium"}


def kind_of_path(path: str | Path | None) -> str:
    """``"kicad"`` for a KiCad board / project path, ``"allegro"`` for an
    Allegro ``.brd``, else ``"altium"``. A ``.brd`` that is gone from disk
    still counts as Allegro: FYPA stores no other kind."""
    if is_kicad_path(path):
        return KICAD
    if path and Path(path).suffix.lower() in ALLEGRO_SUFFIXES and (
            is_allegro_path(path) or not Path(path).exists()):
        return ALLEGRO
    return ALTIUM


def source_kind(metadata: Mapping[str, Any] | None) -> str:
    """``"altium"``, ``"kicad"``, ``"allegro"`` or ``"gerber"`` for a solve's metadata.

    Metadata written before KiCad support carries no ``source_kind`` for an
    Altium or KiCad design, so the path decides when the field is absent.
    """
    md = metadata or {}
    kind = md.get("source_kind")
    if kind in (GERBER, KICAD, ALLEGRO):
        return kind
    return kind_of_path(md.get("prjpcb_path"))


def tool_name(metadata: Mapping[str, Any] | None) -> str:
    """The design tool to name in a message: ``"KiCad"``, ``"Allegro"`` or
    ``"Altium"`` (see :data:`TOOL_NAMES`)."""
    return TOOL_NAMES[source_kind(metadata)]


def is_kicad(metadata: Mapping[str, Any] | None) -> bool:
    return source_kind(metadata) == KICAD


def display_y_sign(metadata: Mapping[str, Any] | None) -> float:
    """Multiply a FYPA Y by this to get the Y the design tool shows.

    FYPA works Y-up, as Altium does. KiCad shows Y growing down the page, and
    its boards are read mirrored to Y-up (``fypa.kicad.extract``), so a KiCad
    design's Y is shown and typed negated, and matches the KiCad status bar.
    """
    return -1.0 if is_kicad(metadata) else 1.0


def is_live_design_path(path: str | Path | None) -> bool:
    """True for a design FYPA can read again from disk: an Altium ``.PrjPcb``,
    an Altium ``.PcbDoc`` imported on its own, a KiCad board / project or an
    Allegro ``.brd``.
    False for a Gerber import's pseudo-path, a bare solution and ``None``.
    Reload Design and the design-changed watch act only on these."""
    if not path:
        return False
    return (Path(path).suffix.lower() == ".prjpcb" or is_board_only_path(path)
            or kind_of_path(path) in (KICAD, ALLEGRO))


# --- an Altium board imported without its project ------------------------------
#
# A .PcbDoc picked on its own is keyed by the PcbDoc everywhere FYPA stores a
# project path (as a KiCad design is keyed by its .kicad_pcb): ``prjpcb_path``
# and ``pcbdoc_path`` are both the board. Only the board half of the extract
# runs - no schematics, so no schematic PDN_* parameters, compiled netlist or
# assembly variants (those live in the .PrjPcb and its SchDocs).

BOARD_ONLY_SUFFIX = ".pcbdoc"

# File-dialog filter for picking an Altium design: the project first (the
# better choice), the board accepted too.
ALTIUM_DESIGN_FILTER = "Altium project or board (*.PrjPcb *.PcbDoc)"


def is_board_only_path(path: str | Path | None) -> bool:
    """True when *path* names an Altium ``.PcbDoc`` used as the design itself
    (imported without its ``.PrjPcb``)."""
    if not path:
        return False
    return Path(path).suffix.lower() == BOARD_ONLY_SUFFIX


def is_board_only(metadata: Mapping[str, Any] | None) -> bool:
    """True for a solve of an Altium board imported without its project."""
    md = metadata or {}
    return (md.get("source_kind") not in (GERBER, KICAD, ALLEGRO)
            and is_board_only_path(md.get("prjpcb_path")))


# What a board-only import does not have, worded once for the import dialog,
# the command line and the Design issues note.
BOARD_ONLY_MISSING: tuple[tuple[str, str], ...] = (
    ("Schematic PDN parameters",
     "sources, sinks, regulators and series parts defined with PDN_* "
     "parameters on the schematic are not read. Only PDN_* parameters an ECO "
     "copied onto the board's components are, and local sheet net names in "
     "them cannot be resolved."),
    ("Assembly variants",
     "every part is treated as fitted, including parts a variant marks Not "
     "Fitted."),
    ("Part values from the schematic",
     "0 Ω links, Net Ties and low-value resistors are found from the values "
     "on the board's components only, so some may be missed."),
    ("Schematic change detection",
     "FYPA only notices when the board file changes."),
)

BOARD_ONLY_STILL_READ = (
    "Copper, stackup, nets, parts and pads are all read from the board, so "
    "once the sources and sinks are set up the results are as accurate as "
    "from the project.")


def board_only_summary() -> str:
    """One paragraph for a log line or the Design issues note."""
    missing = "; ".join(f"{head.lower()}: {body}"
                        for head, body in BOARD_ONLY_MISSING)
    return (f"This design was imported from a PcbDoc without its .PrjPcb, so "
            f"it has no schematic. Not available - {missing} "
            f"{BOARD_ONLY_STILL_READ} Import the .PrjPcb instead when you have "
            "it.")


# --- a KiCad board without its schematic ---------------------------------------
#
# A KiCad project is one folder of same-named files - Board.kicad_pro
# (settings), Board.kicad_pcb, Board.kicad_sch (the root sheet; KiCad names it
# after the project) - so picking the .kicad_pro or the .kicad_pcb reads the
# same thing. What can be missing is the schematic. Less is lost than for an
# Altium PcbDoc: Update PCB from Schematic copies symbol fields (PDN_*) onto
# the footprints, and KiCad 10 keeps variants in the board.

KICAD_NO_SCHEMATIC_MISSING: tuple[tuple[str, str], ...] = (
    ("Schematic-only fields",
     "PDN_* fields and part values still on the symbols are not read - only "
     "those Update PCB from Schematic copied onto the footprints."),
    ("Schematic net names",
     "a PDN_*_NET field that names a net the way the schematic does, not "
     "the board, cannot be translated."),
    ("Do-not-populate on symbols",
     "parts marked DNP only on the schematic are treated as fitted."),
    ("Power symbols",
     "Auto setup cannot use them to recognise supply rails."),
)

KICAD_NO_SCHEMATIC_STILL_READ = (
    "Copper, stackup, nets, footprints with their fields, and variants are "
    "all read from the board.")


def kicad_schematic_path(board: str | Path) -> Path:
    """The root schematic FYPA reads for a KiCad board: ``<board>.kicad_sch``
    beside it (KiCad names the root sheet after the project)."""
    return Path(board).with_suffix(".kicad_sch")


def is_kicad_without_schematic(path: str | Path | None) -> bool:
    """True for a KiCad board / project whose root schematic is not on disk."""
    if not path or not is_kicad_path(path):
        return False
    return not kicad_schematic_path(path).is_file()


def is_kicad_no_schematic(metadata: Mapping[str, Any] | None) -> bool:
    """True for a solve of a KiCad board that was read without its
    schematic (recorded in the metadata when the design was loaded)."""
    md = metadata or {}
    return bool(md.get("kicad_no_schematic")) and source_kind(md) == KICAD


def kicad_no_schematic_summary(board_name: str = "") -> str:
    """One paragraph for a log line or the Design issues note."""
    sch = (Path(board_name).with_suffix(".kicad_sch").name if board_name
           else "its .kicad_sch")
    missing = "; ".join(f"{head.lower()}: {body}"
                        for head, body in KICAD_NO_SCHEMATIC_MISSING)
    return (f"This KiCad board was read without its schematic ({sch} is not "
            f"beside it). Not available - {missing} "
            f"{KICAD_NO_SCHEMATIC_STILL_READ} Put the schematic beside the "
            "board and reload to read it.")


def project_lists_board(prjpcb: str | Path, pcbdoc: str | Path) -> bool:
    """True when the ``.PrjPcb`` *prjpcb* lists *pcbdoc* among its
    documents (its ``DocumentPath=`` lines; no Altium parser needed)."""
    from fypa.limits import key_values
    from fypa.safe_paths import on_other_share

    prjpcb, pcbdoc = Path(prjpcb), Path(pcbdoc)
    try:
        text = prjpcb.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    target = _norm(pcbdoc)
    for value in key_values(text, "DocumentPath"):
        rel = value.strip('"').replace("\\", "/")
        if on_other_share(rel, pcbdoc):
            continue
        if _norm(prjpcb.parent / rel) == target:
            return True
    return False


def _norm(path: Path) -> str:
    try:
        path = path.resolve()
    except (OSError, ValueError):
        pass
    return str(path).replace("\\", "/").lower()   # Altium is Windows-only


def find_owning_project(pcbdoc: str | Path) -> Path | None:
    """The ``.PrjPcb`` that lists *pcbdoc* among its documents, or ``None``.

    Looks in the board's own folder, then the folder above it (projects that
    keep the board in a ``PCB`` sub-folder). Only reads each project's
    ``DocumentPath=`` lines, so it is cheap and needs no Altium parser. When
    several projects list the board, the one in the board's folder wins,
    then the first by name."""
    board = Path(pcbdoc)
    folders = [board.parent]
    if board.parent.parent != board.parent:
        folders.append(board.parent.parent)
    for folder in folders:
        try:
            projects = sorted((p for p in folder.iterdir()
                               if p.suffix.lower() == ".prjpcb" and p.is_file()),
                              key=lambda p: p.name.lower())
        except OSError:
            continue
        for prj in projects:
            if project_lists_board(prj, board):
                return prj
    return None
