"""Impedance tab: rail setup, package library editing, and the plot.

Drives the tab through Qt (offscreen) rather than testing the engine again -
what can only break here is the wiring: which rails appear, whether the mask
and VRM round-trip through the project file, whether a package edit reaches
every capacitor of that case size, and whether an unmodellable part is
excluded loudly rather than silently.
"""
from __future__ import annotations

import dataclasses
import math
import os
import types

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("matplotlib")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import matplotlib  # noqa: E402

matplotlib.use("qtagg")

from PySide6.QtCore import QLocale  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QMainWindow,
    QTabWidget,
)

import fypa.altium_viewer as av  # noqa: E402
from fypa.project_file import ProjectFile  # noqa: E402
from tests.test_caploop_identify import (  # noqa: E402
    RAILS,
    _comp,
    _directives,
    _standard_cap_project,
)


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def _project_with(**comp_kwargs):
    """The standard fixture board, but with a capacitance the part parser can
    read - otherwise every capacitor is (correctly) excluded from Z(f)."""
    params = {"Value": "100nF"}
    params.update(comp_kwargs.pop("params", {}))
    return _standard_cap_project(
        pcb_components=(_comp("C1", params=params, **comp_kwargs),))


class _Viewer(av.PdnViewer):
    def __init__(self, project_data=None):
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
        self._loaded_project = types.SimpleNamespace(
            extracted=project_data or _project_with())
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
    # The MLCC package table lives on the Capacitor Models tab.
    v._capmodels_tab_index = v.tabs.addTab(v._build_capmodels_tab(),
                                           "Cap Models")
    rails = v._impedance_rails()
    v.imp_rail_combo.addItems(rails)
    v._load_impedance_rail_config(rails[0])
    v._replot_impedance()
    return v


# --- rails and the mask ---------------------------------------------------


def test_only_rails_with_included_caps_are_offered(viewer):
    assert viewer._impedance_rails() == ["+3V3"]
    viewer._set_cap_override("C1", include=False)
    assert viewer._impedance_rails() == []


def test_z_target_is_v_times_ripple_over_transient_current(viewer):
    # The fixture SOURCE is 3.3 V; defaults are 5 % and 1 A.
    r = viewer._compute_rail_impedance("+3V3")
    assert r.target.voltage_v == pytest.approx(3.3)
    assert r.target.z_target_ohm == pytest.approx(0.165)
    assert viewer.imp_ztarget_label.text() == "165 mΩ"


def test_mask_and_vrm_round_trip_through_the_project_file(viewer):
    viewer.imp_ripple_edit.setText("2")
    viewer.imp_itran_edit.setText("10")
    viewer.imp_fmax_edit.setText("100")
    viewer.imp_vrm_r_edit.setText("5")       # mΩ
    viewer.imp_vrm_l_edit.setText("20")      # nH
    viewer._on_impedance_apply()

    cfg = viewer._caploop_rail_config("+3V3")
    assert cfg["ripple_pct"] == 2.0
    assert cfg["transient_current_a"] == 10.0
    assert cfg["f_max_hz"] == 100e6
    assert cfg["vrm_r_ohm"] == pytest.approx(5e-3)
    assert cfg["vrm_l_h"] == pytest.approx(20e-9)
    assert viewer._project.viewer_settings["caploop_rails"]["+3V3"]

    # 3.3 V × 2 % / 10 A = 6.6 mΩ
    assert viewer._compute_rail_impedance("+3V3").target.z_target_ohm == \
        pytest.approx(6.6e-3)


def test_invalid_mask_input_is_rejected_without_persisting(viewer, monkeypatch):
    warned: list[str] = []
    monkeypatch.setattr(av.QMessageBox, "warning",
                        lambda *a, **k: warned.append(a[2]))
    viewer.imp_itran_edit.setText("not a number")
    viewer._on_impedance_apply()
    assert warned and "not a number" in warned[0]
    assert "caploop_rails" not in viewer._project.viewer_settings


