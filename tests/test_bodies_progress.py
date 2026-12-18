"""Loading the 3D bodies: parallel conversion, progress and its toast card."""

import concurrent.futures
import os
from types import SimpleNamespace as NS

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp):
    from PySide6.QtWidgets import QMainWindow
    from fypa.viewer.toast import ToastBar

    win = QMainWindow()
    win.resize(800, 600)
    win.show()
    bar = ToastBar(win)
    yield win, bar
    win.close()
    win.deleteLater()


def _wait(ms):
    from PySide6.QtTest import QTest
    QTest.qWait(ms)


def test_progress_card_updates_in_place_and_ends_as_a_message(window):
    win, bar = window
    bar.progress("job", "Working: 0 / 4", 0, 4)
    card = bar._progress["job"]
    assert card.isVisible() and card.bar.isVisible()
    assert card.bar.maximum() == 4
    width = card.width()
    bar.progress("job", "Working: 3 / 4", 3, 4)
    assert bar._progress["job"] is card and card.bar.value() == 3
    assert card.width() == width  # the count going up does not resize it
    bar.progress("job", "Busy…")
    assert card.bar.maximum() == 0  # no count: a busy bar
    bar.end_progress("job", "Done.", 5000)
    assert "job" not in bar._progress
    assert card.isVisible() and card.label.text() == "Done."
    assert not card.bar.isVisible() and card.timer.isActive()


def test_a_short_message_after_a_long_one_gets_a_narrow_card(window):
    win, bar = window
    bar.showMessage("A long message that wraps onto more than one line of the card, "
                    "as wide as a card's text goes.")
    wide = bar._status.width()
    bar.showMessage("Saved")
    assert bar._status.width() < wide / 2
    bar.progress("job", "Working…")
    bar.end_progress("job", "Done.")
    assert all(t.width() < wide for t in bar._extra if t.isVisible())


def test_progress_card_waits_its_delay_and_a_quick_job_shows_nothing(qapp, window):
    win, bar = window
    bar.progress("quick", "Working…", delay_ms=200)
    card = bar._progress["quick"]
    assert not card.isVisible()
    bar.end_progress("quick", "Done.")
    assert not any(t.isVisible() for t in bar._extra)
    bar.progress("slow", "Working…", delay_ms=50)
    _wait(150)
    assert bar._progress["slow"].isVisible()
    # A failure is told even when the job ended within the delay.
    bar.progress("fails", "Working…", delay_ms=10000)
    bar.end_progress("fails", "It failed.", always=True)
    assert any(t.isVisible() and t.label.text() == "It failed." for t in bar._extra)


def test_closed_progress_card_stays_closed_until_its_job_ends(window):
    win, bar = window
    bar.progress("job", "Working: 1 / 4", 1, 4)
    card = bar._progress["job"]
    bar._close(card)  # the × button
    bar.progress("job", "Working: 2 / 4", 2, 4)
    assert "job" not in bar._progress and bar.progress_text("job") == ""
    bar.end_progress("job", "Done.")
    assert not any(t.isVisible() for t in bar._extra)
    bar.progress("job", "Working again")
    assert bar.progress_text("job") == "Working again"


def test_prefetch_reports_each_conversion_and_stops_when_told(monkeypatch, tmp_path):
    from fypa.viewer import step_model

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))
    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor",
                        lambda max_workers, mp_context: concurrent.futures.ThreadPoolExecutor(1))
    tri = (np.array([[0.0, 0, 0], [1, 0, 0], [0, 1, 0]]), np.array([[0, 1, 2]]), None)

    def convert(data, label, *_):
        if b"bad" in data:
            raise step_model.StepReadError("bad")
        return tri

    monkeypatch.setattr(step_model, "_convert_arrays", convert)
    step_model.cache_clear()
    files = []
    for name in ("a", "b", "bad"):
        f = tmp_path / f"{name}.step"
        f.write_bytes(b"ISO-10303-21;" + name.encode())
        files.append(f)
    seen = []
    done = step_model.prefetch(files + files[:1], on_progress=lambda d, n: seen.append((d, n)))
    assert done == 2
    assert seen == [(0, 3), (1, 3), (2, 3), (3, 3)]  # the failure counts as finished

    step_model.cache_clear()
    for f in files:
        f.write_bytes(f.read_bytes() + b"2")

    class Stop(Exception):
        pass

    def stop(d, n):
        if d:
            raise Stop

    with pytest.raises(Stop):
        step_model.prefetch(files, on_progress=stop)
    step_model.cache_clear()


def _board(tmp_path, n):
    (tmp_path / "cap.step").touch()
    recs = [NS(component_index=i, source="kicad model", model="cap.step",
               model_transform=(0.0,) * 6 + (1.0,) * 3) for i in range(n)]
    parts = [NS(designator=f"C{i}", layer_name="TOP", rotation_deg=0.0,
                center=NS(x=float(i), y=0.0)) for i in range(n)]
    return NS(component_bodies=recs, pcb_components=parts,
              pcbdoc_path=tmp_path / "board.kicad_pcb")


def test_component_meshes_reads_each_model_once_and_reports(monkeypatch, tmp_path):
    from fypa.viewer import component_models as models
    from fypa.viewer.step_model import Mesh

    mesh = Mesh(np.array([[0.0, 0, 0], [1, 0, 1], [0, 1, 1]]), np.array([[0, 1, 2]]))
    reads, prefetched = [], []
    monkeypatch.setattr(models, "read_step", lambda s: reads.append(s) or mesh)
    monkeypatch.setattr(models, "prefetch",
                        lambda sources, on_progress: prefetched.append(list(sources)))
    seen = []
    out = models.component_meshes({}, _board(tmp_path, 3), lambda *a: seen.append(a))
    assert sorted(out) == ["C0", "C1", "C2"] and not any(a for *_, a in out.values())
    assert len(reads) == 1  # the three share one model
    assert len(prefetched) == 1 and len(prefetched[0]) == 3
    assert seen == [("place", 0, 3), ("place", 1, 3), ("place", 2, 3), ("place", 3, 3)]

    def cancel(stage, done, total):
        if done == 1:
            raise models.Cancelled

    with pytest.raises(models.Cancelled):
        models.component_meshes({}, _board(tmp_path, 3), cancel)


def test_bodies_toast_texts():
    from fypa.viewer.board_scene import bodies_done_text, bodies_progress_text

    assert bodies_progress_text("convert", 3, 40) == "Converting new 3D models: 3 / 40"
    assert bodies_progress_text("place", 10, 300) == "Placing 3D bodies: 10 / 300"
    assert "reading the design" in bodies_progress_text("design", 0, 0)
    assert bodies_done_text({"R1": ("top", None, False)}) == "Loaded 1 3D body."
    assert bodies_done_text({"R1": ("top", None, False), "R2": ("top", None, True)}) == (
        "Loaded 2 3D bodies (1 approximate: no model found).")
