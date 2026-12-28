"""Export / Import Settings (fypa.viewer.settings_file): a round trip, and the
files it refuses or reads in part.

Preferences live in the per-test INI store conftest's ``_isolate_qsettings``
gives every test, so nothing here touches the real ones.
"""
from __future__ import annotations

import json

import pytest

pytest.importorskip("PySide6")


@pytest.fixture
def perf_calls(monkeypatch):
    """Record the performance re-apply instead of running it (it writes
    os.environ and pdnsolver's globals, which outlive the test)."""
    from fypa.viewer import prefs
    calls: list[int] = []
    monkeypatch.setattr(prefs, "_apply_performance_prefs", lambda: calls.append(1))
    return calls


def test_round_trip(tmp_path, perf_calls):
    from fypa.viewer import prefs
    from fypa.viewer import settings_file as sf
    from fypa.viewer.theme import load_saved_theme_mode, save_theme_mode
    save_theme_mode("light")
    prefs.save_show_board_origin(True)
    prefs.save_via_no_current_opacity(0.25)
    prefs.save_part_number_keys(["MPN", "Part Name"])
    prefs.save_topology_gauge_style("text")
    prefs.save_fuse_backend("shapely")
    prefs.record_recent_project({"kind": "fypa", "path": str(tmp_path / "private.fypa")})
    prefs.save_autosetup_datasheet_dir(str(tmp_path / "datasheets"))
    prefs.save_mesh_max_workers(3)
    f = sf.export_settings(tmp_path / "team.json")
    text = f.read_text(encoding="utf-8")
    # Personal and machine state stays out.
    assert "private" not in text and "datasheets" not in text
    assert "workers" not in text and "minres" not in text and "supersampling" not in text
    doc = json.loads(text)
    assert doc["format"] == "fypa-settings" and doc["version"] == 1
    assert doc["app"].startswith("FYPA ")
    assert doc["settings"]["appearance"]["theme"] == "light"
    assert doc["settings"]["view"]["via_no_current_opacity"] == 0.25
    assert doc["settings"]["capacitors"]["part_number_keys"] == ["MPN", "Part Name"]

    # Back to the defaults, then import.
    save_theme_mode("dark")
    prefs.save_show_board_origin(False)
    prefs.save_via_no_current_opacity(0.4)
    prefs.save_part_number_keys(None)
    prefs.save_topology_gauge_style("bar")
    prefs.save_fuse_backend("clipper")
    parsed = sf.read_settings_file(f)
    assert not parsed.notes
    assert len(parsed.changes) == len(sf.SETTINGS)
    assert {c.setting.path for c in parsed.differing} == {
        "appearance.theme", "view.show_board_origin", "view.via_no_current_opacity",
        "capacitors.part_number_keys", "topology.gauge_style", "performance.fuse_backend"}
    assert load_saved_theme_mode() == "dark"                    # reading changes nothing
    assert not perf_calls
    done = sf.apply_changes(parsed.differing)
    assert len(done) == 6
    assert load_saved_theme_mode() == "light"
    assert prefs.load_show_board_origin() is True
    assert prefs.load_via_no_current_opacity() == 0.25
    assert prefs.load_part_number_keys() == ["MPN", "Part Name"]
    assert prefs.load_topology_gauge_style() == "text"
    assert prefs.load_fuse_backend() == "shapely"
    assert perf_calls == [1]                                    # the solver is told
    assert prefs.load_mesh_max_workers() == 3                   # not in the file: kept
    assert not sf.read_settings_file(f).differing               # all the same now


def test_every_setting_has_a_unique_name_and_reads_a_valid_value():
    from fypa.viewer import settings_file as sf
    paths = [s.path for s in sf.SETTINGS]
    assert len(paths) == len(set(paths))
    for s in sf.SETTINGS:
        assert s.check(s.read()) == s.read(), s.path


def test_part_numbers_back_on_the_defaults_forget_the_saved_list(tmp_path):
    from fypa.caploop.identify import DEFAULT_PART_NUMBER_KEYS
    from fypa.viewer import prefs
    from fypa.viewer import settings_file as sf
    prefs.save_part_number_keys(["X"])
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"format": "fypa-settings", "version": 1, "settings": {
        "capacitors": {"part_number_keys": list(DEFAULT_PART_NUMBER_KEYS)}}}),
        encoding="utf-8")
    sf.apply_changes(sf.read_settings_file(f).differing)
    from PySide6 import QtCore
    qs = QtCore.QSettings(prefs._THEME_QS_ORG, prefs._THEME_QS_APP)
    assert qs.value(prefs._PART_NUMBER_KEYS_QS_KEY) is None


def test_unknown_names_and_bad_values_are_skipped(tmp_path):
    from fypa.viewer import settings_file as sf
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"format": "fypa-settings", "version": 7, "settings": {
        "appearance": {"theme": "purple", "product_mode": "dc"},
        "view": {"show_board_origin": "yes", "via_no_current_opacity": 1.5},
        "performance": {"fuse_backend": "verify", "mesh_max_workers": 64},
        "solver": {"magic": 1},
        "loose": 3}}), encoding="utf-8")
    parsed = sf.read_settings_file(f)
    assert [c.setting.path for c in parsed.changes] == ["appearance.product_mode"]
    notes = "\n".join(parsed.notes)
    assert "newer FYPA" in notes
    assert "Appearance: colour theme" in notes and "View: board origin" in notes
    assert "View: no-current via opacity" in notes and "fusion backend" in notes
    assert "'performance.mesh_max_workers'" in notes      # machine-specific: never read
    assert "'solver.magic'" in notes and "'loose'" in notes


def test_later_note_names_what_waits_for_the_next_solve_or_import():
    from fypa.viewer import settings_file as sf
    note = sf.later_note(["View: board origin (0, 0)", "Solve: choose loads when Run is pressed",
                          "Import: solve automatically on Altium / KiCad / Allegro import",
                          "New designs: adaptive SMPS gain"])
    assert "From the next solve: Solve: choose loads when Run is pressed." in note
    # A design's own adaptive SMPS choice stays: the default waits for the next one opened.
    assert ("From the next import: Import: solve automatically on Altium / KiCad / Allegro import, "
            "New designs: adaptive SMPS gain.") in note
    assert "board origin" not in note
    assert sf.later_note(["View: board origin (0, 0)"]) == ""


@pytest.mark.parametrize("content, says", [
    ("not json", "not valid JSON"),
    ("[1, 2]", "not a FYPA settings file"),
    ('{"format": "fyta-settings", "version": 1, "settings": {}}',
     "FYTA settings file: import it in that tool"),
    ('{"format": "other", "settings": {}}', "not a FYPA settings file"),
])
def test_files_that_are_not_fypa_settings(tmp_path, content, says):
    from fypa.viewer import settings_file as sf
    f = tmp_path / "s.json"
    f.write_text(content, encoding="utf-8")
    with pytest.raises(sf.SettingsFileError, match=says):
        sf.read_settings_file(f)
    with pytest.raises(sf.SettingsFileError, match="Could not read"):
        sf.read_settings_file(tmp_path / "missing.json")
