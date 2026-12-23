"""Damaged or hostile files give an error or a warning, and soon.

Each case here once took minutes, or all the memory. None of them is near
what a real design holds; the limits are in fypa/limits.py.
"""
import time

import numpy as np
import pytest
import shapely

from fypa.limits import TooLargeError


@pytest.fixture(autouse=True)
def soon():
    start = time.monotonic()
    yield
    assert time.monotonic() - start < 20.0


# --- Gerber -----------------------------------------------------------------

HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.1*%\nD10*\n"


@pytest.mark.parametrize("body", [
    "%SRX100000Y100000I1J1*%\nX0Y0D03*\n%SR*%\n",
    "%SRX2000Y2000I1J1*%\n" + "X0Y0D03*\n" * 10 + "%SR*%\n",
    "A" * 1_000_000,
    "A" * 1_000_000 + "%",
], ids=["wide-repeat", "large-repeat", "no-end", "one-long-command"])
def test_gerber_film_that_grows_without_end(tmp_path, body):
    from fypa.gerber.extract import render_gerber_to_shapely
    path = tmp_path / "a.gtl"
    path.write_text(HEAD + body)
    with pytest.raises(TooLargeError):
        render_gerber_to_shapely(path)


def test_step_and_repeat_of_a_real_panel_still_works(tmp_path):
    from fypa.gerber.extract import render_gerber_to_shapely
    path = tmp_path / "a.gtl"
    path.write_text(HEAD + "%SRX3Y2I5J5*%\nX0Y0D03*\n%SR*%\nM02*\n")
    assert render_gerber_to_shapely(path).area > 0


def test_macro_with_too_many_shapes(tmp_path, monkeypatch):
    from fypa.gerber import extract
    monkeypatch.setattr(extract, "MAX_FILM_PRIMITIVES", 100)
    path = tmp_path / "a.gtl"
    path.write_text(HEAD + "X0Y0D03*\n" * 101 + "M02*\n")
    with pytest.raises(TooLargeError):
        extract.render_gerber_to_shapely(path)


@pytest.mark.parametrize("line", ["R9999999999X1Y0", "R" + "9" * 5000 + "X1"],
                         ids=["large", "thousands-of-digits"])
def test_drill_repeat_count(tmp_path, line):
    from fypa.gerber.extract import _excellon_to_vias
    path = tmp_path / "a.drl"
    path.write_text(f"M48\nMETRIC,TZ\nT1C0.5\n%\nT1\nX1Y1\n{line}\nM30\n")
    vias, holes, warnings = _excellon_to_vias([path], [1, 32])
    assert not vias and not holes and "repeats a hole" in warnings[0]


def test_endless_drill_slot():
    from fypa.gerber.extract import _stamp_slot_chain
    with pytest.raises(TooLargeError):
        _stamp_slot_chain(0, 0, 1e9, 0, 0.1, False, 1, 32, [], [])
    with pytest.raises(TooLargeError):
        _stamp_slot_chain(0, 0, float("nan"), 0, 0.1, False, 1, 32, [], [])


def test_outline_of_many_strokes_through_one_point(tmp_path):
    from fypa.gerber.extract import render_outline_to_polyline
    path = tmp_path / "a.gko"
    spokes = "".join(f"X0Y0D02*\nX{i}000Y1000000D01*\n" for i in range(20_000))
    square = ("X0Y0D02*\nX90000000Y0D01*\nX90000000Y90000000D01*\n"
              "X0Y90000000D01*\nX0Y0D01*\n")
    path.write_text(HEAD + square + spokes + "M02*\n")
    assert len(render_outline_to_polyline(path)) >= 4


# --- the mesher and the solvers ---------------------------------------------

def test_mesh_with_far_too_many_triangles():
    from pdnsolver.mesh import MeshingException
    from pdnsolver.solver import _check_mesh_size
    board = shapely.box(0, 0, 500, 500)
    _check_mesh_size([board] * 16, [0.5] * 16, False)
    with pytest.raises(MeshingException, match="coarser"):
        _check_mesh_size([board], [0.01], True)


def test_thermal_grid_of_a_board_with_a_far_corner():
    from pdnsolver import thermal
    layers = [thermal.ThermalLayer(0.035, shapely.box(0, 0, 1, 1))]
    strip = shapely.LineString([(0, 0), (1e6, 1e6)]).buffer(1.0)
    with pytest.raises(ValueError, match="too large"):
        thermal.build_thermal_board(strip, layers, [], 10.0)