# --- numeric input, independent of the system locale --------------------------
#
# Drive the fields with QTest keystrokes, never setText: setText bypasses
# QLineEdit validation entirely, so a setText-based test green-lights strings
# no user can actually produce.


@pytest.fixture
def german_locale():
    """Run a test under a comma-decimal locale, then put the default back."""
    previous = QLocale()
    QLocale.setDefault(QLocale(QLocale.German))
    yield
    QLocale.setDefault(previous)


def _type(edit, text: str) -> str:
    edit.clear()
    edit.show()
    QTest.keyClicks(edit, text)
    return edit.text()


def test_dot_decimal_is_accepted_under_a_comma_locale(viewer, german_locale):
    """The reported bug: Qt gives the validator the system locale, so on a
    German system the field rejected '0.5' - the one format the rest of the
    code can read."""
    assert _type(viewer.imp_itran_edit, "0.5") == "0.5"
    assert viewer.imp_itran_edit.hasAcceptableInput()
    viewer._on_impedance_apply()
    assert viewer._caploop_rail_config("+3V3")["transient_current_a"] == 0.5


def test_comma_decimal_is_refused_loudly_not_reinterpreted(
        viewer, german_locale, monkeypatch):
    """'0,5' must not commit as 5.0 (comma keystroke silently dropped) or as
    0.5 (comma rewritten to a dot, which reads '1,234' as 1.234). The comma
    stays visible and the entry is refused."""
    warned: list[str] = []
    monkeypatch.setattr(av.QMessageBox, "warning",
                        lambda *a, **k: warned.append(a[2]))

    assert _type(viewer.imp_itran_edit, "0,5") == "0,5"
    assert not viewer.imp_itran_edit.hasAcceptableInput()
    viewer._on_impedance_apply()
    assert warned and "not a number" in warned[0]
    assert "caploop_rails" not in viewer._project.viewer_settings


def test_group_separator_is_refused_rather_than_read_as_a_decimal(
        viewer, monkeypatch):
    """'1,234' means 1234 to the user who typed it. Reading it as 1.234 is a
    1000x error on Z_target, so it must be refused, not translated."""
    warned: list[str] = []
    monkeypatch.setattr(av.QMessageBox, "warning",
                        lambda *a, **k: warned.append(a[2]))

    assert _type(viewer.imp_itran_edit, "1,234") == "1,234"
    viewer._on_impedance_apply()
    assert warned
    assert "caploop_rails" not in viewer._project.viewer_settings


@pytest.mark.parametrize("typed,expected", [
    ("1e-3", 1e-3),
    ("1E6", 1e6),
    ("0.000005", 5e-6),
])
def test_scientific_input_survives_the_keystroke_filter(
        viewer, typed, expected):
    """A standard-notation validator drops the 'e' and the '-' per keystroke
    while letting the digits through, committing '1e-3' as 13."""
    assert _type(viewer.imp_itran_edit, typed) == typed
    viewer._on_impedance_apply()
    assert viewer._caploop_rail_config("+3V3")["transient_current_a"] ==         pytest.approx(expected)


def test_formatter_output_is_accepted_by_its_own_validator(viewer):
    """_load_impedance_rail_config setText()s _fmt_settings_value output
    straight into these fields, bypassing validation. If the two disagree the
    field lands permanently un-committable and cannot be retyped."""
    fmt = av._SettingsTabMixin._fmt_settings_value
    validator = viewer.imp_itran_edit.validator()
    for value in (0.5, 5e-06, 0.00393, 1.7241e-5, 0.000123456789, 1234.5678,
                  1e-12, 0.0):
        text = fmt(value)
        assert validator.validate(text, 0)[0] ==             av.QDoubleValidator.Acceptable, f"{value!r} -> {text!r}"


