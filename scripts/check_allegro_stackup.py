# From FYSA (github.com/anarthrous-eda/FYSA) scripts/check_allegro_stackup.py, with names changed for
# FYPA. AGPL-3.0-or-later; see NOTICE.
"""Print the stack-up FYPA reads from Allegro boards, and compare it with
Allegro's own report where there is one.

    uv run python scripts/check_allegro_stackup.py BOARD.brd [BOARD.brd ...]
    uv run python scripts/check_allegro_stackup.py --public DIR

``--public DIR`` runs every ``.brd`` under ``DIR/boards`` (KiCad's public
Allegro test boards, as allegro-brd-decoder's ``scripts/fetch_test_boards.py``
downloads them). A board with a ``<name>.brd.alg`` beside it is compared with
that file: it is the ASCII report Cadence's ``extracta`` tool wrote for the
board, with a ``LAYER_SORT ... LAYER_THICKNESS`` table. The comparison and the
summary lines are the numbers quoted in FYSA's docs/validation.md and
docs/allegro-stackup-notes.md.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fypa.allegro.stackup import (  # noqa: E402
    AllegroStackup,
    StackupNotDecoded,
    read_stackup,
)

MIL_MM = 0.0254


@dataclass(frozen=True)
class ExtractLayer:
    """One row of the extract's layer table (surfaces included)."""
    sort: int
    subclass: str
    conductor: bool
    dk: float
    material: str
    thickness_mil: float


def read_extract(path: Path) -> tuple[float | None, list[ExtractLayer]]:
    """``(board thickness in mils, layer rows)`` of an ``extracta`` report.

    The report is ``!``-separated: an ``A!`` line names a table's columns and
    the ``S!`` lines after it are its rows."""
    board_mil: float | None = None
    layers: list[ExtractLayer] = []
    columns: list[str] = []
    with open(path, encoding="latin-1") as fh:
        for line in fh:
            parts = line.rstrip("\r\n").split("!")
            if parts[0] == "A":
                if layers:
                    break                      # the layer table is over
                columns = parts[1:]
                continue
            if parts[0] != "S" or not columns:
                continue
            row = dict(zip(columns, parts[1:], strict=False))
            if "BOARD_THICKNESS" in row and board_mil is None:
                # The board row has more fields than the header names, so
                # take the thickness as the last field that ends in " mil".
                text = [p for p in parts if p.endswith(" mil")]
                if text:
                    board_mil = float(text[-1].split()[0])
            elif "LAYER_SORT" in row:
                layers.append(ExtractLayer(
                    sort=int(row["LAYER_SORT"]), subclass=row["LAYER_SUBCLASS"],
                    conductor=row["LAYER_CONDUCTOR"] == "YES",
                    dk=float(row["LAYER_DIELECTRIC_CONSTANT"]),
                    material=row["LAYER_MATERIAL"],
                    thickness_mil=float(row["LAYER_THICKNESS"].split()[0])))
    return board_mil, layers


def decode(path: Path) -> tuple[AllegroStackup, list[str]]:
    """The stack-up of the board at *path* and its copper layer names."""
    import allegro_brd

    data = path.read_bytes()
    brd = allegro_brd.read_brd(data)
    board = allegro_brd.build_board(brd)
    return read_stackup(brd, data, len(board.layers)), [la.name for la in board.layers]


def compare(stack: AllegroStackup, names: list[str], extract: list[ExtractLayer]
            ) -> tuple[int, float, list[str]]:
    """``(rows compared, largest thickness difference in mm, mismatches)`` of
    FYPA's layers against the extract's rows (its surface rows left out)."""
    rows = [r for r in extract if r.conductor or r.material != "AIR"]
    problems: list[str] = []
    if len(rows) != len(stack.layers):
        return 0, 0.0, [f"{len(stack.layers)} layers read, {len(rows)} in the extract"]
    worst = 0.0
    for la, row in zip(stack.layers, rows, strict=True):
        worst = max(worst, abs(la.thickness_mm - row.thickness_mil * MIL_MM))
        if la.is_copper != row.conductor:
            problems.append(f"layer {row.sort}: conductor flag differs")
        if la.material != row.material:
            problems.append(f"layer {row.sort}: material {la.material!r} != {row.material!r}")
        if la.is_copper and names[la.etch_index or 0] != row.subclass:
            problems.append(f"layer {row.sort}: name differs")
        if la.dk is None or abs(la.dk - row.dk) > 5e-7:
            problems.append(f"layer {row.sort}: Dk {la.dk} != {row.dk}")
    return len(rows), worst, problems


def report(path: Path, show_layers: bool) -> bool:
    """Print one board's result. False when a comparison found a mismatch."""
    import allegro_brd

    label = path.name if show_layers else path.parent.name
    try:
        stack, names = decode(path)
    except allegro_brd.AllegroError as e:
        print(f"{label}: not read by the decoder ({str(e)[:60]})")
        return True
    except StackupNotDecoded as e:
        print(f"{label}: stack-up not decoded: {e}")
        return True
    print(f"{label}: Allegro {stack.version}, {len(stack.copper)} copper layers, "
          f"{len(stack.layers)} layers, {stack.total_thickness_mm:.4f} mm "
          f"({stack.total_thickness_mm / MIL_MM:.3f} mil), {stack.source}")
    for c in stack.cautions:
        print(f"    to check: {c}")
    if show_layers:
        for la in stack.layers:
            name = names[la.etch_index] if la.etch_index is not None else ""
            dk = "" if la.dk is None else f"Dk {la.dk:g}"
            df = "" if la.df is None else f"Df {la.df:g}"
            print(f"    {la.ordinal:3d} {la.kind:<10} {name:<14} {la.material:<18} "
                  f"{la.thickness_mm:8.5f} mm {la.thickness_mm / MIL_MM:8.4f} mil  {dk} {df}")
    alg = path.with_name(path.name + ".alg")
    if not alg.is_file():
        return True
    board_mil, rows = read_extract(alg)
    n, worst, problems = compare(stack, names, rows)
    total = (f", board thickness {board_mil:.6f} mil in the extract against "
             f"{stack.total_thickness_mm / MIL_MM:.6f} mil read"
             if board_mil is not None else "")
    print(f"    against Cadence's extract: {n} layers compared, largest thickness "
          f"difference {worst * 1e6:.3f} nm, {len(problems)} mismatches{total}")
    for p in problems:
        print(f"    MISMATCH {p}")
    return not problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("boards", nargs="*", type=Path)
    ap.add_argument("--public", type=Path, help="folder holding KiCad's boards/ folder")
    args = ap.parse_args(argv)
    paths = list(args.boards)
    if args.public:
        paths += sorted((args.public / "boards").glob("*/*.brd"))
    if not paths:
        ap.error("give a board or --public DIR")
    ok = True
    for p in paths:
        ok = report(p, show_layers=p in args.boards) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
