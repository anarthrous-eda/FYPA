# Release process (publishing a new version on GitHub)

Publishing a release is one action: **push a `v*` tag to `origin`.**
Everything after that is automated by
[`.github/workflows/release.yml`](../.github/workflows/release.yml) - there is
no manual build step, no file to version-bump, and no file to upload by hand.

## What the tag triggers

The workflow fires on any pushed tag matching `v*` and runs on
`windows-latest` (FYPA's target platform, and the platform
`packaging/FYPA.spec` is written for). In order, it:

| Step | Detail |
|------|--------|
| Sync deps | `uv sync --group build --extra spacemouse` - adds PyInstaller, and ships `pynavlib` in the bundle |
| Look for a CI pass | Asks GitHub whether `ci.yml` passed on this exact commit after its push to `main`, and waits if it is still running |
| Lint | `uv run ruff check .` - skipped after a CI pass |
| Test | `uv run pytest` - after a CI pass, only the SpaceMouse tests, which CI skips because it doesn't install `pynavlib` |
| Stamp the version | `packaging/release_version.py tag` rewrites `__version__` in `fypa/cli.py` to the tag, **in the runner only** - nothing is committed back. It stops on a tag that is not a version |
| Build | `uv run pyinstaller packaging/FYPA.spec`, which also copies the example designs listed in `fypa/examples.py` into `dist/FYPA/ExampleDesigns` and fails if one is missing |
| Stage the README | Copies `README.md` into `dist/FYPA/` so it travels with the bundle |
| Zip | `dist/FYPA_<tag>.zip` - the underscore matches every release so far, and the filename the README tells users to look for |
| Pack | Velopack's `vpk pack` turns `dist/FYPA` into the installer and the update packages |
| Publish | Uploads everything to a draft release titled `FYPA <tag>`, then makes it public |

The last two run in a second job. It is the only one that may write to the
repository, and it runs none of the repository's code.

Tag pushes do **not** trigger `ci.yml` (it filters on branches). A tag on a
commit that passed CI on `main` uses that result. For any other commit, or when
CI failed or GitHub can't be asked, the release workflow runs the lint + test
gate itself rather than shipping an untested build.

## 1. Pre-flight

- **Everything in the release must already be merged to `main`.** A tag is
  only a pointer to a commit; pushing it merges nothing. Check out `main`,
  pull, and confirm the tip is what you want to ship.
- **Run the gate locally first.** A failure in the workflow means no release
  is created *and* you are left holding a tag that has to be deleted in two
  places before the version number can be reused:

  ```sh
  uv run ruff check .
  uv run ty check
  uv run pytest
  ```

  Note the release workflow runs **ruff + pytest only** - `ty check` is
  enforced by `ci.yml` on `main`, not at release time. Run all three anyway.
- **Launch the real bundle** if the change touched packaging, assets, the GL
  viewer, or added a dependency. The CI gate never starts the exe, so a
  missing data file or a hidden import only shows up here. Run
  `packaging\build_dist.bat`, extract `dist\FYPA.zip`, and run `FYPA.exe`.
- **Check how the notes will read.** GitHub builds the changelog
  from pull requests merged since the previous tag. FYPA's update prompt shows
  it too, as plain text. Work committed straight to
  `main` without a PR will not appear, so if the release is mostly direct
  commits, expect a thin changelog and plan to edit the release notes on
  GitHub afterwards.

## 2. Pick the version number

Tags are `vMAJOR.MINOR.PATCH`. The leading `v` is required - the workflow
filter is `tags: ["v*"]`. Released so far: `v1.0.0` … `v1.7.0`, all minor
bumps. Use a PATCH bump for a fix-only release on top of the previous tag.

A tag with a suffix, such as `v1.8.0-beta.1` or `v1.8.0-rc.1`, becomes a GitHub
**pre-release**. Only people who chose the Pre-release channel in FYPA are
offered it. Put a dot before the number: `rc.10` sorts after `rc.9`, but `rc10`
sorts before `rc9`.

