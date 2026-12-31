# Release notes adapted from github.com/anarthrous-eda/FYSA at 51a942d
# for FYPA's version tags and downloads. AGPL-3.0-or-later, see NOTICE.
"""How release and latest-commit builds are numbered."""
import importlib.util
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location(
        "release_version", REPO / "packaging" / "release_version.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rv = _load()


def test_the_order_follows_semver():
    # The example of semver.org, section 11.
    order = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta",
             "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.0.1"]
    mixed = order[4:] + order[:4]
    assert sorted(mixed, key=rv.sort_key) == order


def test_commit_builds_only_ever_go_up():
    """Every build a latest-commit user is offered, with the releases made in
    between: the order they are made in is the order they sort in."""
    made = ["2.9.0", rv.commit_version("2.9.0", 1), rv.commit_version("2.9.0", 9),
            rv.commit_version("2.9.0", 10),
            "2.9.1", rv.commit_version("2.9.1", 1), rv.commit_version("2.9.1", 30),
            "2.10.0-beta.1", rv.commit_version("2.10.0-beta.1", 2),
            "2.10.0-beta.2", rv.commit_version("2.10.0-beta.2", 1),
            "2.10.0-rc.1", rv.commit_version("2.10.0-rc.1", 4),
            "2.10.0", rv.commit_version("2.10.0", 1), "3.0.0"]
    assert sorted(made, key=rv.sort_key) == made
    assert len(set(made)) == len(made)


@pytest.mark.parametrize("following", [
    "2.9.1-alpha", "2.9.1-alpha.1", "2.9.1-beta.1", "2.9.1-rc.1", "2.9.1",
    "2.10.0-beta.1", "2.10.0", "3.0.0-rc.1"])
def test_a_commit_build_is_below_any_next_release(following):
    build = rv.commit_version("2.9.0", 1234)
    assert build == "2.9.1-0.dev.1234"
    assert rv.sort_key("2.9.0") < rv.sort_key(build) < rv.sort_key(following)


@pytest.mark.parametrize("tag", [
    "2.9.1", "v2.9", "v2.9.1.0", "v02.9.1", "v2.9.1-", "v2.9.1-rc.01", "v2.9.1+x",
    "latest-commit", "v2.9.1\nversion=9", 'v2.9.1";exit', ""])
def test_other_tags_are_refused(tag):
    with pytest.raises(ValueError):
        rv.tag_version(tag)


def test_last_release_is_the_highest_tag_not_the_nearest(monkeypatch):
    monkeypatch.setattr(rv, "_git", lambda *a: "v2.9.0\nv2.10.0-rc.1\nv2.10.0\nvnext\nv2.2.0")
    assert rv.last_release() == "2.10.0"
    monkeypatch.setattr(rv, "_git", lambda *a: "vnext")
    with pytest.raises(ValueError, match="shallow"):
        rv.last_release()


@pytest.mark.parametrize("mode, tag, stamped, output", [
    ("tag", "v2.9.1", "v2.9.1", "version=2.9.1\nprerelease=false\n"),
    ("tag", "v2.9.1-rc.1", "v2.9.1-rc.1", "version=2.9.1-rc.1\nprerelease=true\n"),
    ("commit", "", "v2.9.1-0.dev.7+gabcd1234",
     "version=2.9.1-0.dev.7\nprerelease=true\n")])
def test_stamp_and_outputs(monkeypatch, tmp_path, mode, tag, stamped, output):
    cli, out = tmp_path / "cli.py", tmp_path / "out"
    cli.write_text('__version__ = "0"\n', encoding="utf-8")
    monkeypatch.setattr(rv, "CLI", cli)
    monkeypatch.setenv("GITHUB_REF_NAME", tag)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(rv, "_git", lambda *a: {
        "tag": "v2.9.0", "rev-list": "7", "rev-parse": "abcd1234"}[a[0]])
    assert rv.main([mode]) == 0
    assert cli.read_text(encoding="utf-8") == f'__version__ = "{stamped}"\n'
    assert out.read_text(encoding="utf-8") == output


