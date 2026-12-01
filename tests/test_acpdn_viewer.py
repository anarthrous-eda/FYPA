"""AC analysis through the viewer: a synthetic 4-layer board with a plane
pair, a regulator, two loads and several decoupling capacitors, run at all
three levels, with the Impedance tab's views, cases, the Capacitor Models
tab, the product mode and persistence."""
from __future__ import annotations

import dataclasses
import math
import os
import types

import numpy as np
import pytest

pytest.importorskip("PySide6")
pytest.importorskip("matplotlib")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import matplotlib  # noqa: E402

matplotlib.use("qtagg")

from PySide6.QtWidgets import QApplication, QMainWindow, QTabWidget  # noqa: E402

import fypa.altium_viewer as av  # noqa: E402
from fypa.altium.extract import Pt2D  # noqa: E402
from fypa.project_file import ProjectFile  # noqa: E402
from tests.test_caploop_identify import GND, PWR, RAILS, _comp, _pad, \
    _proj, _via  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


# Caps along the board, a regulator at the left, loads U5 and U9.
_CAPS = [("C1", -12.0, 0.0, "100nF", "0402"), ("C2", 2.0, 6.0, "100nF",
                                                "0402"),
         ("C3", 8.0, -6.0, "1uF", "0603"), ("C4", 14.0, 4.0, "10uF", "0805")]


def _board():
    pads, vias, comps = [], [], []
    for i, (des, x, y, val, fp) in enumerate(_CAPS):
        comps.append(dataclasses.replace(
            _comp(des, x=x, y=y, params={"Value": val}), footprint=fp))
        pads += [_pad(x - 0.5, y, PWR, comp=i), _pad(x + 0.5, y, GND, comp=i)]
        vias += [_via(x - 0.9, y, PWR), _via(x + 0.9, y, GND)]
    k = len(comps)
    # Device pads (matched to the directive pins by position) and their vias.
    for j, (x, y) in enumerate(((5.0, 0.0), (-15.0, -8.0), (15.0, -8.0))):
        pads += [_pad(x, y, PWR, comp=k + j, designator="P"),
                 _pad(x + 0.8, y, GND, comp=k + j, designator="N")]
        vias += [_via(x, y + 0.7, PWR), _via(x + 0.8, y + 0.7, GND)]
    outline = (Pt2D(-20.0, -15.0), Pt2D(20.0, -15.0), Pt2D(20.0, 15.0),
               Pt2D(-20.0, 15.0))
    return _proj(pcb_components=tuple(comps), pads=tuple(pads),
                 vias=tuple(vias), board_outline=outline)


def _directives():
    def term(net, x, y, pad):
        return {"pins": [{"pad": pad, "layer_id": 1, "net": net,
                          "x_mm": x, "y_mm": y}], "requested_net": net}
    return [
        {"role": "REGULATOR", "label": "VR1", "value": 3.3,
         "regulator_type": "SMPS",
         "terminals": {"OUT_P": term("+3V3", -15.0, -8.0, "P"),
                       "OUT_N": term("GND", -14.2, -8.0, "N"),
                       "IN_P": {"pins": []}, "IN_N": {"pins": []}}},
        {"role": "SINK", "label": "U5", "value": 2.0,
         "terminals": {"P": term("+3V3", 5.0, 0.0, "P"),
                       "N": term("GND", 5.8, 0.0, "N")}},
        {"role": "SINK", "label": "U9", "value": 0.5,
         "terminals": {"P": term("+3V3", 15.0, -8.0, "P"),
                       "N": term("GND", 15.8, -8.0, "N")}},
    ]


class _Viewer(av.PdnViewer):
    def __init__(self):
        QMainWindow.__init__(self)
        self.tabs = QTabWidget()
        self._rails = ["+3V3", "GND"]
        self._rail_to_members = RAILS
        self._project = ProjectFile()
        self._caploop_settings_obj = None
        self._caploop_package_lib = None
        self._caps_rows_cache = None
        self._caps_identity_cache = None
        self._caps_shapes_cache = None
        self._caps_table_populated = True
        self._caps_tab_index = -1
        self._impedance_populated = True
        self._imp_plane_cache = {}
        self._display_dirty = False
        self._loaded_project = types.SimpleNamespace(extracted=_board())
        self.metadata = {"directives": _directives()}

    def _render(self):
        pass