Always go up. FYPA offers a version only when it is higher than the installed
one, by the rules of [semver.org](https://semver.org/#spec-item-11).

**There is no version to edit in the repo.** Both of these are deliberately
left alone:

- `pyproject.toml` → `version = "0.0.0"` - FYPA is not published as a wheel
  (`[tool.uv] package = false`), so the field is inert.
- `fypa/cli.py` → `__version__ = "0.0.0+dev"` - a placeholder the workflow
  rewrites from the tag inside the runner. A released exe reports the tag
  (`FYPA v1.7.0` under *Help > About*, and from `FYPA.exe --version`).

Everything else works its version out from git, so nothing goes stale:

- **Running from source** reports `git describe`, e.g.
  `v2.7.0-4-g92a91d0-dirty` - 4 commits past `v2.7.0`, with uncommitted
  changes. Without git it shows the placeholder.
- **A local `packaging\build_dist.bat` build** has `git describe` stamped in
  by `packaging/stamp_version.py`, the same way the workflow stamps the tag.
  A build with uncommitted changes also gets its build time, e.g.
  `v2.7.0-4-g92a91d0-dirty (built 2026-12-19 14:30)`.

The version must differ between builds of different code: a frozen exe has
no `.py` sources to hash, so it keys its setup and board-features caches on
`__version__` instead.

Do not commit a stamped `cli.py`.

## 3. Create the tag (TortoiseGit)

1. Make sure `main` is checked out, pulled, and clean.
2. Right-click the repo folder → **TortoiseGit** → **Create Tag…**
3. In the **Create Tag** dialog:
   - **Tag**: `v1.8.0` (the version, with the `v`)
   - **Message**: `FYPA v1.8.0` - filling this in makes it an *annotated* tag,
     which is what `v1.7.0` is. Leaving it blank makes a lightweight tag, like
     `v1.0.0`-`v1.6.0`; the workflow accepts either.
   - Leave the base as **HEAD**, and leave **Force** unticked.
4. **OK**.

<details>
<summary>Command-line equivalent</summary>

```sh
git tag -a v1.8.0 -m "FYPA v1.8.0"
```
</details>

## 4. Push the tag

Creating a tag is local only - nothing happens until it reaches GitHub.

1. Right-click the repo folder → **TortoiseGit** → **Push…**
2. In the **Push** dialog, set the destination **Remote** to **origin**.
3. Under **Options**, tick **Include Tags**, then **OK**. (This offers every
   local tag; the older ones are already on GitHub, so only the new one is
   actually sent.)

To push just the one tag instead: right-click the repo folder →
**TortoiseGit** → **Browse References**, expand `refs/tags`, right-click the
new tag → **Push**.

**Push to `origin`, not `contronix`.** `origin` is `anarthrous-eda/FYPA` - the
repo whose Releases page the README links, and where users download from.
`contronix/FYPA` is the fork used for team tooling (see
[fork-workflow.md](fork-workflow.md)); a tag pushed there publishes a release
nobody is looking at.

<details>
<summary>Command-line equivalent</summary>

```sh
git push origin v1.8.0
```
</details>

## 5. Watch the run

GitHub → **Actions** → **Release**. The PyInstaller step is far slower than a
normal CI run, so give it time. If lint or tests fail the run stops there and
no release is created - see *Recovering from a failed run*.

## 6. Verify the published release

On the [Releases page](https://github.com/anarthrous-eda/FYPA/releases/latest):

- Title reads `FYPA v1.8.0`.
- These assets are there:

  | Asset | For |
  |-------|-----|
  | `Anarthrous.FYPA-win-Setup.exe` | People: the installer |
  | `FYPA_v1.8.0.zip` | People: the program without an installer |
  | `Anarthrous.FYPA-1.8.0-full.nupkg` | FYPA's updater |
  | `Anarthrous.FYPA-1.8.0-delta.nupkg` | FYPA's updater: only what changed. Missing when there was no earlier package |
  | `releases.win.json`, `assets.win.json`, `RELEASES` | FYPA's updater: what is in the release |

  Don't delete or rename the updater's files: installed copies read them.
- The page starts with a download table whose two links work. `release.yml`
  writes it (*Write the release page*); FYPA's update prompt leaves it out.
- Notes list the PRs merged since the previous tag.

Then run the installer and check **Help > About** shows `v1.8.0`. That is the
same path a user takes, including the SmartScreen warning (the installer is
unsigned). On a computer with the previous version, *Help > Check for updates*
should offer the new one.

The release **publishes live immediately** - it is not a draft. If you would
rather review before it is public, see *Variations* below.

## Recovering from a failed run

The release is created in the workflow's last step, so a failure anywhere
before it leaves you with a tag on GitHub and no release. A failure in the last
step can leave a draft release, which nobody is offered: delete it.

To reuse the same version number, the tag has to go from both places:

1. **Locally** - right-click the repo folder → **TortoiseGit** →
   **Browse References**, expand `refs/tags`, right-click the tag →
   **Delete**.
2. **On GitHub** - repo → **Releases** → **Tags**, find the tag, delete it.
   (If a release did get created, delete the release first, then the tag.)
3. Commit the fix to `main`, then re-create and re-push the tag.

Simpler alternative: leave the failed tag alone and release the next patch
number instead. Nothing downloaded the failed tag, and a gap in the version
history costs nothing.

<details>
<summary>Command-line equivalent</summary>

```sh
git tag -d v1.8.0                  # local
git push origin :refs/tags/v1.8.0  # remote
```
</details>

## Variations

- **Review before it goes public** - remove `--draft=false` from the last
  command in `release.yml`. The files still upload; you press *Publish release*
  on GitHub when you are happy with it.
- **Mark it a pre-release** - give the tag a suffix (see *Pick the version
  number*).
- **Share a build without publishing a release** - run
  `packaging\build_dist.bat` and send `dist\FYPA.zip` directly. That zip is
  not named after a version, but its exe reports the `git describe` it was
  built from (see *Pick the version number*). The script stamps
  `fypa/cli.py` just before PyInstaller and restores it straight after. If
  the build is killed part way, `cli.py` is left stamped: copy it back from
  `%TEMP%\fypa_build_cli.py.bak` (or revert that one line) before
  committing.

## The latest-commit build

[`latest-commit.yml`](../.github/workflows/latest-commit.yml) builds every push
to `main` that changes more than documentation, after ruff, `ty` and pytest
pass. People who chose the *Latest commit* channel in FYPA are offered it.

There is only ever **one** such release: a pre-release tagged `latest-commit`,
which each build replaces. Velopack reads a repository's ten newest releases
only, so a release per commit would soon hide the real ones. For the same
reason, don't publish more than a few pre-releases after a stable release.

Its version is the next patch number with the count of commits since the last
release tag, such as `2.9.1-0.dev.12` twelve commits after `v2.9.0`. That is
above `2.9.0` and below anything released next, including `2.9.1-beta.1`.
*Help > About* also shows the commit. Rewriting `main` can lower the count;
people on this channel are then asked before going back.

If it misbehaves, disable *Latest commit* under GitHub > **Actions** and delete
the `latest-commit` release and tag. Releases don't depend on it.

## The moving parts

| File | Role in a release |
|------|-------------------|
| [`.github/workflows/release.yml`](../.github/workflows/release.yml) | The whole pipeline: gate, stamp, build, zip, pack, publish |
| [`.github/workflows/latest-commit.yml`](../.github/workflows/latest-commit.yml) | The rolling build of `main` |
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) | Lint + `ty` + test on `main` and PRs. Does not run on tags |
| [`packaging/FYPA.spec`](../packaging/FYPA.spec) | PyInstaller recipe - bundled assets, hidden imports, exclusions |
| [`packaging/build_dist.bat`](../packaging/build_dist.bat) | Local equivalent of the build + zip steps, for testing the bundle |
| [`packaging/release_version.py`](../packaging/release_version.py) | Works out the version of a release or latest-commit build, and stamps it |
| [`packaging/stamp_version.py`](../packaging/stamp_version.py) | Stamps `git describe` into `__version__` for a local build |
| [`fypa/cli.py`](../fypa/cli.py) | Holds `__version__` (rewritten at build time) and `display_version()`, which falls back to `git describe` in a source checkout |
| [`pyproject.toml`](../pyproject.toml) | Pinned dependencies, and the `build` group PyInstaller comes from. `velopack` here and `vpk` in both workflows must be the same version |
| `README.md` | The *Download* section users follow, and the file names they expect |
