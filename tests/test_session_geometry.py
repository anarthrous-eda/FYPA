"""An in-memory resolve keeps the pristine board's canonical per-net copper."""
from __future__ import annotations

import gc
import os
import pickle
import weakref
from dataclasses import replace

import numpy as np
import pytest

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication

from fypa import cli, solve_subprocess
from fypa.altium import loader as L
from fypa.altium.annotations import parse_annotations
from fypa.altium.extract import (
    ExtractedProject, Pt2D, RawFill, RawNet, RawPad, RawPcbComponent,
    RawRegion, RawStackupLayer, RawVia,
)
from fypa.altium_geometry import NO_NET, build_per_net_geometry_layers
from fypa.project_file import CopperName, EditorDirective
from fypa.viewer import solve_worker as sw
from fypa.whatif_vias import AddedVia, METADATA_KEY
from pdnsolver import solver


@pytest.fixture(scope="module", autouse=True)
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(sw, "_last_copper", None)
    monkeypatch.setattr(solver, "_available_memory", lambda: 3 << 30)
    monkeypatch.setattr(sw, "load_solve_in_subprocess", lambda: False)
    monkeypatch.delenv("FYPA_CUDSS", raising=False)
    monkeypatch.delenv("FYPA_SOLVE_SUBPROCESS", raising=False)
    monkeypatch.setenv("PDNSOLVER_MESH_PARALLEL_THRESHOLD", "1000000000")
    monkeypatch.setenv("FYPA_GEOMETRY_WORKERS", "1")
    monkeypatch.setenv("FYPA_FUSE_BACKEND", "clipper")
    L.SolveSettings().apply_to_modules()
    yield
    L.SolveSettings().apply_to_modules()


@pytest.fixture
def board(tmp_path):
    pcb = tmp_path / "Tiny.PcbDoc"
    pcb.write_bytes(b"unit test PCB key")
    points = tuple(Pt2D(x, y) for x, y in ((5, 0), (6, 0), (6, 1), (5, 1)))
    ext = ExtractedProject(
        prjpcb_path=pcb, pcbdoc_path=pcb,
        tracks=(), arcs=(), vias=(), shape_based_regions=(),
        regions=(RawRegion(points, (), 1, NO_NET, 0, False, False, False),),
        fills=tuple(RawFill(0, 2*i, 4, 2*i+1, 0, 1, i, False) for i in range(3)),
        stackup=(
            RawStackupLayer(1, "Top", 0.035, 0.8, 32, False, None, True),
            RawStackupLayer(32, "Bottom", 0.035, 0.0, 0, False, None, True),
        ),
        nets=(RawNet("P"), RawNet("Q"), RawNet("GND")),
        sch_components=(),
        pcb_components=tuple(RawPcbComponent(
            f"J{j+1}", Pt2D(x, 2.5), 0.0, "TOP", "HDR3", f"J{j+1}")
            for j, x in enumerate((0.5, 3.5))),
        pads=tuple(RawPad(Pt2D(x, 2*i+0.5), 0.5, 0.5, 0, 2, 0, 1,
                          i, str(i+1), j, False, True)
                   for j, x in enumerate((0.5, 3.5)) for i in range(3)),
    )
    owner = L.LoadedProject(ext, parse_annotations(ext, enabled_layers=[1, 32]))
    cli._save_per_net_geometry(
        cli._per_net_geometry_cache_path(pcb, pcb),
        cli._per_net_geometry_fingerprint(ext),
        build_per_net_geometry_layers(ext), ext)
    return owner


def _directives(net="P", voltage=1.0, current=0.2):
    return [
        EditorDirective(role="SOURCE", designator="J1", p_net=net, voltage=voltage),
        EditorDirective(role="SINK", designator="J2", p_net=net, current=current),
    ]


def _run(owner, *, pcb=None, settings=None, directives=None, **kw):
    if pcb is None:
        pcb = owner.extracted.pcbdoc_path
    if settings is None:
        settings = L.SolveSettings()
    settings.apply_to_modules()
    w = sw._SolveWorker(pcb, settings,
                        editor_directives=_directives() if directives is None else directives,
                        loaded_project=owner, **kw)
    done, failed = [], []
    w.finished_ok.connect(lambda *arg: done.append(arg))
    w.failed.connect(failed.append)
    w.run()
    assert not failed, failed
    assert len(done) == 1
    assert not done[0][1].get("mesh_failed")
    return done[0]


