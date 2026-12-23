"""Files are written whole, and never through a link."""
import os

import pytest

from fypa.atomic_write import replacing, write_text


def test_a_failed_write_keeps_the_old_file(tmp_path):
    path = tmp_path / "a.fypa"
    write_text(path, "old")
    with pytest.raises(RuntimeError), replacing(path) as f:
        f.write(b"half")
        raise RuntimeError
    assert path.read_text() == "old"
    assert os.listdir(tmp_path) == ["a.fypa"]


@pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege on Windows")
def test_a_link_is_replaced_and_its_target_left_alone(tmp_path):
    target = tmp_path / "target"
    target.write_text("mine")
    for name in ("a.txt", "a.txt.tmp"):
        (tmp_path / name).symlink_to(target)
    write_text(tmp_path / "a.txt", "new")
    assert target.read_text() == "mine"
    assert (tmp_path / "a.txt").read_text() == "new"
    assert not (tmp_path / "a.txt").is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_the_file_is_as_readable_as_any_other(tmp_path):
    write_text(tmp_path / "a", "x")
    (tmp_path / "b").write_text("x")
    assert (tmp_path / "a").stat().st_mode == (tmp_path / "b").stat().st_mode