@pytest.fixture
def viewer(qapp):
    v = _Viewer()
    v._caps_tab_index = v.tabs.addTab(v._build_capacitors_tab(), "Capacitors")
    v._populate_caps_table()
    v._impedance_tab_index = v.tabs.addTab(v._build_impedance_tab(),
                                           "Impedance")
    v._capmodels_tab_index = v.tabs.addTab(v._build_capmodels_tab(),
                                           "Cap Models")
    rails = v._impedance_rails()
    v.imp_rail_combo.addItems(rails)
    v._load_impedance_rail_config(rails[0])
    v._replot_impedance()
    return v


def _run(v, level):
    """Run the distributed level synchronously (the worker's body)."""
    from fypa.acpdn.rail import analyse
    rail = v.imp_rail_combo.currentText()
    r = v._imp_rail_ac(rail)
    r.level = level
    v.imp_level_combo.setCurrentIndex(v.imp_level_combo.findData(level))
    v._imp_run_level = level
    res = analyse(v._imp_inputs_builder(rail, None)(), r, None,
                  v._ac_cavity_cache(), with_effect=True)
    v._on_imp_run_done(res, {})
    return res


def test_rows_carry_models_and_ratings(viewer):
    rows = viewer._caps_rows_cache
    assert {r["designator"] for r in rows} == {"C1", "C2", "C3", "C4"}
    c3 = next(r for r in rows if r["designator"] == "C3")
    assert c3["cap_type"] == "mlcc" and c3["lib_package"] == "0603"
    assert c3["esr_ohm"] == pytest.approx(0.017)        # Intel 0603 at 1 µF
    assert c3["model_origin"] == "library"
    assert all(r["rating"] for r in rows)


def test_default_probes_and_vrm_preset(viewer):
    r = viewer._imp_rail_ac("+3V3")
    assert [p.name for p in r.probes] == ["U5", "U9"]   # by current
    assert r.vrm.assumed and r.vrm.preset == "smps" and r.vrm.label == "VR1"
    assert r.probes[0].target.z_ohm == pytest.approx(3.3 * 0.05 / 1.0)


def test_quasi_static_gives_position_dependent_curves(viewer):
    res = _run(viewer, "quasi")
    assert res.level == "quasi" and res.cavity is not None
    assert [cv.probe.name for cv in res.curves] == ["U5", "U9"]
    f = res.freqs_hz
    i = int(np.argmin(abs(f - 30e6)))
    z5, z9 = abs(res.curves[0].z[i]), abs(res.curves[1].z[i])
    assert z5 > 0 and z9 > 0 and not math.isclose(z5, z9, rel_tol=1e-3)
    assert set(res.loop_l) == {"C1", "C2", "C3", "C4"}
    # The capacitor nearest U5 has the smallest loop to it.
    assert min(res.loop_l, key=res.loop_l.get) == "C2"
    assert res.effect and res.transfer.shape[1:] == (2, 2)


def test_quasi_adds_plane_resistance_at_low_frequency(viewer):
    """At 1 kHz both levels sit on the regulator's resistance; the plane
    model adds the planes' own spreading resistance from the regulator to
    the probe (two 35 µm sheets ≈ 1 mΩ per square), which the lumped
    model cannot see."""
    res = _run(viewer, "quasi")
    lumped = viewer._imp_lumped_result("+3V3")
    z_q = abs(res.curves[0].z[0])
    z_l = abs(lumped.curves[0].z[0])
    assert z_l == pytest.approx(1e-3, rel=0.05)
    assert z_l < z_q < z_l + 5e-3
    assert res.curves[0].z[0].real == pytest.approx(z_q, rel=0.05)


