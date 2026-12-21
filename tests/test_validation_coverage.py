"""The rest of FYPA, one check each (``fypa.validation.coverage``).

Every row of every case must lie within its pass mark. The cases are the
ones ``FYPA.py validate`` prints under "The rest of FYPA"; see the module for
what each reference is and which code path each case goes through.
"""
from __future__ import annotations

import math

import pytest

from fypa.validation import coverage, report


def _assert_rows(rows):
    assert rows, "the case returned no rows"
    for row in rows:
        assert math.isfinite(row.got), row.describe()
        assert row.asserted, row.describe()
        assert row.passed, row.describe()
        # A table cell: a "|" would split the row.
        assert "|" not in row.case, row.case


@pytest.mark.parametrize("case", [
    coverage.ldo_after_buck,
    coverage.negative_output,
    coverage.two_phase_buck,
    coverage.series_chain,
    coverage.freewheel_buck,
    coverage.remote_sense,
    coverage.electrothermal_strip,
    coverage.worst_case,
    coverage.copper_sensitivity,
], ids=lambda fn: fn.__name__)
def test_case_within_its_pass_marks(case):
    _assert_rows(case())


def test_whatif_scaling_on_the_sandbox():
    pytest.importorskip("altium_monkey")
    if coverage._sandbox_path() is None:
        pytest.skip("the Sandbox example design is not present")
    rows = coverage.whatif_scaling()
    assert len(rows) == 4
    _assert_rows(rows)


def test_every_case_is_listed():
    names = {fn.__name__ for fn in coverage.CASES}
    assert names == {
        "ldo_after_buck", "negative_output", "two_phase_buck", "series_chain",
        "freewheel_buck", "remote_sense", "electrothermal_strip",
        "whatif_scaling", "worst_case", "copper_sensitivity"}


def test_solve_settings_are_back_at_their_defaults_afterwards():
    """The loader-path cases change the loader's module constants for a
    solve; they must leave the defaults behind."""
    import fypa.altium_geometry as G
    from fypa.altium import loader as L

    coverage.negative_output()
    default = L.SolveSettings()
    assert G.COPPER_CONDUCTIVITY_S_PER_MM == pytest.approx(
        default.copper_conductivity_s_per_mm)
    assert L.PLATING_THICKNESS_MM == default.plating_thickness_mm


def test_coverage_prints_one_figure_per_row():
    """A single-mesh suite: one FYPA figure, its reference, the error and
    the pass mark, with a circuit identity's mark in ppm."""
    groups = report.collect(((coverage_stub(), None),))
    text = report.markdown(groups)
    assert "| Case | FYPA | Reference | Error | Pass mark |" in text
    assert "| Exact | 5.0000 V | 5.0000 V | +0.200 ppm | 1 ppm |" in text
    assert "| Closed | 1.0050 A | 1.0000 A | +0.50% | 1.0% |" in text


def coverage_stub():
    import types

    from fypa.validation.core import Check

    def case(mesh_size):
        assert mesh_size is None
        return [Check("G", "Exact", 5.000001, 5.0, "V", 1e-6),
                Check("G", "Closed", 1.005, 1.0, "A", 0.01)]
    return types.SimpleNamespace(CASES=(case,))
