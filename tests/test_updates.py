"""The Velopack wrapper: silent unless FYPA was installed by it, one fixed
source, and never applying an update by itself. Nothing is contacted."""
import inspect
import pickle
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fypa import updates

REPO_ROOT = Path(__file__).resolve().parents[1]


def _asset(**changes):
    return SimpleNamespace(**{
        "PackageId": "Anarthrous.FYPA", "Version": "2.0.0", "Type": "Full",
        "FileName": "f.nupkg", "SHA1": "1", "SHA256": "2", "Size": 100,
        "NotesMarkdown": "Notes", "NotesHtml": "", **changes})


class FakeVelopack:
    """Records what FYPA asks of the ``velopack`` package."""

    def __init__(self):
        self.calls = calls = []
        self.info = SimpleNamespace(TargetFullRelease=_asset(), IsDowngrade=False,
                                    DeltasToTarget=[
                                        SimpleNamespace(FileName="a.nupkg", Size=7),
                                        SimpleNamespace(FileName="b.nupkg", Size=8)])
        fake = self

        class App:
            def set_auto_apply_on_startup(self, value):
                calls.append(("auto_apply", value))
                return self

            def run(self):
                calls.append(("run",))

        class UpdateManager:
            def __init__(self, source, options):
                calls.append(("manager", source, options))

            def get_current_version(self):
                return "1.0.0"

            def check_for_updates(self):
                return fake.info

            def download_updates(self, info, progress):
                assert info is fake.info
                progress(40)
                progress(100)

            def wait_exit_then_apply_updates(self, asset, **kwargs):
                calls.append(("apply", asset, kwargs))

        self.App, self.UpdateManager = App, UpdateManager
        self.GithubSource = lambda *args: ("github", *args)
        self.UpdateOptions = lambda *args: args
        self.VelopackAsset = lambda **fields: fields


@pytest.fixture
def installed(monkeypatch, tmp_path):
    exe = tmp_path / "current" / "FYPA.exe"
    exe.parent.mkdir()
    exe.touch()
    (tmp_path / "Update.exe").touch()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    fake = FakeVelopack()
    monkeypatch.setitem(sys.modules, "velopack", fake)
    return fake


def test_only_an_installed_copy_updates(installed, monkeypatch, tmp_path):
    assert updates.install_root() == tmp_path.resolve()
    (tmp_path / "Update.exe").unlink()          # the unzipped build
    assert not updates.is_installed()
    with pytest.raises(updates.UpdatesUnavailable, match="Windows installer"):
        updates.check("stable")
    monkeypatch.delattr(sys, "frozen")          # a source checkout
    updates.run_startup_hook()
    assert not updates.is_installed()
    assert installed.calls == []


def test_missing_package_is_not_an_error_at_startup(installed, monkeypatch):
    monkeypatch.setitem(sys.modules, "velopack", None)
    updates.run_startup_hook()
    with pytest.raises(updates.UpdatesUnavailable, match="no updater"):
        updates.check("stable")


def test_startup_never_applies_an_update_by_itself(installed):
    updates.run_startup_hook()
    assert installed.calls == [("auto_apply", False), ("run",)]


@pytest.mark.parametrize("channel, feed, prerelease", [
    ("stable", "win", False), ("prerelease", "win", True), ("commit", "commit", True)])
def test_each_channel_reads_its_feed_from_the_one_source(
        installed, channel, feed, prerelease):
    updates.check(channel)
    assert installed.calls == [(
        "manager", ("github", "https://github.com/anarthrous-eda/FYPA", None, prerelease),
        (True, 10, feed))]


def test_nothing_outside_the_program_names_a_source():
    source = inspect.getsource(updates)
    assert not re.search(r"os\.environ|getenv|sys\.argv", source)


def test_an_update_is_described(installed):
    found = updates.check("stable")
    assert (found.version, found.installed, found.is_downgrade, found.notes) == (
        "2.0.0", "1.0.0", False, "Notes")
    assert found.download_size == 15            # the two deltas
    assert pickle.loads(pickle.dumps(found)) == found


def test_without_deltas_the_full_package_is_downloaded(installed):
    installed.info.DeltasToTarget = []
    assert updates.check("stable").download_size == 100


def test_an_older_version_is_marked(installed):
    installed.info.TargetFullRelease = _asset(Version="0.9.0")
    installed.info.IsDowngrade = True
    found = updates.check("stable")
    assert found.is_downgrade and found.download_size == 100


