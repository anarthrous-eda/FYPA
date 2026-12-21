"""One default copper conductivity: 5.95e4 S/mm (5.95e7 S/m).

A command line solve used the loader's module constants (5.95e4 S/mm), a
viewer solve applied its solve settings, whose default was a resistivity of
1.68 micro-ohm cm: 59,523.8 S/mm, 0.04 % more. The same board gave two
answers. Now the constant in ``fypa.altium_geometry`` is the only place the
default is written and the settings' default is derived from it.

A value saved with a design is kept: only the default for a new design
changed.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import fypa.altium_geometry as G
from fypa.altium import loader as L
from fypa.altium.loader import SolveSettings

REPO_ROOT = Path(__file__).resolve().parent.parent
SIGMA = 5.95e4                    # S/mm
RHO_KEY = "copper_resistivity_20c_microohm_cm"


@pytest.fixture
def default_modules():
    """Leave the loader's module constants at the defaults afterwards."""
    yield
    SolveSettings().apply_to_modules()


# --- the constants ------------------------------------------------------------

def test_the_default_is_written_once_and_the_rest_follows():
    assert G.DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM == SIGMA
    assert L.DEFAULT_COPPER_RESISTIVITY_20C_MICROOHM_CM == 1.0e5 / SIGMA
    settings = SolveSettings()
    assert settings.copper_resistivity_20c_microohm_cm == 1.0e5 / SIGMA
    # Exactly, not nearly: the two paths must solve the same matrix.
    assert settings.copper_conductivity_s_per_mm == SIGMA
    assert settings.copper_resistivity_ohm_mm == 1.0 / SIGMA


def test_validation_references_use_the_same_default():
    core = pytest.importorskip("fypa.validation.core")
    assert core.SIGMA_S_PER_MM == SIGMA
    assert core.G_1OZ == SIGMA * 0.035


def test_cli_and_viewer_defaults_agree(default_modules):
    """The command line solves with the module constants as they are
    (``fypa.cli._solve_case`` applies the geometry tolerances only); the
    viewer applies a ``SolveSettings`` before every solve. Left at their
    defaults the two are the same copper, in the sheet and in the via
    barrels."""
    SolveSettings().apply_to_modules()          # the viewer, default settings
    assert G.COPPER_CONDUCTIVITY_S_PER_MM == G.DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM
    assert L.COPPER_RESISTIVITY_OHM_MM == 1.0 / G.DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM
    assert G.layer_copper_conductivity(1) == SIGMA


def test_cli_and_viewer_defaults_agree_in_a_fresh_process():
    """The same in a new interpreter, where the module constants are the
    ones a command line solve starts from: nothing an earlier test applied
    can stand in for them."""
    code = (
        "import fypa.altium_geometry as G\n"
        "from fypa.altium import loader as L\n"
        "cli = (G.COPPER_CONDUCTIVITY_S_PER_MM, L.COPPER_RESISTIVITY_OHM_MM)\n"
        "L.SolveSettings().apply_to_modules()\n"
        "viewer = (G.COPPER_CONDUCTIVITY_S_PER_MM, L.COPPER_RESISTIVITY_OHM_MM)\n"
        "assert cli == viewer == (5.95e4, 1.0 / 5.95e4), (cli, viewer)\n"
        "print('same', cli[0])\n")
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT,
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "same 59500.0"


def test_a_command_line_solve_records_the_copper_it_used(default_modules):
    """A command line solve records its settings' 20 °C resistivity beside
    the conductivity it solved with (the module constants). They used to
    disagree, 1.68 against 5.95e4 S/mm, so the viewer reopened such a solve
    with a field that re-solved it 0.04 % off. Now they are one value, and
    reopening gives back the copper that was solved."""
    from fypa.altium.annotations import parse_annotations
    from fypa.altium.extract import RawNet, RawSchComponent
    from tests.test_smps_external_path import _minimal_proj, _pad, _pcb

    def part(des, role, value):
        return RawSchComponent(
            designator=des, schdoc_name="Pwr.SchDoc", pin_designators=("1", "2"),
            parameters={"PDN_ROLE": role, value[0]: value[1],
                        "PDN_P_NET": "VCC", "PDN_N_NET": "GND"})

    proj = _minimal_proj(
        nets=(RawNet("GND"), RawNet("VCC")),
        sch_components=(part("J1", "SOURCE", ("PDN_V", "5")),
                        part("U1", "SINK", ("PDN_I", "1"))),
        pcb_components=(_pcb("J1", 0), _pcb("U1", 1)),
        pads=(_pad(0, "1", 1), _pad(0, "2", 0),
              _pad(1, "1", 1, x=1.0), _pad(1, "2", 0, x=1.0)))
    loaded = L.LoadedProject(proj, parse_annotations(proj, enabled_layers=[1]))
    SolveSettings().apply_to_modules()      # the constants as first imported
    # As fypa.cli._solve_case: a settings object that is never applied.
    metadata = L.build_solve_metadata(loaded, None, settings=SolveSettings())
    phys = metadata["physics_constants"]
    assert phys["copper_conductivity_S_per_mm"] == SIGMA
    assert phys[RHO_KEY] == phys["copper_resistivity_microohm_cm"] == 1.0e5 / SIGMA
    (top,) = metadata["stackup"]
    assert top["sheet_conductance_S"] == SIGMA * 0.035
    assert SolveSettings.from_metadata(metadata).copper_conductivity_s_per_mm == SIGMA