def test_thermal_copper_with_very_many_corners():
    from pdnsolver.thermal import MAX_RING_POINTS, _drawable
    turn = np.linspace(0, 2 * np.pi, MAX_RING_POINTS * 2, endpoint=False)
    disc = shapely.Polygon(np.c_[np.cos(turn), np.sin(turn)] * 50)
    small = shapely.box(0, 0, 1, 1)
    out = _drawable(np.array([disc, small]), 0.05)
    assert shapely.get_num_coordinates(out[0]) < 10_000
    assert out[0].area == pytest.approx(disc.area, rel=1e-3) and out[1] is small
    comb = np.c_[np.arange(MAX_RING_POINTS * 2) * 1.0,
                 np.tile([10.0, 20.0], MAX_RING_POINTS)]
    ring = np.r_[[[0.0, 0.0]], comb, [[comb[-1, 0], 0.0]]]
    with pytest.raises(ValueError, match="corners"):
        _drawable(np.array([shapely.Polygon(ring)]), 0.05)


def test_capacitor_pad_with_thousands_of_vias():
    from fypa.caploop.partial import MAX_BRANCHES, _shortest, mount_loop_h
    from fypa.caploop.partial import Branch
    near = [Branch(entry=(0.5, 0.0), via=(1.0 + 0.001 * i, 0.0, 0.1), width_mm=0.3)
            for i in range(3000)]
    far = [Branch(entry=(-0.5, 0.0), via=(-1.0, 0.0, 0.1), width_mm=0.3)]
    assert len(_shortest(near, (0.5, 0.0))) == MAX_BRANCHES
    assert _shortest(far, (0, 0)) is far
    loop = mount_loop_h(near, far, ((0.5, 0.0), (-0.5, 0.0)), 0.5, 0.2)
    assert loop.total_h > 0


def test_impedance_mesh_at_an_absurd_frequency():
    from fypa.acpdn.cavity import _MAX_ELEMENTS, element_size
    area = 500.0 * 500.0
    size = element_size(area, "balanced", 1e15, 1e9, "plane")
    assert area / size ** 2 <= _MAX_ELEMENTS * 1.01
    assert element_size(100 * 100, "balanced", 1e10, 4.0, "plane") == pytest.approx(
        299_792_458_000 / (1e10 * 2) / 12, rel=1e-6)


def test_step_model_that_never_finishes(monkeypatch):
    from concurrent.futures import Future

    from fypa.viewer import step_model

    class Stuck:
        _processes: dict = {}

        def submit(self, *_args):
            f = Future()
            f.set_running_or_notify_cancel()
            return f

        def shutdown(self, **_how):
            pass

    monkeypatch.setattr(step_model, "CONVERT_TIMEOUT_S", 1.0)
    monkeypatch.setattr(step_model, "_converter_pool", Stuck)
    monkeypatch.setattr(step_model, "_too_slow", set())
    for _ in range(2):      # the second time without waiting
        with pytest.raises(step_model.StepReadError, match="too long"):
            step_model._convert(b"ISO-10303-21;", "a.step", 0.1, 0.5)


def test_deep_stack_is_one_that_windows_takes():
    from pdnsolver import deep_stack
    assert deep_stack._STACK_BYTES < 256 << 20


def test_outline_with_thousands_of_equal_teeth():
    # GEOS goes one call deeper for each tooth, which ended the program.
    from pdnsolver.deep_stack import simplify
    n = 10_000
    comb = np.c_[np.arange(n * 2) * 1.0, np.tile([10.0, 20.0], n)]
    teeth = shapely.Polygon(np.r_[[[0.0, 0.0]], comb, [[n * 2 - 1.0, 0.0]]])
    assert simplify(teeth, 0.05).area == pytest.approx(teeth.area)
    assert simplify(np.array([teeth, None]), 0.05)[1] is None


# --- diagrams, power trees and names ----------------------------------------

def test_outline_that_folds_back_on_itself():
    from fypa.viewer.overlays import _clean_closed_ring
    there = np.c_[np.arange(20_000) * 0.1, np.zeros(20_000)]
    assert len(_clean_closed_ring(np.r_[there, there[::-1]])) < 3


def test_power_tree_listed_backwards():
    from fypa.tomachie_pdn import TomachiePdn
    n = 20_000
    host = TomachiePdn.__new__(TomachiePdn)
    host.rails = {f"r{i}": {"parent_rail": f"r{i - 1}"} for i in range(n, 0, -1)}
    host.powered, host.pending_regs, host.pending_switches = {"r0"}, [], []
    host.isolated, host.regs, host.notes = {"U1": ["r0"]}, {}, []
    try:
        host._power()
    except AttributeError:
        pass                # what comes after needs the whole object
    assert len(host.powered) == n + 1
    assert len(host._isolated_domain("U1")) == n + 1