@pytest.fixture
def reads(monkeypatch):
    calls = []
    original = solve_subprocess.load_per_net_geometry

    def load(loaded, key, **kw):
        out = original(loaded, key, **kw)
        calls.append((loaded.extracted, key, kw, out))
        return out

    monkeypatch.setattr(solve_subprocess, "load_per_net_geometry", load)
    return calls


def test_repeat_uses_original_owner_private_list_and_new_physics(board, reads, monkeypatch):
    inputs = []
    solve = L.solve_problem_adaptive

    def record(*args, **kw):
        inputs.append(kw.get("per_net_layers"))
        return solve(*args, **kw)

    monkeypatch.setattr(L, "solve_problem_adaptive", record)
    before = pickle.dumps(board)
    first, _, owner = _run(board)
    assert owner is board and reads[0][0] is owner.extracted
    assert weakref.ref(board)() is owner and hash(board) == object.__hash__(board)
    assert sw._last_copper.owner() is board
    assert pickle.dumps(board) == before
    assert isinstance(inputs[0], list) and len(inputs[0]) >= 3
    original = tuple(inputs[0])
    inputs[0].clear()
    second, _, owner2 = _run(owner, directives=_directives(voltage=1.2, current=0.1))
    assert len(reads) == 1 and owner2 is owner
    assert isinstance(inputs[1], list) and inputs[1] is not inputs[0]
    assert all(g is cached for g, cached in zip(inputs[1], original, strict=True))
    assert first.layer_solutions and second.layer_solutions
    assert not np.array_equal(first.layer_solutions[0].potentials[0],
                              second.layer_solutions[0].potentials[0])
    other, _, _ = _run(owner, directives=_directives("Q"))
    assert len(reads) == 1
    assert all(a is b for a, b in zip(inputs[2], original, strict=True))
    assert inputs[2] is not inputs[1]
    assert other.problem.layers[0].name != first.problem.layers[0].name
    monkeypatch.setattr(sw, "_last_copper", None)
    control, _, _ = _run(owner, directives=_directives("Q"))
    assert len(reads) == 2
    assert np.array_equal(control.layer_solutions[0].potentials[0],
                          other.layer_solutions[0].potentials[0])


def test_what_if_is_private_and_cannot_replace_base(board, reads):
    _run(board)
    entry = sw._last_copper
    via = AddedVia(x_mm=2.0, y_mm=0.5, net="P", layer_start=1,
                   layer_end=32, diameter_mm=0.5, hole_diameter_mm=0.2)
    for item in (via, replace(via, x_mm=2.5)):
        _, md, pristine = _run(board, added_vias=[item], write_solve_cache=False)
        assert md[METADATA_KEY]["count"] == 1
        assert reads[-1][0].vias[-1].center.x == item.x_mm
        bottom = next(g for g in md["all_copper"] if g["layer_id"] == 32)
        x = bottom["polygons"][0]["exterior"][:, 0]
        assert (x.min() + x.max()) / 2 == pytest.approx(item.x_mm)
        assert not reads[-1][2]["write_cache"]
        assert pristine is board and sw._last_copper is entry
    _run(board, write_solve_cache=False)
    _run(board)
    assert len(reads) == 3 and not board.extracted.vias
    assert sw._last_copper is entry


def test_bypass_edits_reload_and_no_key(board, reads, monkeypatch):
    _run(board)
    entry = sw._last_copper
    _run(board, stackup_overrides={1: 0.07})
    assert len(reads) == 1 and sw._last_copper is entry
    _run(board, copper_names=[CopperName((5.5, 0.5), 1, "Island")])
    assert reads[-1][0].nets[-1].name == "Island"
    _run(board, use_design_cache=False, refresh_design_cache=True)
    assert not reads[-1][2]["read_cache"]
    with monkeypatch.context() as m:
        m.setattr(sw._SolveWorker, "_per_net_geometry_key", lambda *_: None)
        _run(board)
    assert reads[-1][1] is None
    assert sw._last_copper is entry
    _run(board)
    assert len(reads) == 4