def test_a_bad_tag_stops_the_release(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_REF_NAME", "vnext")
    monkeypatch.setattr(rv, "CLI", tmp_path / "none.py")
    assert rv.main(["tag"]) == 1


def _workflow(name: str) -> str:
    return (REPO / ".github" / "workflows" / name).read_text(encoding="utf-8")


def test_the_commit_release_cannot_start_a_release_build():
    text = _workflow("latest-commit.yml")
    assert not re.search(r"--tag v", text)
    assert "--tag latest-commit " in text and 'tags: ["v*"]' in _workflow("release.yml")


def test_workflows_and_app_agree():
    """The feeds, the package and its version are named in both places."""
    from fypa.updates import CHANNELS
    pinned = re.search(r'"velopack==([\d.]+);', (REPO / "pyproject.toml").read_text("utf-8"))
    assert pinned
    for name, channels in (("release.yml", ("stable", "prerelease")),
                           ("latest-commit.yml", ("commit",))):
        text = _workflow(name)
        assert f"vpk --version {pinned[1]} " in text
        assert "--packId Anarthrous.FYPA " in text
        assert set(re.findall(r"--channel (\w+)", text)) == {CHANNELS[c].feed for c in channels}


def test_the_download_table_is_only_on_the_release_page():
    """It links the files that are uploaded, and the update prompt, which shows
    the notes in the package, leaves it out."""
    text = _workflow("release.yml")
    assert "$files/FYPA_$tag.zip" in text and 'upload $tag "build/FYPA_$tag.zip"' in text
    assert "$files/Anarthrous.FYPA-win-Setup.exe" in text
    for name in ("release.yml", "latest-commit.yml"):
        text = _workflow(name)
        assert "--releaseNotes notes.md " in text
        assert "--notes-file page.md" in text


@pytest.mark.parametrize("name", ["release.yml", "latest-commit.yml"])
def test_scripts_take_no_interpolated_input(name):
    """``${{ }}`` inside a run script is a way in for whoever names a tag."""
    script, depth = False, 0
    for line in _workflow(name).splitlines():
        indent = len(line) - len(line.lstrip())
        if script and line.strip() and indent <= depth:
            script = False
        if re.match(r"\s*(- )?run:", line):
            script, depth = True, indent
        assert not (script and "${{" in line), line


@pytest.mark.parametrize("name", ["release.yml", "latest-commit.yml"])
def test_only_the_publishing_job_may_write(name):
    text = _workflow(name)
    build, publish = text.split("\n  publish:\n")
    assert "contents: write" not in build and "contents: read" in build
    assert "contents: write" in publish and "actions/checkout" not in publish
    if name == "release.yml":
        assert build.index("uv run pytest") < build.index("pyinstaller")
        assert "needs: [build, notes]" in publish
        assert "!cancelled() && github.event_name == 'push' && needs.build.result == 'success'" in publish
    else:
        assert "needs: build" in publish
        # Nothing reaches the publishing job without a CI pass on the commit.
        assert "actions: read" in build
        assert build.index("ci_passed.py --required") < build.index("actions/upload-artifact")
    assert "concurrency:" in build


def test_release_preview_is_read_only_and_never_builds():
    before, rest = _workflow("release.yml").split("\n  build:\n")
    build, publish = rest.split("\n  publish:\n")
    assert "workflow_dispatch:" in before and "fetch-depth: 0" in before
    assert "packaging/release_notes.py" in before and "persist-credentials: false" in before
    assert "secrets.RELEASE_NOTES_OPENAI_API_KEY" in before
    assert "OPENAI_API_KEY" not in rest
    assert "if: github.event_name == 'push'" in build
    assert "github.event_name == 'push'" in publish
    assert "name: release-notes" in before and "name: release-notes" in publish
    assert "summaries/updater.txt" in publish and "Get-Content github.md" in publish
    assert "releases/generate-notes" in publish