def test_plane_solve_finds_resonances_and_draws_every_view(viewer):
    res = _run(viewer, "plane")
    assert res.level == "plane" and res.modes
    f1 = res.modes[0][0]
    # First mode of a 40 mm long cavity in FR-4 is about 1.8 GHz; the sweep
    # stops at 1 GHz, so it is reported but beyond the plot.
    assert 1.0e9 < f1 < 2.5e9
    for i in range(viewer.imp_views.count()):
        viewer.imp_views.setCurrentIndex(i)
        viewer._redraw_imp_secondary()
    assert viewer.imp_modes_table.rowCount() >= 1
    assert viewer.imp_caps_table.rowCount() == 4
    assert "droop" in viewer.imp_noise_label.text()
    labels = [ln.get_label() for ln in viewer._imp_axes.lines]
    assert any("U5" in str(lab) for lab in labels)
    assert "plane solve" in viewer._imp_axes.get_title()


def test_map_field_and_mode_shape(viewer):
    from fypa.acpdn.rail import map_field
    res = _run(viewer, "plane")
    v = map_field(res, res.curves[0].probe.id, 50e6)
    assert v is not None and np.isfinite(v).sum() > 100
    viewer._redraw_imp_map(mode_index=0)


def test_cases_replay_without_rebuilding_the_cavity(viewer):
    from fypa.acpdn.rail import analyse
    from fypa.acpdn.setup import Case
    res = _run(viewer, "quasi")
    cache = viewer._ac_cavity_cache()
    n_before = len(cache._entries)
    setup = viewer._ac_setup()
    case = Case(name="No C2", disabled=["C2"])
    setup.cases.append(case)
    r = viewer._imp_rail_ac("+3V3")
    other = analyse(viewer._imp_inputs_builder("+3V3", case)(), r, case,
                    cache)
    assert len(cache._entries) == n_before
    assert other.cavity is res.cavity
    i = int(np.argmin(abs(res.freqs_hz - 50e6)))
    assert abs(other.curves[0].z[i]) > abs(res.curves[0].z[i])


def test_virtual_cap_adds_a_port_in_its_case(viewer):
    from fypa.acpdn.rail import analyse
    from fypa.acpdn.setup import Case, VirtualCap
    setup = viewer._ac_setup()
    v = VirtualCap(name="V1", rail="+3V3", x_mm=5.5, y_mm=1.5,
                   capacitance_f=100e-9)
    setup.virtual_caps.append(v)
    case = Case(name="Add V1", virtual=[v.id])
    setup.cases.append(case)
    r = viewer._imp_rail_ac("+3V3")
    r.level = "quasi"
    base = analyse(viewer._imp_inputs_builder("+3V3", None)(), r, None,
                   viewer._ac_cavity_cache())
    plus = analyse(viewer._imp_inputs_builder("+3V3", case)(), r, case,
                   viewer._ac_cavity_cache())
    assert plus.n_caps == base.n_caps + 1
    i = int(np.argmin(abs(base.freqs_hz - 20e6)))
    assert abs(plus.curves[0].z[i]) < abs(base.curves[0].z[i])


def test_group_model_reaches_every_member(viewer):
    from fypa.acpdn.library import ModelChoice
    rows = viewer._caps_rows_cache
    key = next(r["group_key"] for r in rows if r["designator"] == "C1")
    grp = viewer._capm_group_model(key)
    grp.models.append(ModelChoice("Low-ESL", 0.1e-9, 0.01, cost=0.02))
    grp.active = 0
    viewer._capm_commit()
    rows = viewer._caps_rows_cache
    members = [r for r in rows if r["group_key"] == key]
    assert {r["designator"] for r in members} == {"C1", "C2"}
    assert all(r["esl_h"] == pytest.approx(0.1e-9) for r in members)
    assert all(r["model_origin"] == "group" for r in members)
    assert all(r["cost"] == 0.02 for r in members)
    # Persisted in the project.
    assert viewer._project.ac_setup["groups"][key]["models"][0]["name"] \
        == "Low-ESL"


def test_assumed_vrm_band_is_not_judged(viewer):
    res = _run(viewer, "quasi")
    assert res.check_from_hz == pytest.approx(100e3)
    assert res.curves[0].verdict.checked_from_hz == pytest.approx(100e3)
    viewer.imp_vrm_r_edit.setText("2")
    viewer._on_impedance_apply()
    r = viewer._imp_rail_ac("+3V3")
    assert not r.vrm.assumed and r.vrm.r_ohm == pytest.approx(2e-3)