def test_full_solve_cache_then_design_info_restores_new_owner(board, reads):
    from fypa.editor_directives import apply_editor_directives
    assert not apply_editor_directives(board, _directives())
    pcb = board.extracted.pcbdoc_path
    cli._save_cached_design_info(pcb, cli._design_info_fingerprint(pcb, pcb),
                                 board, pcbdoc_path=pcb)
    _run(board, directives=[])
    with cli._solve_cache_path(pcb, pcb).open("rb") as f:
        assert pickle.load(f) == cli._SPLIT_CACHE_MARKER
    _, _, absent = _run(None, pcb=pcb, directives=[], try_solve_cache_first=True)
    assert absent is None and len(reads) == 1
    _, _, restored = _run(None, pcb=pcb, directives=[])
    assert restored is not board and restored.extracted is not board.extracted
    assert len(reads) == 2 and sw._last_copper.owner() is restored
    _run(restored, directives=[])
    assert len(reads) == 2


def test_retire_snapshot_with_owner_and_preserve_replacement(board):
    one = L.clone_loaded_for_edit(board)
    _run(one)
    prior = weakref.ref(one)
    assert sw._last_copper.owner() is one
    two = L.clone_loaded_for_edit(board)
    _run(two)
    del one
    gc.collect()
    assert prior() is None and sw._last_copper.owner() is two
    other = weakref.ref(two)
    shapes = [weakref.ref(g.shape) for g in sw._last_copper.layers]
    del two
    gc.collect()
    assert other() is None and sw._last_copper is None
    assert all(r() is None for r in shapes)


