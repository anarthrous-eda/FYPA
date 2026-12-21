"""A SERIES diode through the loader: conducting, solved as open, and what
the user is told. The figures are the ones the user guide gives
(docs/user-guide/03-series-elements.md, 3.5 Diodes).

The boards are the validation suite's 2 mm strips, built in memory.
"""
from __future__ import annotations

import pytest

coverage = pytest.importorskip("fypa.validation.coverage")

OPEN_NOTE = "Diode D2 is reverse-biased: solved as open (no current through it)"
VF, R_SLOPE = 0.45, 0.05


def _diode(anode: str, cathode: str) -> dict:
    return {"PDN_ROLE": "SERIES", "PDN_R": f"{R_SLOPE:g}", "PDN_VF": f"{VF:g}",
            "PDN_P_NET": anode, "PDN_N_NET": cathode}


def _diode_or(v_a: float = 5.0, v_b: float = 3.3, amps: float = 1.0):
    """Two supplies, each through a diode onto VC, and one load on VC."""
    C = coverage
    nets = ["GND", "VA", "VB", "VC"]
    parts = [
        C._Part("J1", C._src("VA", v_a), {"1": ("VA", 2.0), "2": ("GND", 2.0)}),
        C._Part("J2", C._src("VB", v_b), {"1": ("VB", 2.0), "2": ("GND", 10.0)}),
        C._Part("D1", _diode("VA", "VC"), {"1": ("VA", 38.0), "2": ("VC", 2.0)}),
        C._Part("D2", _diode("VB", "VC"), {"1": ("VB", 38.0), "2": ("VC", 10.0)}),
        C._Part("U4", C._sink("VC", amps), {"1": ("VC", 38.0), "2": ("GND", 38.0)}),
    ]
    return C._solve_board(nets, parts)


def test_diode_or_the_lower_supply_is_solved_as_open():
    """5 V and 3.3 V each through a diode onto one rail with a 1 A load: the
    5 V diode carries the load at Vf + I R, the 3.3 V diode has less than its
    forward drop across it and is solved as open, with a warning."""
    from fypa.rail_groups import compute_rail_groups

    run = _diode_or()
    assert run.adaptive["converged"] and run.adaptive["diodes_open"] == ["D2"]
    assert run.across("VA", 38.0, "VC", 2.0) == pytest.approx(VF + 1.0 * R_SLOPE,
                                                               rel=1e-6)
    assert run.across("VB", 38.0, "VC", 10.0) < VF
    # Open is 1 megohm: the idle supply carries microamps.
    assert abs(run.amps("VB", 20.0)) < 1e-5
    assert run.amps("VA", 20.0) == pytest.approx(1.0, rel=1e-5)

    metadata = run.metadata()
    assert OPEN_NOTE in metadata["annotation_warnings"]
    by_part = {d["designator"]: d for d in metadata["directives"]}
    assert by_part["D2"]["is_open"] and by_part["D2"]["value_str"] == "open (reverse-biased)"
    assert not by_part["D1"]["is_open"]
    # The open diode no longer joins its two nets into one rail.
    _names, rails = compute_rail_groups(metadata)
    assert sorted(rails["VA"]) == ["VA", "VC"] and rails["VB"] == ["VB"]


def test_the_diode_with_the_higher_supply_conducts_whichever_it_is():
    run = _diode_or(v_a=5.0, v_b=6.0)
    assert run.adaptive["diodes_open"] == ["D1"]
    assert run.across("VB", 38.0, "VC", 10.0) == pytest.approx(VF + R_SLOPE, rel=1e-6)


@pytest.mark.filterwarnings("ignore::pdnsolver.solver.SolverWarning")
def test_a_load_behind_a_diode_fitted_backwards_reads_a_megavolt_low():
    """The limit the guide warns of: the load is a fixed current, the open
    diode 1 megohm, so its rail sits a megavolt below the supply per amp."""
    C = coverage
    run = C._solve_board(["GND", "VA", "VC"], [
        C._Part("J1", C._src("VA", 5.0), {"1": ("VA", 2.0), "2": ("GND", 2.0)}),
        C._Part("D1", _diode("VC", "VA"), {"1": ("VA", 38.0), "2": ("VC", 2.0)}),
        C._Part("U4", C._sink("VC", 1.0), {"1": ("VC", 38.0), "2": ("GND", 38.0)}),
    ])
    assert run.adaptive["diodes_open"] == ["D1"]
    assert run.across("VC", 38.0, "GND", 38.0) == pytest.approx(-1.0e6, rel=0.01)