def test_exports_from_a_run(viewer):
    from fypa.acpdn import exports
    res = _run(viewer, "quasi")
    text, ext = exports.touchstone_z(res)
    assert ext == ".s2p"
    assert len([ln for ln in text.splitlines() if ln[:1].isdigit()]) == \
        res.freqs_hz.size
    assert exports.curves_csv(res).count("\n") == res.freqs_hz.size + 1


def test_touchstone_export_writes_the_port_map(viewer, tmp_path, monkeypatch):
    """Export > Touchstone writes the .ports.json beside the .sNp, so the
    file can be used by another tool with no port setup."""
    import json

    import fypa.viewer.tabs.impedance_views as iv
    _run(viewer, "quasi")
    target = tmp_path / "rail.s2p"
    monkeypatch.setattr(iv.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(target), "")))
    viewer._imp_export("touchstone")
    assert target.is_file()
    doc = json.loads((tmp_path / "rail.ports.json").read_text(encoding="utf-8"))
    assert [p["designator"] for p in doc["ports"]] == ["U5", "U9"]
    assert "! Port[1] = U5" in target.read_text(encoding="utf-8")


def test_product_mode_hides_the_ac_tabs(viewer, monkeypatch):
    from fypa.viewer import product_mode as pm
    monkeypatch.setattr(pm, "store_mode", lambda m: None)
    viewer._product_mode_value = "dc"
    assert not viewer._tab_visible_in_mode("_impedance_tab_index")
    assert not viewer._tab_visible_in_mode("_caps_tab_index")
    assert viewer._tab_visible_in_mode("_nodes_tab_index")
    viewer._product_mode_value = "ac"
    assert viewer._tab_visible_in_mode("_capmodels_tab_index")


def test_ac_setup_survives_save_and_reload(viewer, tmp_path):
    _run(viewer, "quasi")
    r = viewer._imp_rail_ac("+3V3")
    r.probes[1].enabled = False
    viewer._ac_setup_changed()
    path = tmp_path / "p.fypa"
    viewer._project.save(path)
    back = ProjectFile.load(path)
    from fypa.acpdn.setup import AcSetup
    s = AcSetup.from_dict(back.ac_setup)
    assert s.rail("+3V3").level == "quasi"
    assert [p.enabled for p in s.rail("+3V3").probes] == [True, False]


def test_cap_without_its_own_via_is_attached_at_its_pads(qapp):
    """A regulator's output caps often reach the plane only through a
    surface pour. They must stay in the plane model, not drop out."""
    board = _board()
    # C4's rail-side via removed: its PWR pad has no via of its own.
    vias = tuple(v for v in board.vias
                 if not (abs(v.center.x - 13.1) < 1e-6
                         and abs(v.center.y - 4.0) < 1e-6))
    v = _Viewer()
    v._loaded_project = types.SimpleNamespace(
        extracted=dataclasses.replace(board, vias=vias))
    v._caps_tab_index = v.tabs.addTab(v._build_capacitors_tab(), "Capacitors")
    v._populate_caps_table()
    v._impedance_tab_index = v.tabs.addTab(v._build_impedance_tab(),
                                           "Impedance")
    v.imp_rail_combo.addItems(v._impedance_rails())
    inp = v._imp_inputs_builder("+3V3", None)()
    c4 = next(c for c in inp.caps if c.designator == "C4")
    assert c4.pad_attached and c4.port_xys and c4.l_mount_h ==         pytest.approx(1e-9)
    res = _run(v, "quasi")
    assert any(b.name == "C4" for b in res.branches)
    assert any("no via of their own" in n for n in res.notes)


def test_regulator_input_is_a_default_probe(qapp):
    """A rail feeding a regulator, with no SINK of its own, still gets a
    probe: the regulator's input."""
    from fypa.acpdn.inputs import default_probes
    from fypa.acpdn.setup import RailAc
    directives = [
        {"role": "REGULATOR", "label": "U6", "value": 1.0,
         "terminals": {"OUT_P": {"pins": [{"net": "+1V"}]},
                       "IN_P": {"pins": [{"net": "+12V", "pad": "1",
                                          "x_mm": 0, "y_mm": 0}]},
                       "IN_N": {"pins": [{"net": "GND", "pad": "2",
                                          "x_mm": 1, "y_mm": 0}]}}}]
    probes = default_probes("+12V", RailAc(rail="+12V"), directives,
                            {"+12V"}, 12.0)
    assert [(p.name, p.terminal) for p in probes] == [("U6 input", "IN")]