def test_small_value_round_trips_through_save_and_reload(viewer):
    """Type a value the formatter will render in exponent form, apply, then
    reload the rail - the field must come back readable and committable."""
    _type(viewer.imp_itran_edit, "0.000005")
    viewer._on_impedance_apply()
    viewer._load_impedance_rail_config("+3V3")
    assert viewer.imp_itran_edit.hasAcceptableInput()
    assert av._parse_numeric_text(viewer.imp_itran_edit.text()) ==         pytest.approx(5e-6)


def test_every_numeric_field_shares_one_locale_pinned_validator(viewer):
    for edit in (viewer.imp_ripple_edit, viewer.imp_itran_edit,
                 viewer.imp_fmax_edit, viewer.imp_vrm_r_edit,
                 viewer.imp_vrm_l_edit):
        validator = edit.validator()
        assert isinstance(validator, av._CLocaleDoubleValidator)
        assert validator.notation() == av.QDoubleValidator.ScientificNotation
        assert validator.locale().language() == QLocale.Language.C
        assert validator.locale().numberOptions() & \
            QLocale.NumberOption.RejectGroupSeparator


def test_vrm_resistance_sets_the_dc_floor(viewer):
    viewer._set_caploop_rail_config("+3V3", {
        **viewer._caploop_rail_config("+3V3"), "vrm_r_ohm": 4e-3})
    r = viewer._compute_rail_impedance("+3V3")
    assert abs(r.z_ohm[0]) == pytest.approx(4e-3, rel=0.02)


# --- the plot ---------------------------------------------------------------


def test_plot_draws_the_trace_and_the_mask(viewer):
    ax = viewer._imp_axes
    labels = [line.get_label() for line in ax.lines]
    assert any("|Z|" in str(l) for l in labels)
    assert ax.get_xscale() == "log" and ax.get_yscale() == "log"
    assert "Z_target" in ax.get_legend_handles_labels()[1][-1]


def test_plot_x_axis_is_pinned_to_the_swept_band(viewer):
    """The F_MAX rule and the mask stop short of the sweep's ends; without a
    pinned limit matplotlib autoscales to them and leaves dead space."""
    result = viewer._compute_rail_impedance("+3V3")
    lo, hi = viewer._imp_axes.get_xlim()
    assert lo == pytest.approx(result.freqs_hz[0])
    assert hi == pytest.approx(result.freqs_hz[-1])


def test_showing_individual_branches_adds_a_curve_per_capacitor(viewer):
    before = len(viewer._imp_axes.lines)
    viewer.imp_show_branches.setChecked(True)
    assert len(viewer._imp_axes.lines) > before


def test_showing_individual_branches_labels_each_capacitor(viewer):
    viewer.imp_show_branches.setChecked(True)
    viewer._replot_impedance()
    legend_labels = viewer._imp_axes.get_legend_handles_labels()[1]
    assert "C1" in legend_labels
    assert viewer._imp_branch_artists
    assert viewer._imp_branch_artists[0].designator == "C1"
    # The label lives on the artist, which is what the legend reads and what
    # the hover tooltip reports.
    assert viewer._imp_branch_artists[0].line.get_label() == "C1"


def test_branch_traces_get_distinct_colours(viewer):
    """One shared grey made the per-designator legend N identical swatches,
    so no designator could be mapped to a trace."""
    viewer.imp_show_branches.setChecked(True)
    viewer._replot_impedance()
    colours = [e.color for e in viewer._imp_branch_artists]
    assert len(set(colours)) == len(colours)
    # …and none of them is the accent used by the total |Z| trace.
    assert av._T()["accent"].lower() not in {c.lower() for c in colours}


