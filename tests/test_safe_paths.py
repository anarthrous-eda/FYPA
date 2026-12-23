"""Paths that come from a design or project file."""
import json
from types import SimpleNamespace

import pytest

from fypa.project_file import ProjectFile
from fypa.safe_paths import (
    OtherComputerError,
    base_name,
    file_name,
    is_inside,
    network_share,
    on_other_share,
    without_folders,
)
from fypa.whatif import WhatIfScenario


@pytest.mark.parametrize("path, share", [
    (r"\\srv\boards\a.SchDoc", "//srv/boards"),
    ("//SRV/Boards/a", "//srv/boards"),
    (r"\/srv\boards\a", "//srv/boards"),
    (r"\\?\UNC\srv\boards\a", "//srv/boards"),
    (r"\\srv@80\x\a", "//srv@80/x"),
    ("  \\\\srv\\x\\a", "//srv/x"),
])
def test_network_share_is_found_however_it_is_written(path, share):
    assert network_share(path) == share


@pytest.mark.parametrize("path", [
    "", None, "a.SchDoc", r"..\shared\a.SchDoc", r"D:\boards\a", "/home/a", r"\a"])
def test_local_paths_have_no_share(path):
    assert network_share(path) is None


def test_device_paths_count_as_another_computer():
    for path in (r"\\?\C:\a", r"\\.\pipe\a", r"\??\UNC\srv\x\a"):
        assert on_other_share(path, r"C:\boards\b.PrjPcb"), path


def test_a_design_on_a_server_may_use_its_own_share():
    assert not on_other_share(r"\\srv\boards\lib\a", r"\\SRV\boards\b\b.PrjPcb")
    assert on_other_share(r"\\other\boards\a", r"\\srv\boards\b\b.PrjPcb")


def test_project_file_that_names_another_computer_is_refused(tmp_path):
    path = tmp_path / "a.fypa"
    ProjectFile().save(path)
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["prjpcb_path"] = r"\\srv\boards\a.PrjPcb"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(OtherComputerError) as e:
        ProjectFile.load(path)
    assert e.value.share == "//srv/boards"
    ProjectFile.load(path, allow_shares=True)    # the user said yes


def test_is_inside_follows_dots(tmp_path):
    assert is_inside(tmp_path / "a" / "b", tmp_path)
    assert not is_inside(tmp_path / "a" / ".." / ".." / "b", tmp_path)
    assert not is_inside(tmp_path, None)


@pytest.mark.parametrize("text", ["../x", r"..\x", r"\\srv\x", "a/b", "C:x", "CON", "nul.txt"])
def test_file_name_is_one_plain_name(text):
    name = file_name(text)
    assert not set(name) & set('/\\:') and name.upper() not in ("CON", "NUL.TXT")
    assert not name.startswith(".")


def test_scenario_id_from_a_file_is_never_a_path():
    good = WhatIfScenario.from_dict({"id": "0123456789ab", "name": "a"})
    assert good.id == "0123456789ab"
    for bad in ("../../x", r"C:\x", "", None, "0123456789AB"):
        s = WhatIfScenario.from_dict({"id": bad, "name": "a"})
        assert len(s.id) == 12 and s.id.isalnum()


def test_scenario_results_are_copied_only_from_own_folders(tmp_path):
    from fypa.viewer.whatif_panel import _WhatIfMixin

    project, away = tmp_path / "p", tmp_path / "away"
    project.mkdir()
    away.mkdir()
    for folder in (project, away):
        (folder / "r.pkl").write_bytes(b"result")

    def saved(source):
        s = WhatIfScenario.from_dict(
            {"id": "0123456789ab", "name": "a", "result_pickle": str(source)})
        host = SimpleNamespace(_whatifs=[s], _project_path=None,
                               _whatif_results_dir=lambda: project)
        return _WhatIfMixin._whatifs_for_save(host, project / "b.fypa")[0]

    assert saved(away / "r.pkl")["result_pickle"] is None
    assert not (project / "b_whatifs").exists()
    copied = project / "b_whatifs" / "0123456789ab.pkl"
    assert saved(project / "r.pkl")["result_pickle"] == str(copied)
    assert copied.read_bytes() == b"result"


def test_saving_removes_the_results_of_deleted_scenarios(tmp_path):
    from fypa.viewer.whatif_panel import _WhatIfMixin

    folder = tmp_path / "b_whatifs"
    folder.mkdir()
    ids = ["0123456789ab", "ba9876543210"]
    for i in ids:
        (folder / f"{i}.pkl").write_bytes(b"")
    host = SimpleNamespace(_whatifs=[SimpleNamespace(id=ids[1])],
                           _whatif_deleted={ids[0]})
    _WhatIfMixin._whatif_drop_deleted_results(host, tmp_path / "b.fypa")
    assert [p.stem for p in folder.iterdir()] == [ids[1]]


@pytest.mark.parametrize("text, short", [
    (r"Couldn't read C:\Users\Ann Lee\my boards\x y.PcbDoc (bad)",
     "Couldn't read x y.PcbDoc (bad)"),
    ("/home/a b/c.kicad_pcb: failed", "c.kicad_pcb: failed"),
    (r"\\srv\share\a\b.pkl", "b.pkl"),
    ("No log at /x/y (z) and /q/r/s.txt", "No log at y (z) and s.txt"),
    ("3/4 of a mm, 1.2 V/ns, see https://a/b/c", None),
])
def test_without_folders(text, short):
    assert without_folders(text) == (text if short is None else short)


def test_base_name_reads_either_system():
    assert base_name(r"C:\a\b.PrjPcb") == base_name("/a/b.PrjPcb") == "b.PrjPcb"
    assert base_name(None) == ""