def test_probe_on_another_island_from_the_regulator_is_flagged(viewer):
    from fypa.acpdn.cavity import Physics, PortSpec, build_cavity
    import shapely.geometry as g
    two = g.MultiPolygon([g.box(0, 0, 20, 20), g.box(30, 0, 50, 20)])
    m = build_cavity(two, Physics(h_mm=0.1),
                     [PortSpec("vrm", ((5.0, 5.0),), 0.3, "vrm"),
                      PortSpec("probe:x", ((40.0, 5.0),), 0.3, "probe")],
                     level="quasi")
    assert m.port_island[m.alias["vrm"]] != m.port_island[m.alias["probe:x"]]


def test_rows_are_derated_and_the_switch_turns_it_off(viewer):
    c1 = next(r for r in viewer._caps_rows_cache if r["designator"] == "C1")
    # 0402 X7R (assumed) at 3.3 V on an assumed 6.3 V part: some loss.
    assert c1["capacitance_eff_f"] < c1["capacitance_f"]
    assert c1["derating"].dc_source == "estimate"
    assert c1["df"] > 0
    viewer.imp_derate_check.setChecked(False)
    viewer.imp_freq_esr_check.setChecked(False)
    c1 = next(r for r in viewer._caps_rows_cache if r["designator"] == "C1")
    assert c1["capacitance_eff_f"] == c1["capacitance_f"] and c1["df"] == 0
    assert viewer._project.ac_setup["derating"] is False


def test_imported_model_reaches_the_analysis(viewer):
    from fypa.acpdn.library import ModelChoice
    f = np.logspace(3, 9, 61)
    w = 2 * np.pi * f
    z = 0.005 + 1j * (w * 0.2e-9 - 1 / (w * 47e-6))      # a big, low-ESL part
    key = next(r["group_key"] for r in viewer._caps_rows_cache
               if r["designator"] == "C1")
    grp = viewer._capm_group_model(key)
    grp.models.append(ModelChoice("Vendor", 0.2e-9, 0.005, table_f=list(f),
                                  table_re=list(z.real),
                                  table_im=list(z.imag)))
    grp.active = 0
    viewer._capm_commit()
    row = next(r for r in viewer._caps_rows_cache if r["designator"] == "C1")
    assert row["model_table"] is not None and row["df"] == 0
    res = _run(viewer, "quasi")
    i = int(np.argmin(abs(res.freqs_hz - 3e5)))
    lumped_before = viewer._imp_lumped_result("+3V3")
    assert abs(res.curves[0].z[i]) < 0.05
    assert lumped_before.curves


def test_tolerance_envelope_is_drawn(viewer):
    viewer.imp_tol_check.setChecked(True)
    res = _run(viewer, "quasi")
    assert res.tolerance is not None
    labels = [c.get_label() for c in viewer._imp_axes.collections]
    assert any("tolerance" in str(lab) for lab in labels)


def test_optimiser_produces_a_case_that_still_passes(viewer, monkeypatch):
    from fypa.acpdn import optimise as _opt
    from fypa.acpdn.rail import analyse
    # A target the design meets with room to spare, so parts can go.
    for p in viewer._imp_rail_ac("+3V3").probes:
        p.target.derived = False
        p.target.z_ohm = 1.0
        p.target.f_cutoff_hz = 30e6
    res = _run(viewer, "quasi")
    rows = {r["designator"]: r for r in viewer._caps_rows_cache}
    setup = viewer._ac_setup()
    prob = _opt.build_problem(res, rows, setup, locked={"C2"})
    assert prob is not None and len(prob.caps) == 4
    out = _opt.optimise(prob, _opt.OptSettings(iterations=20))
    assert out.feasible and "C2" not in out.removed
    assert out.removed
    shown: list[str] = []
    monkeypatch.setattr(av.QMessageBox, "information",
                        lambda *a, **k: shown.append(a[2]))
    monkeypatch.setattr(viewer, "_on_imp_run", lambda: None)
    viewer._imp_optimise_done(out, res)
    case = setup.case(setup.active_case)
    if out.removed:
        assert case is not None and set(case.disabled) == set(out.removed)
        r = viewer._imp_rail_ac("+3V3")
        again = analyse(viewer._imp_inputs_builder("+3V3", case)(), r, case,
                        viewer._ac_cavity_cache())
        assert all(cv.verdict.passes for cv in again.curves
                   if cv.verdict.has_target)
    assert shown


