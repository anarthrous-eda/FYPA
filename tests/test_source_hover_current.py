"""SOURCE hover current on a rail carrying editor-placed sinks.

Regression for issue #51: after a re-solve, ``apply_editor_directives`` has
appended each editor directive to ``loaded.annotations.directives`` (and so to
``metadata["directives"]``) while the project still holds the same directive in
``editor_directives``. Summing both lists reported twice the rail's true load.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from fypa.altium_viewer import PdnViewer  # noqa: E402

_EDITOR_SCHDOC = "(editor)"


class _HoverViewerStub:
    _rail_sink_load = PdnViewer._rail_sink_load
    _overridden_designators = PdnViewer._overridden_designators
    _rail_load_for_nets = PdnViewer._rail_load_for_nets
    _editor_directive_current = PdnViewer._editor_directive_current
    _source_rail_load_current = PdnViewer._source_rail_load_current
    _directive_current_for_hover = PdnViewer._directive_current_for_hover
    _hover_rail_currents = PdnViewer._hover_rail_currents

    def __init__(self, metadata_directives, editor_directives,
                 rail_to_members=None) -> None:
        self._rail_to_members = rail_to_members or {
            "+12V": ["+12V"], "GND": ["GND"]}
        self.metadata = {"directives": list(metadata_directives)}
        self._project = (
            None if editor_directives is None
            else SimpleNamespace(editor_directives=list(editor_directives))
        )


def _editor(role, **kw):
    spec = {"role": role, "p_net": "+12V", "n_net": "GND", "current": None,
            "voltage": None, "overrides_designator": None,
            "designator": None, "id": role.lower(), "kind": "free",
            "single_net": True, "anchor_xy": None, "layer_id": None}
    spec.update(kw)
    return SimpleNamespace(**spec)


def _solved_sink(designator, amps, schdoc):
    return {
        "role": "SINK",
        "designator": designator,
        "schdoc": schdoc,
        "value": amps,
        "terminals": {
            "P": {"pins": [{"net": "+12V"}]},
            "N": {"pins": [{"net": "GND"}]},
        },
    }


_SOURCE = _editor("SOURCE", voltage=12.0)
_SINKS = [_editor("SINK", current=4.0), _editor("SINK", current=3.0)]


def test_pending_editor_sinks_sum_once():
    """Markers placed but not yet resolved: only the editor list has them."""
    v = _HoverViewerStub([], [_SOURCE] + _SINKS)
    assert v._editor_directive_current(_SOURCE) == pytest.approx(7.0)


def test_resolved_editor_sinks_are_not_double_counted():
    """Issue #51: 4 A + 3 A must read 7 A, not 14 A, after a re-solve."""
    solved = [_solved_sink("EDIT_1", 4.0, _EDITOR_SCHDOC),
              _solved_sink("EDIT_2", 3.0, _EDITOR_SCHDOC)]
    v = _HoverViewerStub(solved, [_SOURCE] + _SINKS)
    assert v._editor_directive_current(_SOURCE) == pytest.approx(7.0)


def test_schematic_sinks_still_counted_alongside_editor_sinks():
    """Dropping the editor-origin copies must not drop real schematic ones."""
    solved = [_solved_sink("U7", 2.0, "power.SchDoc"),
              _solved_sink("EDIT_1", 4.0, _EDITOR_SCHDOC),
              _solved_sink("EDIT_2", 3.0, _EDITOR_SCHDOC)]
    v = _HoverViewerStub(solved, [_SOURCE] + _SINKS)
    assert v._editor_directive_current(_SOURCE) == pytest.approx(9.0)


def test_editor_sinks_kept_when_no_project_holds_them():
    """A solve bundle opened without a project has only the solved list."""
    solved = [_solved_sink("EDIT_1", 4.0, _EDITOR_SCHDOC),
              _solved_sink("EDIT_2", 3.0, _EDITOR_SCHDOC)]
    v = _HoverViewerStub(solved, None)
    assert v._source_rail_load_current(
        {"terminals": {"P": {"pins": [{"net": "+12V"}]}}}
    ) == pytest.approx(7.0)