def test_legend_is_capped_so_a_busy_rail_does_not_bury_the_plot(viewer):
    """A rail with dozens of caps produced a legend taller than the axes."""
    n = av._IMP_MAX_LEGEND_BRANCHES + 5
    viewer.imp_show_branches.setChecked(True)
    real = viewer._compute_rail_impedance

    def _many(rail, lumped=None):
        result = real(rail, lumped=lumped)
        branch = result.branches[0]
        return dataclasses.replace(result, branches=[branch] * n)

    viewer._compute_rail_impedance = _many
    try:
        viewer._replot_impedance()
    finally:
        viewer._compute_rail_impedance = real

    labels = viewer._imp_axes.get_legend_handles_labels()[1]
    named = [l for l in labels if l == "C1"]
    assert len(named) == av._IMP_MAX_LEGEND_BRANCHES
    # Every trace is still drawn and still hoverable, just not all named.
    assert len(viewer._imp_branch_artists) == n
    assert "more are drawn unlabelled" in viewer.imp_summary_label.text()


def _hover_event(viewer, entry, index=None):
    """A motion event sitting exactly on one branch trace."""
    idx = len(entry.freqs) // 2 if index is None else index
    display = viewer._imp_axes.transData.transform(
        (entry.freqs[idx], entry.z[idx]))

    class _Event:
        inaxes = viewer._imp_axes
        xdata = float(entry.freqs[idx])
        ydata = float(entry.z[idx])
        x = float(display[0])
        y = float(display[1])

    return _Event()


def test_hovering_a_branch_highlights_it_and_shows_tooltip(viewer):
    viewer.imp_show_branches.setChecked(True)
    viewer._replot_impedance()
    entry = viewer._imp_branch_artists[0]
    event = _hover_event(viewer, entry)
    assert entry.line.contains(event)[0]

    viewer._on_imp_branch_hover(event)
    assert viewer._imp_branch_highlighted is entry.line
    assert entry.line.get_linewidth() > 1.0
    tooltip = viewer._ensure_imp_branch_tooltip()
    # Qt.ToolTip makes the label a top-level window, so it is shown even
    # though the fixture never shows the parent window.
    assert not tooltip.isHidden()
    assert entry.designator in tooltip.text()


def test_highlight_keeps_the_branch_colour(viewer):
    """Recolouring to the accent made the highlight indistinguishable from the
    total |Z| trace, and left the legend swatch disagreeing with the line."""
    viewer.imp_show_branches.setChecked(True)
    viewer._replot_impedance()
    entry = viewer._imp_branch_artists[0]
    viewer._on_imp_branch_hover(_hover_event(viewer, entry))
    assert matplotlib.colors.to_hex(entry.line.get_color()) == entry.color


def test_leaving_the_canvas_clears_the_highlight_and_tooltip(viewer):
    """Leaving over a trace delivers a leave event, not another motion event,
    so without a handler the highlight and tooltip stay stuck."""
    viewer.imp_show_branches.setChecked(True)
    viewer._replot_impedance()
    entry = viewer._imp_branch_artists[0]
    viewer._on_imp_branch_hover(_hover_event(viewer, entry))
    assert viewer._imp_branch_highlighted is not None

    viewer._on_imp_branch_leave()
    assert viewer._imp_branch_highlighted is None
    assert viewer._ensure_imp_branch_tooltip().isHidden()
    assert entry.line.get_linewidth() < 1.0


def test_replot_hides_a_tooltip_left_over_from_a_background_tab(viewer):
    """A solve completing while another tab is current calls _replot_impedance.
    Guarding the hide on isVisible() skipped it (a non-current page is hidden),
    so the stale tooltip reappeared with the tab."""
    viewer.imp_show_branches.setChecked(True)
    viewer._replot_impedance()
    entry = viewer._imp_branch_artists[0]
    viewer._on_imp_branch_hover(_hover_event(viewer, entry))
    tooltip = viewer._ensure_imp_branch_tooltip()
    assert not tooltip.isHidden()

    tooltip.hide()          # stand in for the page being switched away from
    viewer._replot_impedance()
    assert tooltip.isHidden()


