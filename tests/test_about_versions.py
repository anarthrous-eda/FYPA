"""Help > About reports the versions FYPA is running."""
import importlib.util
import re
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

import fypa.cli as cli
from fypa.viewer.app_menus import altium_monkey_version

REPO = Path(__file__).resolve().parent.parent


def test_about_reports_installed_altium_monkey_version():
    assert altium_monkey_version() == version("altium-monkey")


@pytest.fixture
def fresh_version(monkeypatch):
    """display_version() caches its answer per session; start each test
    without one."""
    monkeypatch.setattr(cli, "_display_version", None)


def test_source_checkout_reports_git_describe(fresh_version, monkeypatch):
    monkeypatch.setattr(cli, "_git_describe", lambda repo: "v9.9.9-3-gabc1234-dirty")
    assert cli.display_version() == "v9.9.9-3-gabc1234-dirty"


def test_falls_back_to_placeholder_without_git(fresh_version, monkeypatch):
    monkeypatch.setattr(cli, "_git_describe", lambda repo: None)
    assert cli.display_version() == cli.__version__


def test_frozen_build_reports_stamped_version_without_asking_git(fresh_version, monkeypatch):
    def no_git(repo):
        raise AssertionError("a frozen build must not run git")
    monkeypatch.setattr(cli, "_git_describe", no_git)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert cli.display_version() == cli.__version__


def test_git_describe_outside_a_checkout_is_none(tmp_path):
    assert cli._git_describe(tmp_path) is None


def test_version_flag_prints_display_version(fresh_version, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_git_describe", lambda repo: "v9.9.9")
    with pytest.raises(SystemExit) as exc:
        cli._build_parser().parse_args(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == "FYPA v9.9.9\n"


def test_cli_has_one_stampable_version_line():
    # release.yml and packaging/stamp_version.py both rewrite the line that
    # starts "__version__ = "; a second one, or none, breaks the stamp.
    text = (REPO / "fypa" / "cli.py").read_text(encoding="utf-8")
    assert len(re.findall(r"(?m)^__version__ = .*$", text)) == 1


def _stamp_module():
    spec = importlib.util.spec_from_file_location(
        "stamp_version", REPO / "packaging" / "stamp_version.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_local_build_stamp_rewrites_only_the_version_line(tmp_path):
    src = tmp_path / "cli.py"
    before = b'"""Doc \xe2\x86\x92."""\r\n__version__ = "0.0.0+dev"\r\nx = 1\r\n'
    src.write_bytes(before)
    _stamp_module().stamp(src, "v2.7.0-4-g92a91d0")
    assert src.read_bytes() == before.replace(
        b'"0.0.0+dev"', b'"v2.7.0-4-g92a91d0"')


def test_local_build_stamp_refuses_an_ambiguous_file(tmp_path):
    src = tmp_path / "cli.py"
    src.write_bytes(b'__version__ = "a"\n__version__ = "b"\n')
    with pytest.raises(ValueError):
        _stamp_module().stamp(src, "v1")
