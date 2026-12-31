# Release notes adapted from github.com/anarthrous-eda/FYSA at 51a942d
# for FYPA's version tags and downloads. AGPL-3.0-or-later, see NOTICE.
"""Run the two text-only PowerShell steps from the release workflow, offline."""
import os
import shutil
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
PWSH = shutil.which("pwsh")


def _step(name):
    workflow = WORKFLOW.read_text(encoding="utf-8")
    block = workflow.split(f"      - name: {name}\n", 1)[1].split("\n      - name: ", 1)[0]
    return dedent(block.split("        run: |\n", 1)[1])


@pytest.mark.skipif(not PWSH, reason="requires PowerShell Core")
@pytest.mark.parametrize("mode, downloaded, api_status", [
    ("ai", True, 0),
    ("local", True, 0),
    ("local", True, 1),
    ("ai", False, 0),
    ("ai", False, 1),
])
def test_release_page_and_updater(tmp_path, mode, downloaded, api_status):
    title = "🚀 What's new in FYPA v1.5.0"
    page_text = (f"## {title}\n\n### ⚠️ Before you upgrade\n\n- **Settings**: Save a copy.\n\n"
                 "### ✨ New features\n\n- **Layout checks**: New checks $(throw 'executed')")
    updater_text = (f"{title}\n\n⚠️ Before you upgrade\n- Settings: Save a copy.\n\n"
                    "✨ New features\n- Layout checks: Short update $(throw 'executed')")
    if downloaded:
        files = tmp_path / "summaries"
        files.mkdir()
        (files / "github.md").write_text(page_text, encoding="utf-8")
        (files / "updater.txt").write_text(updater_text, encoding="utf-8")

    (tmp_path / "prepare.ps1").write_text(_step("Prepare the release notes"), encoding="utf-8")
    (tmp_path / "page.ps1").write_text(_step("Write the release page"), encoding="utf-8")
    script = """
        $ErrorActionPreference = 'Stop'
        $env:PATH = ''
        function gh {
            $args | Set-Content arguments.txt -Encoding utf8
            $global:LASTEXITCODE = [int]$env:API_STATUS
            '## Native notes', '', '- First change', '- Second change'
        }
        & ./prepare.ps1
        if ($LASTEXITCODE) { exit $LASTEXITCODE }
        & ./page.ps1
    """
    env = dict(os.environ, GH_REPO="owner/FYPA", REPO_URL="https://example.org/owner/FYPA",
               GITHUB_REF_NAME="v1.5.0", PREVIOUS="v1.4.0", PRERELEASE="false", MODE=mode,
               DOWNLOADED="success" if downloaded else "failure", API_STATUS=str(api_status))
    subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-Command", script],
                   cwd=tmp_path, env=env, check=True, timeout=30)

    page = (tmp_path / "page.md").read_text(encoding="utf-8")
    prompt = (tmp_path / "notes.md").read_text(encoding="utf-8").strip()
    assert "## Download" in page and "FYPA_v1.5.0.zip" in page and updater_text not in page
    start, end = "<!-- FYPA release notes -->", "<!-- /FYPA release notes -->"
    assert page.index("## Download") < page.index(start) < page.index(end)
    assert start not in prompt and end not in prompt
    assert (page_text in page) == downloaded
    assert prompt == (updater_text if downloaded else
                      "See the release notes at https://example.org/owner/FYPA/releases/tag/v1.5.0")
    args = tmp_path / "arguments.txt"
    native = mode != "ai" or not downloaded
    assert args.exists() == native
    if native:
        values = args.read_text(encoding="utf-8").splitlines()
        assert values[:2] == ["api", "repos/owner/FYPA/releases/generate-notes"]
        assert "tag_name=v1.5.0" in values and "previous_tag_name=v1.4.0" in values
    if native and not api_status:
        assert "## Native notes\n\n- First change\n- Second change" in page
        assert ("<details>" in page and "</details>" in page) == downloaded
    else:
        assert "## Native notes" not in page
    if api_status and not downloaded:
        assert "commits/v1.5.0/" in page
