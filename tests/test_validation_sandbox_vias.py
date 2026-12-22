"""Via current end to end on the Sandbox example design.

The code-built cases in ``tests/test_validation_via_current.py`` check how
current divides between vias. This checks the whole pipeline on a real
Altium board, through the function the Vias table and the report read
(``compute_via_rows``).

``P1V_VIA`` runs Top - Bottom - Top through two vias in series, and the
first via of ``P1V_VIAS`` (at 207, 19) carries all of that rail's load: a via
that is the only path for a 1 A load must be shown carrying 1 A. The second
via of ``P1V_VIAS`` shares its current with other copper, so it has no hand
figure; it is only required to lie between zero and the load current.

Three structures in the strip along the board's top edge
(``tools/sandbox_validation_structures.py``) repeat code-built cases of
``fypa/validation/via_current.py`` on the Altium board, each fed on Top and
collected on Bottom by a part placed on the bottom side:

    P1V_VIA_RING    six equal vias on a ring: one sixth each, by symmetry
    P1V_VIA_PAIR    a 0.2 mm and a 0.5 mm via in parallel between two discs
                    fed and collected at the rim: the disc's Green's function
                    (``_unequal_reference``)
    P1V_VIA_LADDER  eight vias joining two overlapping strips fed at
                    opposite ends: a resistor network (``_ladder_reference``)

The references share no code with the solver. Two of their inputs are
FYPA's own model, not measured: each via's barrel resistance (the hop
resistance the solve used, from its plating and the stackup) and the
layers' sheet resistance (FYPA's conductivity over the stackup's copper
thickness). The symmetry case needs neither.
"""
from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PRJPCB = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PrjPcb"
LOAD_CURRENT_A = 1.0


@pytest.fixture(scope="module")
def solved(tmp_path_factory):
    """``(via rows, metadata)`` of the Sandbox solved at the default settings."""
    pytest.importorskip("altium_monkey")
    if not PRJPCB.exists():
        pytest.skip(f"example design not present: {PRJPCB}")
    from fypa.cli import _load_solution_pickle, main
    from fypa.solution_sampling import SolutionSampler, compute_via_rows

    out = tmp_path_factory.mktemp("vias") / "sandbox.pkl"
    assert main(["solve", str(PRJPCB), str(out)]) == 0
    solution, metadata = _load_solution_pickle(out)
    assert metadata is not None
    return compute_via_rows(SolutionSampler(solution, metadata)), metadata


@pytest.fixture(scope="module")
def via_rows(solved):
    return solved[0]


def _on(rows, net):
    return sorted((r for r in rows if r["net"] == net),
                  key=lambda r: (r["x_mm"], r["y_mm"]))


def _barrel_ohm(metadata, row) -> float:
    """The hop resistance the solve gave this via (FYPA's barrel model)."""
    for via in metadata["vias"]:
        if (via["net"] == row["net"] and abs(via["x_mm"] - row["x_mm"]) < 1e-6
                and abs(via["y_mm"] - row["y_mm"]) < 1e-6):
            return sum(float(s["resistance_ohm"]) for s in via["segments"])
    raise AssertionError(f"no via at {row['x_mm']}, {row['y_mm']}")


def _sheet_ohm(metadata, layer_id: int) -> float:
    """Sheet resistance of a layer as the solve has it: FYPA's conductivity
    over the stackup's copper thickness."""
    from fypa.validation.core import SIGMA_S_PER_MM

    (row,) = [r for r in metadata["stackup"] if r["layer_id"] == layer_id]
    return 1.0 / (SIGMA_S_PER_MM * float(row["copper_thickness_mm"]))


def test_series_vias_carry_the_whole_load(via_rows):
    rows = _on(via_rows, "P1V_VIA")
    assert len(rows) == 2
    for row in rows:
        assert row["current"] == pytest.approx(LOAD_CURRENT_A, rel=1e-4)


def test_the_only_via_on_a_path_carries_the_whole_load(via_rows):
    rows = _on(via_rows, "P1V_VIAS")
    first = min(rows, key=lambda r: abs(r["x_mm"] - 207.0) + abs(r["y_mm"] - 19.0))
    assert first["current"] == pytest.approx(LOAD_CURRENT_A, rel=1e-4)
    for row in rows:
        assert 0.0 < row["current"] <= LOAD_CURRENT_A * (1 + 1e-4)