def test_tooltip_is_rebuilt_after_the_impedance_tab_is_recreated(viewer):
    """_refresh_inline_theme destroys this tab, taking the canvas and the
    tooltip parented to it; a cached dead wrapper raised RuntimeError."""
    import shiboken6

    stale = viewer._ensure_imp_branch_tooltip()
    shiboken6.delete(stale)
    assert not av._qt_widget_alive(viewer._imp_branch_tooltip)

    viewer._hide_imp_branch_tooltip()        # must not raise
    fresh = viewer._ensure_imp_branch_tooltip()
    assert av._qt_widget_alive(fresh)


def test_pick_uses_the_nearest_point_not_the_first_in_range(viewer):
    """Near an SRF the trace is near-vertical, contains() returns a long run,
    and ind[0] can be a decade of |Z| from the cursor - enough to hand the
    pick to a flatter neighbour."""
    viewer.imp_show_branches.setChecked(True)
    viewer._replot_impedance()
    entry = viewer._imp_branch_artists[0]
    for idx in (1, len(entry.freqs) // 3, len(entry.freqs) - 2):
        picked = viewer._pick_impedance_branch(_hover_event(viewer, entry, idx))
        assert picked is entry


def test_hover_precomputes_the_log_arrays(viewer):
    """The hit-test runs on every mouse-move; recomputing log10 over the whole
    sweep there made each event O(branches x samples) on the GUI thread."""
    viewer.imp_show_branches.setChecked(True)
    viewer._replot_impedance()
    entry = viewer._imp_branch_artists[0]
    assert len(entry.log_f) == len(entry.freqs)
    assert entry.log_f[0] == pytest.approx(math.log10(entry.freqs[0]))
    assert entry.log_z[0] == pytest.approx(math.log10(entry.z[0]))


def _empty_plot(v) -> str:
    v._replot_impedance()          # no rail selected
    assert v._imp_axes.texts
    return v._imp_axes.texts[0].get_text()


def test_empty_rail_list_draws_an_explanation_not_a_crash(qapp):
    v = _Viewer()
    v._caps_tab_index = v.tabs.addTab(v._build_capacitors_tab(), "Capacitors")
    v._populate_caps_table()
    v._impedance_tab_index = v.tabs.addTab(v._build_impedance_tab(),
                                           "Impedance")
    # Every capacitor excluded: the rail list is empty, but the reason is the
    # exclusion, not a missing rail.
    v._set_cap_override("C1", include=False)
    text = _empty_plot(v)
    assert "excluded" in text and "Tick Use" in text


def test_empty_state_reuses_the_capacitors_tab_reason(qapp):
    """A Gerber import carries no component data at all. Telling the user "no
    rail carries an included decoupling capacitor" sends them hunting for a
    capacitor that was never going to be found."""
    import dataclasses

    v = _Viewer()
    v._loaded_project = types.SimpleNamespace(
        extracted=dataclasses.replace(_project_with(), pcb_components=()))
    v._caps_tab_index = v.tabs.addTab(v._build_capacitors_tab(), "Capacitors")
    v._populate_caps_table()
    v._impedance_tab_index = v.tabs.addTab(v._build_impedance_tab(),
                                           "Impedance")
    text = _empty_plot(v)
    assert "Gerber" in text
    assert "No rail" not in text


def test_empty_state_before_the_capacitors_tab_has_run(qapp):
    v = _Viewer()
    v._caps_rows_cache = None
    v._impedance_tab_index = v.tabs.addTab(v._build_impedance_tab(),
                                           "Impedance")
    assert "Open the Capacitors tab" in _empty_plot(v)


def test_empty_state_is_drawn_in_the_app_theme(qapp):
    """An unstyled axes is white with black text - near-invisible on the dark
    theme, which is what makes an empty plot look like a broken one."""
    v = _Viewer()
    v._caps_rows_cache = None
    v._impedance_tab_index = v.tabs.addTab(v._build_impedance_tab(),
                                           "Impedance")
    v._replot_impedance()
    theme = av._T()
    assert v._imp_axes.texts[0].get_color() == theme["fg"]
    assert v._imp_figure.get_facecolor() == \
        matplotlib.colors.to_rgba(theme["bg"])
    # And the stale readouts are cleared, not left showing another rail's.
    assert v.imp_ztarget_label.text() == "-"
    assert v.imp_plane_label.text() == "-"


# --- plane-pair capacitance ---------------------------------------------------


def test_plane_capacitance_is_computed_and_explained(viewer):
    c, note = viewer._rail_plane_capacitance_f("+3V3")
    assert c > 0.0
    assert "PWR Plane ↔ GND Plane" in note
    # The fixture stackup carries no Dk, so the fallback must be declared.
    assert "not in the stackup" in note


def test_plane_capacitance_can_be_excluded(viewer):
    viewer.imp_plane_check.setChecked(False)
    assert viewer._compute_rail_impedance("+3V3").c_plane_f == 0.0
    viewer.imp_plane_check.setChecked(True)
    assert viewer._compute_rail_impedance("+3V3").c_plane_f > 0.0


# --- the package library ---------------------------------------------------------


def test_package_table_lists_every_smd_case_size(viewer):
    from fypa.caploop.packages import DEFAULT_PACKAGE_MODELS
    assert viewer.imp_pkg_table.rowCount() == len(DEFAULT_PACKAGE_MODELS)
    assert viewer.imp_pkg_table.item(0, 0).text() == "01005"


def test_editing_a_package_reaches_every_cap_of_that_size(viewer):
    table = viewer.imp_pkg_table
    row = next(r for r in range(table.rowCount())
               if table.item(r, 0).text() == "0402")
    before = viewer._compute_rail_impedance("+3V3").branches[0].esl_h

    table.item(row, 1).setText("1.5")       # ESL, nH
    after = viewer._compute_rail_impedance("+3V3").branches[0]
    assert after.esl_h == pytest.approx(1.5e-9)
    assert after.esl_h > before
    # …and it persists.
    assert viewer._project.viewer_settings["caploop_packages"]["0402"][
        "esl_h"] == pytest.approx(1.5e-9)


def test_a_bad_package_edit_reverts_and_says_why(viewer, monkeypatch):
    """Reverting in silence reads as the edit having vanished, so the revert
    has to be announced - a comma decimal is the likely cause."""
    warned: list[str] = []
    monkeypatch.setattr(av.QMessageBox, "warning",
                        lambda *a, **k: warned.append(a[2]))
    table = viewer.imp_pkg_table
    row = next(r for r in range(table.rowCount())
               if table.item(r, 0).text() == "0402")
    table.item(row, 1).setText("banana")
    lib = viewer._caploop_package_library()
    assert table.item(row, 1).text() == f"{lib.get('0402').esl_nh:.4g}"
    assert lib.is_default("0402")
    assert warned and "banana" in warned[0]


def test_a_comma_package_edit_is_refused_not_reinterpreted(viewer, monkeypatch):
    warned: list[str] = []
    monkeypatch.setattr(av.QMessageBox, "warning",
                        lambda *a, **k: warned.append(a[2]))
    table = viewer.imp_pkg_table
    row = next(r for r in range(table.rowCount())
               if table.item(r, 0).text() == "0402")
    table.item(row, 1).setText("1,5")
    lib = viewer._caploop_package_library()
    assert lib.is_default("0402")           # NOT committed as 1.5 nH
    assert warned and "1,5" in warned[0]


def test_resetting_the_library_restores_the_defaults(viewer):
    lib = viewer._caploop_package_library()
    lib.set_values("0402", 9e-9, 9e-3)
    viewer._on_package_reset()
    assert viewer._caploop_package_library().is_default("0402")
    assert viewer._project.viewer_settings["caploop_packages"] == {}


def test_metric_convention_shows_metric_package_labels(viewer):
    viewer._set_footprint_convention("metric")
    viewer._sync_footprint_convention_ui()
    table = viewer.imp_pkg_table
    row = next(r for r in range(table.rowCount())
               if table.item(r, 0).data(av._PKG_CANONICAL_ROLE) == "0402")
    assert table.item(row, 0).text() == "1005"
    assert viewer.imp_footprint_conv_combo.currentData() == "metric"


def test_sync_footprint_convention_ui_reads_saved_project_setting(viewer):
    viewer._project.viewer_settings["footprint_convention"] = "imperial"
    viewer._sync_footprint_convention_ui()
    assert viewer.imp_footprint_conv_combo.currentData() == "imperial"
    row = next(r for r in range(viewer.imp_pkg_table.rowCount())
               if viewer.imp_pkg_table.item(r, 0).data(
                   av._PKG_CANONICAL_ROLE) == "0402")
    assert viewer.imp_pkg_table.item(row, 0).text() == "0402"


def test_editing_a_package_under_metric_labels_uses_canonical_key(viewer):
    viewer._set_footprint_convention("metric")
    viewer._sync_footprint_convention_ui()
    table = viewer.imp_pkg_table
    row = next(r for r in range(table.rowCount())
               if table.item(r, 0).data(av._PKG_CANONICAL_ROLE) == "0402")
    assert table.item(row, 0).text() == "1005"
    table.item(row, 1).setText("1.5")
    assert viewer._project.viewer_settings["caploop_packages"]["0402"][
        "esl_h"] == pytest.approx(1.5e-9)


# --- per-part overrides feed the model ------------------------------------------------


def test_a_per_part_override_beats_the_package_in_the_model(viewer):
    viewer._set_cap_override("C1", esl_h=0.1e-9, esr_ohm=1e-3)
    branch = viewer._compute_rail_impedance("+3V3").branches[0]
    assert branch.esl_h == pytest.approx(0.1e-9)
    assert branch.esr_ohm == pytest.approx(1e-3)
    assert branch.esl_is_override and branch.esr_is_override


def test_a_non_smd_part_is_excluded_with_a_reason(qapp):
    import dataclasses
    proj = _project_with()
    proj = dataclasses.replace(proj, pcb_components=(
        dataclasses.replace(proj.pcb_components[0],
                            footprint="FP-XQ17-MFG"),))
    v = _Viewer(project_data=proj)
    v._caps_tab_index = v.tabs.addTab(v._build_capacitors_tab(), "Capacitors")
    v._populate_caps_table()
    v._impedance_tab_index = v.tabs.addTab(v._build_impedance_tab(),
                                           "Impedance")
    r = v._compute_rail_impedance("+3V3")
    assert r.branches == []
    assert r.skipped and "unsupported package" in r.skipped[0][1]

    # …until the user supplies both parasitics by hand.
    v._set_cap_override("C1", esl_h=2.5e-9, esr_ohm=50e-3)
    r2 = v._compute_rail_impedance("+3V3")
    assert len(r2.branches) == 1 and r2.skipped == []
    assert r2.branches[0].package is None


def test_summary_reports_the_verdict_and_exclusions(viewer):
    html = viewer.imp_summary_label.text()
    assert "capacitor(s) modelled" in html
    assert "Meets target" in html or "Misses target" in html


def test_mounted_inductance_moves_the_self_resonance(viewer):
    """The whole point of wiring Z(f) to the loop-inductance extraction: a
    worse mount pushes the capacitor's useful band down."""
    r = viewer._compute_rail_impedance("+3V3")
    branch = r.branches[0]
    assert branch.l_mount_h > 0.0
    good = branch.srf_hz

    row = viewer._caps_rows_cache[0]
    row["l3_nh"] = row["l1_nh"] * 4.0        # a much worse mount
    worse = viewer._compute_rail_impedance("+3V3").branches[0]
    assert worse.l_mount_h > branch.l_mount_h
    assert worse.srf_hz < good
    assert math.isfinite(worse.srf_hz)


# --- footprint case-size convention -------------------------------------------


def test_convention_change_redraws_the_plot(viewer, monkeypatch):
    """Every cap's package -- and so its library ESL/ESR and the
    anti-resonance -- changes with the convention, so leaving the plotted
    curve, summary and skipped list untouched shows the old convention's
    results."""
    viewer._impedance_populated = True
    replots: list[bool] = []
    heavy_calls: list[bool] = []
    monkeypatch.setattr(type(viewer), "_replot_impedance",
                        lambda self, *a: replots.append(True))
    monkeypatch.setattr(type(viewer), "_invalidate_caps_cache",
                        lambda self, heavy=False: heavy_calls.append(heavy))

    viewer.imp_footprint_conv_combo.setCurrentIndex(
        viewer.imp_footprint_conv_combo.findData("metric"))
    assert replots, "the convention change must redraw the impedance plot"
    # The convention only remaps a footprint string to a package key, so the
    # geometric caches must survive: heavy=True is a multi-second freeze.
    assert heavy_calls == [False]


def test_package_table_labels_follow_the_convention(viewer):
    from fypa.altium_viewer import _PKG_CANONICAL_ROLE

    viewer._set_footprint_convention("metric")
    viewer._populate_package_table()
    table = viewer.imp_pkg_table
    row = next(r for r in range(table.rowCount())
               if table.item(r, 0).data(_PKG_CANONICAL_ROLE) == "0402")
    assert table.item(row, 0).text() == "1005"
    # The canonical key travels on the role, never in the visible text.
    assert table.item(row, 0).data(_PKG_CANONICAL_ROLE) == "0402"


def test_package_edit_is_ignored_when_the_canonical_role_is_missing(viewer):
    """Falling back to the cell text is precisely wrong: under Metric that is
    a display label, never a library key, so every lookup below raised."""
    from PySide6.QtWidgets import QTableWidgetItem

    from fypa.altium_viewer import _PKG_CANONICAL_ROLE

    viewer._set_footprint_convention("metric")
    viewer._populate_package_table()
    table = viewer.imp_pkg_table
    lib = viewer._caploop_package_library()
    before = lib.get("0402").esl_h

    row = 0
    table.item(row, 0).setData(_PKG_CANONICAL_ROLE, None)
    viewer._imp_pkg_populating = True
    table.setItem(row, 1, QTableWidgetItem("9.9"))
    viewer._imp_pkg_populating = False
    viewer._on_package_item_changed(table.item(row, 1))

    assert lib.get("0402").esl_h == before   # no exception, no write


def test_populating_flag_is_cleared_even_if_filling_raises(viewer, monkeypatch):
    """A stuck flag makes _on_package_item_changed discard EVERY later ESL/ESR
    edit for the rest of the session, silently."""
    monkeypatch.setattr(
        type(viewer), "_fill_package_rows",
        lambda self, *a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        viewer._populate_package_table()
    assert viewer._imp_pkg_populating is False


def test_a_tantalum_footprint_takes_the_library_defaults(qapp):
    """A tantalum part is no longer left out: its case letter selects the
    library ESL (KYOCERA AVX) and a starting ESR marked check-datasheet."""
    import dataclasses
    proj = _project_with()
    proj = dataclasses.replace(proj, pcb_components=(
        dataclasses.replace(proj.pcb_components[0],
                            footprint="CAPMP7343X310N"),))
    v = _Viewer(project_data=proj)
    v._caps_tab_index = v.tabs.addTab(v._build_capacitors_tab(), "Capacitors")
    v._populate_caps_table()
    v._impedance_tab_index = v.tabs.addTab(v._build_impedance_tab(),
                                           "Impedance")
    row = v._caps_rows_cache[0]
    assert row["cap_type"] == "tant_mno2" and row["lib_package"] == "D"
    assert row["check_datasheet"]
    r = v._compute_rail_impedance("+3V3")
    assert len(r.branches) == 1
    assert r.branches[0].esl_h == pytest.approx(2.4e-9)