def test_optimiser_derates_a_candidate_for_its_own_value(viewer):
    # A 10x candidate in the same case loses more to DC bias than the
    # part it would replace, so it must not inherit that part's factor.
    from fypa.acpdn import optimise as _opt
    from fypa.acpdn.library import ModelChoice
    rows = {r["designator"]: r for r in viewer._caps_rows_cache}
    c1 = rows["C1"]
    assert c1["derating"].dc_source == "estimate"
    grp = viewer._capm_group_model(c1["group_key"])
    big = c1["capacitance_f"] * 10
    grp.models.append(ModelChoice("Bigger", 0.3e-9, 0.01,
                                  capacitance_f=big))
    viewer._capm_commit()
    res = _run(viewer, "quasi")
    rows = {r["designator"]: r for r in viewer._caps_rows_cache}
    d = rows["C1"]["derating"]
    prob = _opt.build_problem(res, rows, viewer._ac_setup(), locked=set())
    cap = next(c for c in prob.caps if c.name == "C1")
    v = next(v for v in cap.variants if v.label == "Bigger")
    assert v.branch.capacitance_f == pytest.approx(big * d.factor_at(big))
    assert d.factor_at(big) < d.factor


def test_group_by_part_number(viewer):
    from fypa.acpdn.library import group_key
    assert group_key("mlcc", "0402", 1e-7, "part_number", "GRM155") == \
        "mlcc|0402|pn:GRM155"
    # No part number: falls back to package and value.
    assert group_key("mlcc", "0402", 1e-7, "part_number", None) == \
        group_key("mlcc", "0402", 1e-7, "package_value")
    viewer.capm_groupby_combo.setCurrentIndex(
        viewer.capm_groupby_combo.findData("part_number"))
    assert viewer._ac_setup().group_by == "part_number"


def test_part_number_is_read_from_parameters():
    from fypa.caploop.identify import part_number_of
    assert part_number_of({"Manufacturer Part Number": " GRM155R71C104KA88D "}
                          ) == "GRM155R71C104KA88D"
    assert part_number_of({}, {"MPN": "CL05B104KO5NNNC"}) == "CL05B104KO5NNNC"
    assert part_number_of({"Comment": "100nF"}) is None
    # Libraries that keep the MPN under "Part Name"; a real MPN key wins.
    assert part_number_of({"Part Name": "CL05A105KA5NQNC"}) == "CL05A105KA5NQNC"
    assert part_number_of({"Part Name": "CAP", "MPN": "GRM155"}) == "GRM155"


def test_esr_window_flags_parts(viewer):
    r = viewer._imp_rail_ac("+3V3")
    r.esr_min_ohm, r.esr_max_ohm = 0.02, 0.03
    res = _run(viewer, "quasi")
    assert res.esr_window                    # 1 µF and 10 µF parts are low
    assert any("ESR outside the rail's window" in n for n in res.notes)
    viewer.imp_views.setCurrentIndex(3)
    viewer._redraw_imp_secondary()
    col = 5
    texts = {viewer.imp_caps_table.item(i, col).text()
             for i in range(viewer.imp_caps_table.rowCount())}
    assert "below" in texts


def test_report_uses_the_per_probe_figure(viewer):
    _run(viewer, "quasi")
    png = viewer._report_probe_png("+3V3")
    assert png is not None and png[:4] == b"\x89PNG"
    assert viewer._report_probe_png("OTHER") is None