def test_ring_of_six_vias_shares_the_load_equally(via_rows):
    """Within 0.06 % of one sixth each at the default mesh."""
    from fypa.validation.core import TOL_VIA

    rows = _on(via_rows, "P1V_VIA_RING")
    assert len(rows) == 6
    for row in rows:
        assert row["layer_span"].startswith("Top")
        assert row["current"] == pytest.approx(LOAD_CURRENT_A / 6, rel=TOL_VIA)
    assert sum(r["current"] for r in rows) == pytest.approx(LOAD_CURRENT_A, rel=1e-3)


def test_unequal_vias_in_parallel(solved):
    """0.2 mm via -0.11 %, 0.5 mm via +0.06 % at the default mesh. The
    barrels alone would give 0.27 / 0.73 A; with the spreading into each
    hole the split is 0.355 / 0.645 A."""
    from fypa.validation.core import TOL_VIA
    from fypa.validation.via_current import _unequal_reference

    rows, metadata = solved
    small, large = _on(rows, "P1V_VIA_PAIR")
    assert small["hole_diameter_mm"] == pytest.approx(0.2, abs=1e-3)
    assert large["hole_diameter_mm"] == pytest.approx(0.5, abs=1e-3)
    # The discs are centred at (65, 145); the ring pads begin at r = 10 mm.
    ref = _unequal_reference(
        ((small["x_mm"] - 65.0, small["y_mm"] - 145.0),
         (large["x_mm"] - 65.0, large["y_mm"] - 145.0)),
        (0.2, 0.5), 10.0, [_barrel_ohm(metadata, small), _barrel_ohm(metadata, large)],
        _sheet_ohm(metadata, 1), _sheet_ohm(metadata, 32), LOAD_CURRENT_A)
    assert small["current"] == pytest.approx(ref[0], rel=TOL_VIA)
    assert large["current"] == pytest.approx(ref[1], rel=TOL_VIA)
    assert small["current"] + large["current"] == pytest.approx(LOAD_CURRENT_A, rel=1e-3)


def test_ladder_of_eight_vias(solved):
    """Within 0.23 % of the network at the default mesh: 0.43 A in each end
    via, 1.4 mA in each of the middle two. A via under 2 % of the rail is
    judged against the rail current, as the code-built ladder is."""
    from fypa.validation.core import TOL_VIA
    from fypa.validation.via_current import _ladder_reference

    rows, metadata = solved
    rows = _on(rows, "P1V_VIA_LADDER")
    assert len(rows) == 8
    ref = _ladder_reference(8, 2.5, 1.0, 0.3, _barrel_ohm(metadata, rows[0]),
                            _sheet_ohm(metadata, 1), _sheet_ohm(metadata, 32))
    for row, want in zip(rows, ref):
        if want < 0.02 * LOAD_CURRENT_A:
            assert row["current"] == pytest.approx(want, abs=0.002 * LOAD_CURRENT_A)
        else:
            assert row["current"] == pytest.approx(want, rel=TOL_VIA)
    assert sum(r["current"] for r in rows) == pytest.approx(LOAD_CURRENT_A, rel=1e-3)


def test_planes_keep_out_of_the_via_strip():
    """The board grew from 130 to 160 mm along its top edge. Both internal
    planes end where they did, at the old edge less the 20 mil pullback: a
    split line runs along the old edge and the planes' split planes cover
    the old area only, so the strip is no plane's copper."""
    pytest.importorskip("altium_monkey")
    from fypa import altium_geometry as G
    from fypa.altium.loader import load_project

    ex = load_project(PRJPCB).extracted
    xs = [p.x for p in ex.board_outline]
    ys = [p.y for p in ex.board_outline]
    assert (max(xs) - min(xs), max(ys) - min(ys)) == pytest.approx((240.0, 160.0), abs=1e-3)
    G.clear_net_layer_bucket_cache()
    shapes = G.build_net_layer_shapes(ex, ex.enabled_copper_layer_ids(), include_vias=True)
    names = [n.name for n in ex.nets]
    planes = {(lid, names[n]): g for (lid, n), g in shapes.items() if lid in (39, 40)}
    assert set(planes) == {(39, "P1V_PLANE_TEST"), (40, "GND")}
    for sheet in planes.values():
        assert sheet.bounds == pytest.approx((0.508, 0.508, 239.492, 129.492), abs=1e-6)
