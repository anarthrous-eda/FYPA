"""The copper FYPA solves on the KiCad example is the copper KiCad plots.

Reference: the copper Gerbers KiCad 10.0.9 wrote for
``ExampleDesigns/KiCad_Sandbox`` (KiCad 9.0.6 plots the same shapes), kept in
``tests/fixtures/kicad_sandbox_gerbers/``. To make them again after a change
to the board::

    kicad-cli pcb export gerbers -l F.Cu,B.Cu -o DIR KiCad_Sandbox.kicad_pcb

The comparison is the one the Altium board gets
(``tools/geometry_vs_gerber.py``), with the same pass marks.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD = REPO_ROOT / "ExampleDesigns" / "KiCad_Sandbox" / "KiCad_Sandbox.kicad_pcb"
GERBERS = REPO_ROOT / "tests" / "fixtures" / "kicad_sandbox_gerbers"
FILMS = {1: "KiCad_Sandbox-F_Cu.gtl", 32: "KiCad_Sandbox-B_Cu.gbl"}

_spec = importlib.util.spec_from_file_location(
    "geometry_vs_gerber", REPO_ROOT / "tools" / "geometry_vs_gerber.py")
assert _spec is not None and _spec.loader is not None
T = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = T
_spec.loader.exec_module(T)


def _compare(board: Path, *, fine: bool = True) -> dict:
    pytest.importorskip("gerbonara")
    from fypa.gerber.extract import render_gerber_to_shapely

    with T.tessellation(T.FINE_CHORD_MM if fine else None,
                        T.FINE_CIRCLE_SEGMENTS if fine else None):
        copper = T.fypa_board(board)
        # Every copper layer is compared, so one added later can't be missed.
        assert set(copper.by_layer) == set(FILMS)
        return {lid: T.compare_layer(
                    lid, copper.layer_names[lid], copper.by_layer[lid],
                    T.GerberFilm(render_gerber_to_shapely(GERBERS / name), 0))
                for lid, name in FILMS.items()}


@pytest.mark.parametrize("fine", [True, False], ids=["fine", "normal"])
def test_every_copper_layer_matches_kicads_gerber(fine):
    for row in _compare(BOARD, fine=fine).values():
        said = (f"{row.name}: FYPA {row.fypa_area:.4f} mm2, KiCad "
                f"{row.gerber_area:.4f} mm2, {row.symdiff_pct:.4f} % apart, "
                f"worst edge {row.worst_edge_mm * 1e3:.2f} um at {row.worst_edge_xy}")
        assert row.fypa_area > 1.0 and row.gerber_area > 1.0, said
        assert row.symdiff_pct < T.AREA_PASS_PCT, said
        assert row.worst_edge_mm <= T.EDGE_PASS_MM, said


def test_the_comparison_notices_a_fill_that_is_not_kicads(tmp_path):
    """The example once held a plain rectangle in place of KiCad's own fill:
    0.03 mm out at each rounded corner. That must fail."""
    text = BOARD.read_text(encoding="utf-8")
    square = ('(filled_polygon (layer "B.Cu") (pts (xy 92 92) (xy 128 92) '
              '(xy 128 110) (xy 92 110)))')
    text, n = re.subn(r"\(filled_polygon.*?\n\t\t\)", square, text, flags=re.S)
    assert n == 1
    board = tmp_path / "square.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    row = _compare(board)[32]
    assert row.worst_edge_mm > T.EDGE_PASS_MM
