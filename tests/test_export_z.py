"""``FYPA.py export-z``: the Impedance tab's AC analysis without a window,
written as Touchstone Z parameters plus a port map, on the synthetic board
of the AC viewer tests (a plane pair, a regulator, loads U5 and U9)."""
from __future__ import annotations

import json
import os
import types
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("PySide6")
pytest.importorskip("matplotlib")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from fypa.acpdn.exports import touchstone_z, write_touchstone_z  # noqa: E402
from fypa.project_file import ProjectFile  # noqa: E402
from tests.test_acpdn_viewer import _board, _directives  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def ac(qapp):
    from fypa.viewer.headless_ac import HeadlessAc
    return HeadlessAc(None, {"directives": _directives()},
                      types.SimpleNamespace(extracted=_board()), ProjectFile())


def _read_z(text: str, n: int) -> tuple[list[str], np.ndarray]:
    """Port names and the Z matrices of a ``# Hz Z RI`` file."""
    ports = [ln.split("=", 1)[1].strip() for ln in text.splitlines()
             if ln.startswith("! Port[")]
    nums = [float(x) for ln in text.splitlines()
            if ln.strip() and not ln.startswith(("!", "#")) for x in ln.split()]
    rows = np.array(nums).reshape(-1, 1 + 2 * n * n)
    z = rows[:, 1::2] + 1j * rows[:, 2::2]
    return ports, z.reshape(-1, n, n)


def test_rails_come_from_the_directives(ac):
    assert "+3V3" in ac.rails()


def test_lumped_export_has_the_shared_node_as_transfer(ac, tmp_path):
    res = ac.analyse_rail("+3V3", "lumped")
    assert [cv.probe.name for cv in res.curves] == ["U5", "U9"]
    ts, ports = write_touchstone_z(res, tmp_path / "rail.txt")
    assert ts.name == "rail.s2p" and ports.name == "rail.ports.json"  # extension set
    names, z = _read_z(ts.read_text(encoding="utf-8"), 2)
    assert names == ["U5", "U9"]
    # One node: the transfer impedance is the rail's own, not zero.
    assert np.allclose(z[:, 0, 1], z[:, 1, 0])
    assert np.all(np.abs(z[:, 0, 1]) > 0)
    assert np.allclose(np.abs(z[0, 0, 1]), np.abs(z[0, 0, 0]), rtol=0.05)
    doc = json.loads(ports.read_text(encoding="utf-8"))
    assert doc["rail"] == "+3V3" and doc["level"] == "lumped"
    assert [p["designator"] for p in doc["ports"]] == ["U5", "U9"]
    assert [p["port"] for p in doc["ports"]] == [1, 2]


def test_quasi_export_is_position_dependent(ac):
    res = ac.analyse_rail("+3V3", "quasi")
    assert res.level == "quasi" and res.transfer is not None
    text, ext = touchstone_z(res)
    assert ext == ".s2p"
    _names, z = _read_z(text, 2)
    i = int(np.argmin(abs(res.freqs_hz - 30e6)))
    # Reciprocal, and the two loads see different impedances on the plane.
    assert np.allclose(z[i, 0, 1], z[i, 1, 0], rtol=1e-6)
    assert not np.isclose(abs(z[i, 0, 0]), abs(z[i, 1, 1]), rtol=1e-3)


def test_unknown_case_and_level_are_refused(ac):
    with pytest.raises(ValueError, match="no case"):
        ac.analyse_rail("+3V3", "lumped", "nope")
    with pytest.raises(ValueError, match="level"):
        ac.analyse_rail("+3V3", "fem")


def test_export_z_is_a_cli_command():
    from fypa.cli import _DISPATCH, _build_parser
    assert "export-z" in _DISPATCH
    args = _build_parser().parse_args(
        ["export-z", "s.pkl", "out.s2p", "--rail", "+3V3", "--level", "quasi"])
    assert args.rail == "+3V3" and args.level == "quasi" and args.case is None
    assert args.source.name == "s.pkl"


def test_export_z_finds_the_solve(tmp_path, monkeypatch):
    """A design finds its last solve in FYPA's cache (what the viewer
    writes); a .fypa its own solve; a pickle is taken as given."""
    import fypa.cli as cli
    from fypa.project_file import ProjectFile

    cache = tmp_path / "cache"
    cache.mkdir()
    keys = []

    def fake_cache(prj, pcb=None):
        keys.append((Path(prj).name, Path(pcb).name if pcb else None))
        return cache / "solve.pkl"

    monkeypatch.setattr(cli, "_solve_cache_path", fake_cache)
    board = tmp_path / "board.kicad_pcb"
    board.write_text("", encoding="utf-8")
    (tmp_path / "board.kicad_pro").write_text("", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="No solve of board.kicad_pcb"):
        cli._export_z_solution(board, None)
    (cache / "solve.pkl").write_bytes(b"")
    assert cli._export_z_solution(board, None) == (cache / "solve.pkl", None)
    # A .kicad_pro means its board, as everywhere else in FYPA.
    assert cli._export_z_solution(tmp_path / "board.kicad_pro", None)[0] == cache / "solve.pkl"
    assert keys[-1] == ("board.kicad_pcb", "board.kicad_pcb")
    pkl = tmp_path / "given.pkl"
    pkl.write_bytes(b"")
    assert cli._export_z_solution(pkl, None) == (pkl, None)
    proj = ProjectFile()
    proj.solve_pickle = str(pkl)
    fp = tmp_path / "board.fypa"
    proj.save(fp)
    sol, loaded = cli._export_z_solution(fp, None)
    assert sol == pkl and loaded is not None
    with pytest.raises(FileNotFoundError, match="Not found"):
        cli._export_z_solution(tmp_path / "missing.PrjPcb", None)


def test_export_z_joint_and_board_only_cli(tmp_path, monkeypatch, ac, capsys):
    import fypa.cli as cli
    import fypa.viewer.headless_ac as headless

    saved = tmp_path / "solution.pkl"
    saved.touch()
    monkeypatch.setattr(cli, "_load_solution_pickle", lambda *a, **kw:
                        (None, {"prjpcb_path": str(saved)}))
    monkeypatch.setattr(cli, "load_design_info", lambda *a, **kw: None)
    monkeypatch.setattr(headless, "HeadlessAc", lambda *a: ac)
    args = ["export-z", str(saved), str(tmp_path / "rail.txt"), "--rail", "+3V3"]
    parser = cli._build_parser()

    def run(*options):
        return cli.do_export_z(parser.parse_args([*args, *options]))

    ts = tmp_path / "rail.s2p"
    ports = tmp_path / "rail.ports.json"
    for collision in (ts, ports):
        assert run("--bank-currents", str(collision)) == 2
        assert "separate path" in capsys.readouterr().err
        assert not collision.exists()
    banks = tmp_path / "banks.csv"
    assert run("--bank-currents", str(banks), "--excite-port", "2") == 0
    assert "port 2 U9" in banks.read_text(encoding="utf-8")
    assert ts.exists()
    assert json.loads(ports.read_text(encoding="utf-8"))["model"] == "joint"
    assert run("--board-only") == 0
    doc = json.loads(ports.read_text(encoding="utf-8"))
    assert doc["model"] == "board_only" and doc["reference_plane"] == "pad"
    assert run("--board-only", "--reference-plane", "die") == 2
    assert "plane or pad" in capsys.readouterr().err