def test_solved_source_marker_hover_matches_editor_marker_hover():
    """Both hover entry points report the same KCL figure."""
    solved = [_solved_sink("EDIT_1", 4.0, _EDITOR_SCHDOC),
              _solved_sink("EDIT_2", 3.0, _EDITOR_SCHDOC)]
    v = _HoverViewerStub(solved, [_SOURCE] + _SINKS)
    marker = {
        "role": "SOURCE",
        "designator": "EDIT_0",
        "schdoc": _EDITOR_SCHDOC,
        "terminals": {"P": {"pins": [{"net": "+12V"}]},
                      "N": {"pins": [{"net": "GND"}]}},
    }
    assert (v._directive_current_for_hover(marker)
            == v._editor_directive_current(_SOURCE)
            == pytest.approx(7.0))


_RAILS = {"+12V": ["+12V"], "+3V3": ["+3V3"], "+5V": ["+5V"], "GND": ["GND"]}


def _term(*nets):
    return {"pins": [{"net": n} for n in nets]}


def _regulator(designator, in_net, out_net, gain, iq=0.0, schdoc="power.SchDoc"):
    return {
        "role": "REGULATOR", "designator": designator, "schdoc": schdoc,
        "value": 3.3, "gain": gain, "quiescent_current": iq,
        "terminals": {"IN_P": _term(in_net), "IN_N": _term("GND"),
                      "OUT_P": _term(out_net), "OUT_N": _term("GND")},
    }


def _sink_on(designator, net, amps):
    return {"role": "SINK", "designator": designator, "schdoc": "power.SchDoc",
            "value": amps, "terminals": {"P": _term(net), "N": _term("GND")}}


_SOLVED_SOURCE = {"role": "SOURCE", "designator": "J1", "schdoc": "power.SchDoc",
                  "value": 12.0,
                  "terminals": {"P": _term("+12V"), "N": _term("GND")}}


def test_source_hover_counts_downstream_regulators():
    """12 V feeds a sink (1 A) and a regulator (gain 0.3, Iq 10 mA) whose
    3.3 V rail draws 2 A: 1 + 0.3 * 2 + 0.01 = 1.61 A, as Topology shows."""
    solved = [_SOLVED_SOURCE, _sink_on("U1", "+12V", 1.0),
              _regulator("U2", "+12V", "+3V3", 0.3, iq=0.01),
              _sink_on("U3", "+3V3", 2.0)]
    v = _HoverViewerStub(solved, None, _RAILS)
    assert v._directive_current_for_hover(_SOLVED_SOURCE) == pytest.approx(1.61)


def test_source_hover_ignores_sinks_on_other_rails_sharing_its_return():
    """A two-net sink on +5V returns on GND, as the 12 V source does; it is
    not a load on +12V."""
    solved = [_SOLVED_SOURCE, _sink_on("U1", "+12V", 1.0),
              _sink_on("U9", "+5V", 4.0)]
    v = _HoverViewerStub(solved, None, _RAILS)
    assert v._directive_current_for_hover(_SOLVED_SOURCE) == pytest.approx(1.0)


def test_pending_editor_ldo_counts_its_output_load():
    """An editor LDO not yet resolved still passes its load upstream."""
    ldo = _editor("REGULATOR", designator="U5", kind="component",
                  voltage=3.3, p_net="+3V3", in_p_net="+12V", in_n_net="GND",
                  regulator_type="LDO", efficiency=None, smps_topology=None)
    solved = [_SOLVED_SOURCE, _sink_on("U3", "+3V3", 2.0)]
    v = _HoverViewerStub(solved, [ldo], _RAILS)
    assert v._directive_current_for_hover(_SOLVED_SOURCE) == pytest.approx(2.0)


def test_pending_editor_smps_gain_follows_the_resolve():
    """Buck 12 V -> 3.3 V at 90 %: gain 3.3 / (12 * 0.9), as
    _append_editor_regulators derives it."""
    buck = _editor("REGULATOR", designator="U5", kind="component",
                   voltage=3.3, p_net="+3V3", in_p_net="+12V", in_n_net="GND",
                   regulator_type="SMPS", efficiency=0.9, smps_topology="BUCK")
    solved = [_SOLVED_SOURCE, _sink_on("U3", "+3V3", 2.0)]
    v = _HoverViewerStub(solved, [buck], _RAILS)
    assert v._directive_current_for_hover(_SOLVED_SOURCE) == pytest.approx(
        2.0 * 3.3 / (12.0 * 0.9))