def test_size_grid_backend_and_path_controls(board, reads, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(sw, "_COPPER_BUDGET", 0)
        _run(board)
        assert sw._last_copper is None
    _run(board)
    monkeypatch.setenv("FYPA_FUSE_BACKEND", "shapely")
    _run(board)
    _run(board, settings=L.SolveSettings(micro_scale=True))
    board.extracted.pcbdoc_path.write_bytes(b"new fingerprint, same instance")
    _run(board)
    assert len(reads) == 5


def test_same_nets_moved_via_requires_new_geometry(board, reads):
    via = RawVia(Pt2D(2, 0.5), 0.5, 0.2, 1, 32, 0)
    board.extracted = replace(board.extracted, vias=(via,))
    e = board.extracted
    pcb = e.pcbdoc_path
    cli._save_per_net_geometry(cli._per_net_geometry_cache_path(pcb, pcb),
                               cli._per_net_geometry_fingerprint(e),
                               build_per_net_geometry_layers(e), e)
    _run(board)
    board.extracted = replace(e, vias=(replace(via, center=Pt2D(2.5, 0.5)),))
    assert cli._per_net_geometry_fingerprint(board.extracted) == reads[0][1][1]
    _, md, _ = _run(board)
    assert len(reads) == 1
    bottom = next(g for g in md["all_copper"] if g["layer_id"] == 32)
    x = bottom["polygons"][0]["exterior"][:, 0]
    assert (x.min() + x.max()) / 2 == pytest.approx(2.5)


def test_exception_and_cancel_do_not_publish(board, monkeypatch):
    def fail(*args, **kw):
        raise ValueError("deliberately fail solve")

    w = sw._SolveWorker(board.extracted.pcbdoc_path, L.SolveSettings(),
                        loaded_project=board, editor_directives=_directives())
    errors = []
    w.failed.connect(errors.append)
    with monkeypatch.context() as m:
        m.setattr(L, "solve_problem_adaptive", fail)
        w.run()
    assert errors and "deliberately fail" in errors[0] and sw._last_copper is None
    cancel = False

    def after_lean(status):
        nonlocal cancel
        if "converting result" in status:
            cancel = True

    w.stage_changed.connect(after_lean)
    monkeypatch.setattr(w, "_cancel_requested", lambda: cancel)
    w.run()
    assert cancel and len(errors) == 1 and sw._last_copper is None

def test_conductance_refreshes_even_on_same_geometry(board, reads):
    first, _, owner = _run(board)
    warmer = L.SolveSettings(temperature_c=70.0)
    second, _, _ = _run(owner, settings=warmer)
    assert len(reads) == 1
    assert second.problem.layers[0].conductance < first.problem.layers[0].conductance
    sw._last_copper = None
    control, _, _ = _run(owner, settings=warmer)
    assert control.problem.layers[0].conductance == second.problem.layers[0].conductance
    assert np.array_equal(control.layer_solutions[0].potentials[0],
                          second.layer_solutions[0].potentials[0])


def test_unhashable_owner_and_precision_guard(board):
    import shapely

    class Unhashable:
        __hash__ = None
        extracted = board.extracted

    owner = Unhashable()
    layers = build_per_net_geometry_layers(owner.extracted)
    cached = sw._capture_copper(owner, (), layers)
    assert cached is not None and cached.owner() is owner
    precise = replace(layers[0], shape=shapely.set_precision(layers[0].shape, 0.001))
    assert sw._capture_copper(owner, (), [precise]) is None
    assert sw._capture_copper(object(), (), layers) is None


def test_solve_fallback_never_becomes_an_all_net_snapshot(board, reads, monkeypatch):
    missing = board.extracted.pcbdoc_path.with_suffix(".missing")
    monkeypatch.setattr(cli, "_per_net_geometry_cache_path", lambda *_: missing)
    _run(board)
    assert reads[0][-1] is None and sw._last_copper is None
    _run(board, directives=_directives("Q"))
    assert len(reads) == 2 and sw._last_copper is None

def test_queued_worker_passes_pristine_owner_across_real_threads(board, reads):
    from PySide6.QtCore import QEventLoop, QObject, QTimer, Slot

    class Receiver(QObject):
        def __init__(self):
            super().__init__()
            self.owner = None
            self.error = None

        @Slot(object, object, object)
        def result(self, sol, metadata, loaded):
            self.owner = loaded

        @Slot(str)
        def failed(self, error):
            self.error = error

    owner = board
    for current in (0.1, 0.2):
        settings = L.SolveSettings()
        settings.apply_to_modules()
        worker = sw._SolveWorker(owner.extracted.pcbdoc_path, settings,
                                 editor_directives=_directives(current=current),
                                 loaded_project=owner)
        result = Receiver()
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        worker.finished_ok.connect(result.result)
        worker.failed.connect(result.failed)
        worker.finished.connect(loop.quit)
        timer.start(15000)
        worker.start()
        loop.exec()
        assert worker.wait(15000) and not result.error, result.error
        assert result.owner is board
        owner = result.owner
    assert len(reads) == 1

def test_forced_reload_uses_new_owner_and_does_not_serve_previous(board, reads, monkeypatch):
    _run(board)
    pcb = board.extracted.pcbdoc_path
    incoming = pickle.loads(pickle.dumps(board))
    visits, saves = [], []

    def extracted(path, **kwargs):
        visits.append((path, kwargs["read_cache"]))
        return incoming

    def write_now(path, owner, pcbdoc_path=None):
        saves.append(owner)
        cli._save_cached_design_info(path, cli._design_info_fingerprint(path, pcbdoc_path),
                                     owner, pcbdoc_path=pcbdoc_path)

    monkeypatch.setattr(L, "load_project", extracted)
    monkeypatch.setattr(cli, "save_cached_design_info_in_background", write_now)
    _, _, restored = _run(None, pcb=pcb, use_design_cache=False, refresh_design_cache=True)
    assert visits == [(pcb, False)] and saves == [incoming] and restored is incoming
    assert len(reads) == 2 and not reads[1][2]["read_cache"]
    _run(restored)
    assert len(reads) == 3 and sw._last_copper.owner() is incoming
    _run(restored)
    assert len(reads) == 3


def test_mesh_failed_stub_does_not_publish(board, reads, monkeypatch):
    from pdnsolver.mesh import MeshingException

    def fail(*args, **kwargs):
        raise MeshingException("intentional mesh failure", layer_index=0, geom_index=0)

    monkeypatch.setattr(L, "solve_problem_adaptive", fail)
    worker = sw._SolveWorker(board.extracted.pcbdoc_path, L.SolveSettings(),
                            loaded_project=board, editor_directives=_directives())
    done, errors = [], []
    worker.finished_ok.connect(lambda sol, md, ld: done.append(md))
    worker.failed.connect(errors.append)
    worker.run()
    assert not errors and done[0]["mesh_failed"]
    assert len(reads) == 1 and sw._last_copper is None


def test_actual_viewer_rerun_passes_same_owner(board, qapp, reads, monkeypatch, tmp_path):
    from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QSettings, QTimer
    from PySide6.QtWidgets import QMessageBox
    from PySide6 import QtCore
    from fypa.viewer.window import PdnViewer

    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    monkeypatch.setattr(QtCore, "QSettings", lambda *a: QSettings(
        str(tmp_path / "preferences.ini"), QSettings.Format.IniFormat))
    notices = []

    def reject(*args, **kwargs):
        notices.append(str(args[1:]))
        return QMessageBox.StandardButton.Ok

    for method in ("critical", "warning", "information", "question", "exec"):
        monkeypatch.setattr(QMessageBox, method, reject)
    sol, md, owner = _run(board)
    viewer = PdnViewer(sol, metadata=md, initial_settings=L.SolveSettings(),
                       loaded_project=owner)
    try:
        assert viewer._loaded_project is board
        viewer._solve_setup_or_none = lambda: (_directives("Q"), [])
        viewer._on_rerun_solver()
        worker = viewer._solve_worker
        assert worker._loaded_project is board
        assert not worker._stackup_overrides
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        worker.finished.connect(loop.quit)
        timer.start(15000)
        if worker.isRunning():
            loop.exec()
        qapp.processEvents()
        assert not notices, notices
        assert viewer._loaded_project is board and viewer.solution is not sol
        assert viewer.solution.problem.layers[0].name != sol.problem.layers[0].name
        assert len(reads) == 1 and sw._last_copper.owner() is board
    finally:
        active = getattr(viewer, "_solve_worker", None)
        if active is not None and active.isRunning():
            active.wait(15000)
        qapp.processEvents()
        viewer._shutdown_copper_layers()
        qapp.removeEventFilter(viewer)
        viewer.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

def test_memory_pressure_uses_existing_snapshot_once_then_drops_it(board, reads, monkeypatch):
    _run(board)
    assert sw._last_copper is not None
    monkeypatch.setattr(solver, "_available_memory", lambda: (2 << 30) - 1)
    _run(board)
    assert len(reads) == 1 and sw._last_copper is None
    _run(board)
    assert len(reads) == 2 and sw._last_copper is None
    monkeypatch.setattr(solver, "_available_memory", lambda: 2 << 30)
    _run(board)
    assert len(reads) == 3 and sw._last_copper is not None


@pytest.mark.parametrize("warm", [True, False])
def test_headroom_rechecked_when_packaging_finishes(board, monkeypatch, warm):
    if warm:
        _run(board)
        assert sw._last_copper is not None
    original = L.solve_problem_adaptive

    def solve(*args, **kwargs):
        result = original(*args, **kwargs)
        monkeypatch.setattr(solver, "_available_memory", lambda: 0)
        return result

    monkeypatch.setattr(L, "solve_problem_adaptive", solve)
    _run(board)
    assert sw._last_copper is None


def test_overlay_hit_rebuilds_labels_and_quality_from_the_live_solve(board, reads, monkeypatch):
    board.premerge_primitive_nets = {"pads": {0: 1}}
    _, old, _ = _run(board)
    entry = sw._last_copper
    assert entry.overlays.pads and entry.overlays.hover
    old["pads"][0]["outline"].clear()
    old["all_copper"][0]["polygons"][0]["exterior"][:] = np.nan
    old["premerged_copper"][0]["net"] = "edited"
    old["premerged_copper"][0]["polygons"][0]["exterior"][:] = np.nan

    def unexpected(*args, **kw):
        pytest.fail("Recomputed unchanged viewer inputs")

    settings = L.SolveSettings(quality="draft", temperature_c=75.0)
    directives = _directives("Q", voltage=1.2, current=0.1)
    with monkeypatch.context() as m:
        m.setattr(L, "_batch_pad_outer_shapes", unexpected)
        m.setattr(L, "_premerged_layers", unexpected)
        _, replay, _ = _run(board, settings=settings, directives=directives)
    assert sw._last_copper is entry and len(reads) == 1
    assert replay["mesher_config"]["quality"] == "draft"
    assert old["mesher_config"]["quality"] == "standard"
    assert replay["directives"] != old["directives"]
    sw._last_copper = None
    _, fresh, _ = _run(board, settings=settings, directives=directives)
    for key in ("pads", "premerged_copper", "all_copper", "directives", "mesher_config"):
        assert pickle.dumps(replay[key], 5) == pickle.dumps(fresh[key], 5)


def test_cancelled_replay_cannot_publish_changed_hover_mapping(board, monkeypatch):
    board.premerge_primitive_nets = {"pads": {0: 1}}
    _run(board)
    entry = sw._last_copper
    hover = entry.overlays.hover
    board.premerge_primitive_nets["pads"][0] = 2
    interrupted = []
    original = L.build_solve_metadata

    def cancel_after_packaging(*a, **kw):
        data = original(*a, **kw)
        interrupted.append(data["premerged_copper"][0]["net"])
        return data

    worker = sw._SolveWorker(board.extracted.pcbdoc_path, L.SolveSettings(),
                             loaded_project=board, editor_directives=_directives())
    events = []
    worker.finished_ok.connect(lambda *args: events.append("completed"))
    worker.failed.connect(events.append)
    with monkeypatch.context() as m:
        m.setattr(L, "build_solve_metadata", cancel_after_packaging)
        m.setattr(worker, "_cancel_requested", lambda: bool(interrupted))
        worker.run()
    assert interrupted == ["GND"] and not events
    assert sw._last_copper is entry and entry.overlays.hover is hover
    _, edited, _ = _run(board)
    assert edited["premerged_copper"][0]["net"] == "GND"
    assert sw._last_copper is entry and entry.overlays.hover is hover
    board.premerge_primitive_nets["pads"][0] = 1
    _, restored, _ = _run(board)
    assert restored["premerged_copper"][0]["net"] == "Q"


@pytest.mark.parametrize("write", (False, True))
def test_thickness_borrows_only_pristine_xy_and_rebinds_conductance(board, reads, write):
    base, _, _ = _run(board)
    entry = sw._last_copper
    assert entry is not None
    initial_sigma = base.problem.layers[0].conductance
    updated, md, _ = _run(board, stackup_overrides={1: 0.07}, write_solve_cache=write)
    assert len(reads) == 1
    assert updated.problem.layers[0].conductance == pytest.approx(2 * initial_sigma)
    assert md["stackup_overrides"] == {1: 0.07}
    assert sw._last_copper is entry
    original, _, _ = _run(board)
    assert original.problem.layers[0].conductance == initial_sigma
    assert len(reads) == 1
    direct, _, _ = _run(board, stackup_overrides={1: 0.07}, use_design_cache=False)
    assert not reads[-1][2]["read_cache"]
    assert direct.problem.layers[0].conductance == updated.problem.layers[0].conductance
    for expected, actual in zip(direct.layer_solutions, updated.layer_solutions, strict=True):
        for before, after in zip(expected.potentials, actual.potentials, strict=True):
            np.testing.assert_allclose(before, after, rtol=1e-10, atol=1e-12)
    assert sw._last_copper is entry


def test_what_if_without_a_base_snapshot_never_publishes(board, reads):
    _run(board, write_solve_cache=False)
    assert sw._last_copper is None
    assert len(reads) == 1 and not reads[0][2]["write_cache"]
    _, md, _ = _run(board, stackup_overrides={1: 0.07},
                    copper_names=[CopperName((5.5, 0.5), 1, "Island")],
                    write_solve_cache=False)
    assert reads[-1][0].nets[-1].name == "Island"
    assert reads[-1][0].stackup[0].copper_thickness_mm == 0.07
    assert md["stackup_overrides"] == {1: 0.07}
    assert not reads[-1][2]["write_cache"] and sw._last_copper is None