def test_model_path_with_a_repeated_variable(tmp_path, monkeypatch):
    from fypa.viewer.component_models import resolve_model_path
    monkeypatch.setenv("KICAD9_3DMODEL_DIR", str(tmp_path))
    assert resolve_model_path("${KICAD9_3DMODEL_DIR}/" * 30 + "a.step", tmp_path) is None
    many = "/".join(f"${{KICAD{i}_3DMODEL_DIR}}" for i in range(30))
    assert resolve_model_path(many + "/a.step", tmp_path) is None


def test_report_figure_with_a_hostile_name():
    from fypa.report.figures import power_path_png
    load = {"label": "U1$\\foo$" + "W\n" * 5000, "value": "1 V", "status": "PASS"}
    png = power_path_png("J1", "5 V", 1.0, [load])
    width = int.from_bytes(png[16:20], "big")
    assert png[:4] == b"\x89PNG" and width < 5000


def test_imported_capacitor_models_are_checked():
    from fypa.acpdn.library import GroupModel, ModelChoice
    from fypa.acpdn.setup import AcSetup
    for bad in ({"cap_type": ["mlcc"]}, {"cap_type": "x"}, {"package": 603},
                {"temp_pct": "nan"}, {"rated_v": "inf"}):
        with pytest.raises(ValueError):
            GroupModel.from_dict("k", bad)
    with pytest.raises(ValueError):
        ModelChoice.from_dict({"esl_h": 0, "esr_ohm": 0, "table_f": [1, 2]})
    setup = AcSetup.from_dict({"groups": {"bad": {"cap_type": []}, "ok": {"cap_type": "mlcc"}}})
    assert list(setup.groups) == ["ok"]


def test_control_characters_are_written_out():
    from fypa.cli import _shown
    assert _shown("U1\x1b[2J\x9b\ta\n") == "U1\\x1b[2J\\x9b\ta\n"


def test_workers_do_not_import_from_the_current_folder(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    (tmp_path / "fypa.py").write_text("raise SystemExit('planted')")
    (tmp_path / "multiprocessing.py").write_text("raise SystemExit('planted')")
    root = Path(__file__).parents[1]
    for safe in ({}, {"PYTHONSAFEPATH": "1"}):      # also when FYPA starts FYPA
        env = {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"} | safe
        out = subprocess.run([sys.executable, str(root / "FYPA.py"), "--help"],
                             cwd=tmp_path, env=env, capture_output=True, text=True)
        assert out.returncode == 0, out.stderr


def test_git_is_not_taken_from_the_current_folder(tmp_path, monkeypatch):
    import os
    import sys

    from fypa.cli import _find_git
    name = "git.exe" if sys.platform == "win32" else "git"
    here, tools = tmp_path / "design", tmp_path / "tools"
    for folder in (here, tools):
        folder.mkdir()
        (folder / name).write_text("")
        (folder / name).chmod(0o755)
    monkeypatch.chdir(here)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(here), str(tools)]))
    assert _find_git() == str(tools / name)


def test_a_tag_cannot_put_code_in_the_build(tmp_path):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "stamp_version", Path(__file__).parents[1] / "packaging" / "stamp_version.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stamp = module.stamp
    path = tmp_path / "cli.py"
    path.write_text('__version__ = "0"\n')
    for good in ("v2.7.0-4-g92a91d0", "v2.7.0-dirty (built 2026-12-23 10:00)"):
        stamp(path, good)
        assert good in path.read_text()
    with pytest.raises(ValueError):
        stamp(path, 'v9";import os#')


@pytest.mark.parametrize("line, plain", [
    (b"DocumentPath=sheet.SchDoc", True),
    (b"DocumentPath=..\\lib\\sheet.SchDoc", True),
    (b"OutputPath=\\\\srv\\out", True),
    (b"DocumentPath=\\\\srv\\x\\sheet.SchDoc", False),
    (b"documentpath = //srv/x/sheet.schdoc", False),
    (b"DocumentPath=\\??\\UNC\\srv\\x\\sheet.SchDoc", False),
])
def test_early_read_only_of_projects_without_network_sheets(tmp_path, monkeypatch, line, plain):
    import sys

    from fypa.altium.extract import _cold_board_hint
    monkeypatch.delitem(sys.modules, "altium_monkey", raising=False)
    project = tmp_path / "a.PrjPcb"
    project.write_bytes(b"[Document1]\r\nDocumentPath=a.PcbDoc\r\n[Document2]\r\n" + line)
    hint = _cold_board_hint(project, None, False)
    assert hint == (tmp_path / "a.PcbDoc" if plain else None)