def test_up_to_date(installed):
    installed.info.TargetFullRelease = _asset(Version="1.0.0")   # on another channel
    installed.info.IsDowngrade = True
    assert updates.check("stable") is None
    installed.info = None
    assert updates.check("stable") is None


def test_apply_hands_over_the_very_package_that_was_offered(installed):
    found = updates.check("commit")
    updates.apply_after_exit("commit", found)
    name, asset, options = installed.calls[-1]
    assert name == "apply" and asset == vars(_asset())
    assert options == {"silent": True, "restart": True, "restart_args": []}


class _Pipe(list):
    send = list.append

    def close(self):
        self.append("closed")


def test_download_reports_progress(installed, tmp_path):
    pipe = _Pipe()
    updates._download_child(pipe, "stable", "2.0.0")
    assert pipe[1:] == [("percent", 40), ("percent", 100), ("done", None), "closed"]
    kind, meter = pipe[0]
    assert kind == "meter"
    (tmp_path / "packages").mkdir()
    (tmp_path / "packages" / "a.partial").write_bytes(b"12345")
    assert pickle.loads(pickle.dumps(meter)).progress() == (5, 15)


def test_a_whole_package_is_measured_by_its_file(tmp_path):
    meter = updates._Meter(tmp_path, [], ("app-2.0.0-full.nupkg", 1000))
    assert meter.progress() == (0, 1000)
    part = tmp_path / "app-2.0.0-full.partial"
    part.write_bytes(bytes(333))
    assert meter.progress() == (333, 1000)
    meter.report(30)                    # coarser than the file: no step back
    assert meter.progress() == (333, 1000)
    part.unlink()                       # can't be seen: go by Velopack
    meter.report(50)
    assert meter.progress() == (500, 1000)
    meter.report(100)
    assert meter.progress() == (1000, 1000)


def test_deltas_are_measured_one_after_the_other(tmp_path):
    meter = updates._Meter(tmp_path, [("a.nupkg", 100), ("b.nupkg", 300)],
                           ("full.nupkg", 9000))
    (tmp_path / "a.partial").write_bytes(bytes(60))
    assert meter.progress() == (60, 400)
    (tmp_path / "a.partial").rename(tmp_path / "a.nupkg")
    assert meter.progress() == (60, 400)
    meter.report(0)                     # Velopack: the first is complete
    assert meter.progress() == (100, 400)
    (tmp_path / "b.partial").write_bytes(bytes(150))
    assert meter.progress() == (250, 400)
    meter.report(35)
    meter.report(70)
    meter.report(100)
    assert meter.progress() == (400, 400)


@pytest.mark.parametrize("before", [[], [0], [0, 35, 70]])
def test_a_failed_delta_starts_again_with_the_whole_package(tmp_path, before):
    meter = updates._Meter(tmp_path, [("a.nupkg", 100), ("b.nupkg", 300)],
                           ("full.nupkg", 9000))
    for percent in (*before, 5):
        meter.report(percent)
    assert meter.progress() == (450, 9000)
    (tmp_path / "full.partial").write_bytes(bytes(1234))
    assert meter.progress() == (1234, 9000)
    meter.report(70)
    assert meter.progress() == (6300, 9000)


def test_what_a_cancelled_download_left_does_not_count(tmp_path):
    part = tmp_path / "full.partial"
    part.write_bytes(bytes(800))
    meter = updates._Meter(tmp_path, [], ("full.nupkg", 1000))
    assert meter.progress() == (0, 1000)
    part.write_bytes(bytes(10))         # Velopack starts the file again
    assert meter.progress() == (10, 1000)


def test_download_refuses_another_version_than_was_offered(installed):
    pipe = _Pipe()
    updates._download_child(pipe, "stable", "1.9.0")
    assert pipe[0][0] == "error" and "changed" in pipe[0][1]


def test_download_process_reports_and_ends():
    """The real child process, in a copy that can't update itself."""
    update = updates.Update("2.0.0", "1.0.0", False, 1, "")
    download = updates.Download("stable", update)
    try:
        assert download._receive.poll(60)
        messages = download.poll()
    finally:
        download.close()
    assert messages[0][0] == "error" and "Windows installer" in messages[0][1]
    assert not download._process.is_alive()


def test_launcher_starts_without_velopack():
    code = ("import runpy, sys; sys.modules['velopack'] = None; "
            "sys.argv = ['FYPA.py', '--version']; "
            "runpy.run_path('FYPA.py', run_name='__main__')")
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("FYPA ")