# --- a saved value is kept ----------------------------------------------------

def test_a_design_saved_with_another_resistivity_keeps_it():
    saved = SolveSettings.from_metadata({"physics_constants": {RHO_KEY: 1.68}})
    assert saved.copper_resistivity_20c_microohm_cm == 1.68
    assert saved.copper_conductivity_s_per_mm == pytest.approx(59523.8095238)
    # An older solve that recorded only the value at temperature.
    older = SolveSettings.from_metadata({"physics_constants": {
        "copper_resistivity_microohm_cm": 1.68, "temperature_c": 20.0}})
    assert older.copper_resistivity_20c_microohm_cm == 1.68
    # Nothing saved: a new design, the default.
    assert SolveSettings.from_metadata({}).copper_conductivity_s_per_mm == SIGMA


# --- the Properties form --------------------------------------------------------

@pytest.fixture(scope="module")
def qapp():
    import os

    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    yield QApplication.instance() or QApplication([])


def _form(qapp, settings):
    """A viewer with only Properties > Board > Thermal and Copper built."""
    from PySide6.QtWidgets import QLabel, QMainWindow, QVBoxLayout, QWidget

    import fypa.altium_viewer as V

    v = V.PdnViewer.__new__(V.PdnViewer)
    QMainWindow.__init__(v)
    v.metadata = None
    v._solve_settings = settings
    v._via_current_warn_a = 1.0
    v._display_percentile_high = 99.0
    v._settings_dirty = False
    v._settings_launcher_mode = True       # no mesh controls on this form
    v._settings_status_label = QLabel()
    keys = v._BOARD_COPPER_FIELD_KEYS | v._THERMAL_FIELD_KEYS
    host = QWidget()
    QVBoxLayout(host).addWidget(v._make_settings_group(
        "Copper", tuple(f for f in v._SETTINGS_FIELDS if f[0] in keys),
        source=settings, attr_prefix="settings_edit_"))
    v._test_host = host                    # keep the widget tree alive
    return v, getattr(v, f"settings_edit_{RHO_KEY}")


def test_viewer_form_left_alone_solves_with_the_cli_default(qapp):
    """The field shows six figures of a default that has sixteen. Pressing
    Run without touching it must solve with the default itself, and the
    field must not look like a pending change."""
    v, field = _form(qapp, SolveSettings())
    assert field.text() == "1.68067"
    assert v._update_settings_field_styles() is False
    requested = v._gather_settings_from_form()[0]
    assert requested.copper_resistivity_20c_microohm_cm == 1.0e5 / SIGMA
    assert requested.copper_conductivity_s_per_mm == SIGMA
    assert requested == SolveSettings()


def test_viewer_form_keeps_a_saved_value_until_reset(qapp):
    v, field = _form(qapp, SolveSettings(copper_resistivity_20c_microohm_cm=1.68))
    assert field.text() == "1.68"
    assert v._update_settings_field_styles() is False
    assert v._gather_settings_from_form()[0].copper_resistivity_20c_microohm_cm == 1.68
    # Reset to defaults: the new default, in full, shown as a pending change.
    v._on_settings_reset()
    assert field.text() == "1.68067"
    assert v._update_settings_field_styles() is True
    assert v._gather_settings_from_form()[0].copper_conductivity_s_per_mm == SIGMA


def test_viewer_form_reads_a_typed_value_as_typed(qapp):
    v, field = _form(qapp, SolveSettings())
    field.setText("1.7241")
    assert v._update_settings_field_styles() is True
    assert v._gather_settings_from_form()[0].copper_resistivity_20c_microohm_cm == 1.7241
    # A saved value with more figures than the field shows is kept in full.
    long_value = 1.7241234567
    v, field = _form(qapp, SolveSettings(copper_resistivity_20c_microohm_cm=long_value))
    assert field.text() == "1.72412"
    assert v._update_settings_field_styles() is False
    assert (v._gather_settings_from_form()[0].copper_resistivity_20c_microohm_cm
            == long_value)


def test_whatif_reads_the_base_value_typed_back_as_no_change(qapp):
    """The What-If dialog greys the base value in as a placeholder, to six
    figures. Typing those figures in is not a change to the base."""
    from fypa import whatif as W
    from fypa.viewer.whatif_panel import WhatIfDialog

    rows = [{"layer_id": 1, "name": "Top", "copper_thickness_mm": 0.035}]
    scenario = W.WhatIfScenario(name="Same")
    dlg = WhatIfDialog(None, scenario, SolveSettings(), rows, [])
    assert dlg._edits[RHO_KEY].placeholderText() == "1.68067"
    dlg._edits[RHO_KEY].setText("1.68067")
    dlg._rho_edits[1].setText("1.68067")
    dlg._apply()
    assert scenario.settings_overrides == {}
    assert scenario.layer_resistivity == {}
    dlg._edits[RHO_KEY].setText("1.7241")
    dlg._rho_edits[1].setText("2")
    dlg._apply()
    assert scenario.settings_overrides == {RHO_KEY: 1.7241}
    assert scenario.layer_resistivity == {1: 2.0}
