"""Check for, download and apply FYPA updates through Velopack.

Only a Windows build that Velopack installed can update itself
(:func:`is_installed`). A source checkout, an unzipped build and other systems
never contact anything, and run without the ``velopack`` package.

:func:`run_startup_hook` must run at the very start of every packaged launch,
after ``multiprocessing.freeze_support()``: Velopack's installer starts the
program with ``--veloapp-...`` arguments to finish an install, update or
uninstall, and the hook answers those and exits.

The user interface is :mod:`fypa.viewer.update_ui`; what must be true before an
update may be applied is :mod:`fypa.update_guard`.
"""
from __future__ import annotations

import os
import signal
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Where updates come from. Fixed on purpose: no setting, argument or
#: environment variable changes it, so nothing outside the program can point
#: an installed FYPA at another source.
REPOSITORY = "https://github.com/anarthrous-eda/FYPA"
RELEASES_PAGE = REPOSITORY + "/releases"


@dataclass(frozen=True)
class Channel:
    key: str
    label: str
    description: str
    #: The Velopack channel the packages were built for (``vpk --channel``).
    feed: str
    #: Also read releases GitHub marks as pre-releases.
    prerelease: bool


#: Stable and Pre-release share one feed, so someone on pre-releases also gets
#: the newer stable versions. The commit builds have a feed of their own.
CHANNELS = {c.key: c for c in (
    Channel("stable", "Stable", "Finished releases only.", "win", False),
    Channel("prerelease", "Pre-release",
            "Test versions of the next release as well as finished releases.",
            "win", True),
    Channel("commit", "Latest commit",
            "The newest code that passed the tests. It can be unfinished, and "
            "every update downloads the whole program.", "commit", True),
)}
DEFAULT_CHANNEL = "stable"


class UpdatesUnavailable(RuntimeError):
    """This copy of FYPA cannot update itself; the message says why."""


@dataclass(frozen=True)
class Update:
    """A version offered by a channel. Plain data, so it can be handed to the
    download process."""

    version: str
    installed: str
    #: Older than the installed version: the channel's newest is behind it.
    is_downgrade: bool
    #: What has to be downloaded, in bytes.
    download_size: int
    notes: str
    #: The fields of Velopack's package description.
    asset: tuple[tuple[str, Any], ...] = ()


_ASSET_FIELDS = ("PackageId", "Version", "Type", "FileName", "SHA1", "SHA256",
                 "Size", "NotesMarkdown", "NotesHtml")


def is_packaged_windows() -> bool:
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def install_root() -> Path | None:
    """The folder Velopack installed this FYPA in, or ``None``. The program
    is in its ``current`` subfolder, beside Velopack's ``Update.exe``."""
    if not is_packaged_windows():
        return None
    folder = Path(sys.executable).resolve().parent
    if folder.name.lower() == "current" and (folder.parent / "Update.exe").is_file():
        return folder.parent
    return None


def is_installed() -> bool:
    return install_root() is not None


def run_startup_hook() -> None:
    """Answer Velopack's installer calls. Does nothing outside a packaged
    Windows build or without the ``velopack`` package.

    A downloaded update is never applied just because FYPA was started: the
    user chooses when.
    """
    if not is_packaged_windows():
        return
    try:
        import velopack
    except ImportError:
        return
    velopack.App().set_auto_apply_on_startup(False).run()


def _source(channel: Channel) -> Any:
    import velopack
    return velopack.GithubSource(REPOSITORY, None, channel.prerelease)


def _manager(channel_key: str) -> Any:
    if not is_installed():
        raise UpdatesUnavailable(
            "Only a copy of FYPA set up by its Windows installer can update "
            "itself.")
    try:
        import velopack
    except ImportError as exc:
        raise UpdatesUnavailable("This build of FYPA has no updater in it.") from exc
    channel = CHANNELS[channel_key]
    # Older versions are let through here and marked is_downgrade: the user
    # interface offers one only when asked, and only after a confirmation.
    options = velopack.UpdateOptions(True, 10, channel.feed)
    return velopack.UpdateManager(_source(channel), options)


def _find(manager: Any) -> tuple[Any, Update] | None:
    info = manager.check_for_updates()
    if info is None:
        return None
    target = info.TargetFullRelease
    installed = str(manager.get_current_version())
    if target.Version == installed:     # the same build on another channel
        return None
    deltas = [] if info.IsDowngrade else info.DeltasToTarget
    return info, Update(
        version=target.Version, installed=installed,
        is_downgrade=bool(info.IsDowngrade),
        download_size=sum(d.Size for d in deltas) or target.Size,
        notes=target.NotesMarkdown or "",
        asset=tuple((name, getattr(target, name)) for name in _ASSET_FIELDS))


def check(channel_key: str) -> Update | None:
    """What *channel_key* offers instead of the installed version, or ``None``
    when that is up to date. Blocks on the network."""
    found = _find(_manager(channel_key))
    return found[1] if found else None


def _download_child(connection: Any, channel_key: str, version: str) -> None:
    """Download *version* and report ``("progress", n)``, then ``("done",
    None)`` or ``("error", text)``.

    A process of its own because Velopack cannot stop a download; the user's
    Cancel ends this process instead.
    """
    try:
        manager = _manager(channel_key)
        found = _find(manager)
        if found is None or found[1].version != version:
            raise RuntimeError(
                "The available version changed. Check for updates again.")
        manager.download_updates(
            found[0], lambda percent: connection.send(("progress", int(percent))))
        connection.send(("done", None))
    except Exception as exc:  # noqa: BLE001 - reported to the user interface
        connection.send(("error", str(exc) or type(exc).__name__))
    finally:
        connection.close()


class Download:
    """A download that is running; :meth:`poll` it for news."""

    def __init__(self, channel_key: str, update: Update) -> None:
        import multiprocessing
        context = multiprocessing.get_context("spawn")
        self._receive, send = context.Pipe(duplex=False)
        self._process = context.Process(
            target=_download_child, args=(send, channel_key, update.version),
            daemon=True, name="FYPA update download")
        self._process.start()
        send.close()

    def poll(self) -> list[tuple[str, Any]]:
        """The messages since the last call (see :func:`_download_child`)."""
        messages: list[tuple[str, Any]] = []
        try:
            while self._receive.poll():
                messages.append(self._receive.recv())
        except (EOFError, OSError):
            if not messages or messages[-1][0] == "progress":
                messages.append(("error", "The download stopped unexpectedly."))
        return messages

    def _helpers(self) -> list[int]:
        """The Update.exe the download process runs to rebuild a package from
        a delta. Ending the process alone would leave it running."""
        from fypa import update_guard
        try:
            return [p.pid for p in update_guard.running_processes()
                    if p.parent == self._process.pid
                    and p.name.lower() == "update.exe"]
        except (update_guard.ProcessesUnknown, OSError):
            return []

    def close(self) -> None:
        """Stop the download if it is still running, and free it."""
        if self._process.is_alive():
            helpers = self._helpers()
            self._process.kill()
            for pid in helpers:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:         # it has just ended
                    pass
        self._process.join(5)
        self._receive.close()


def apply_after_exit(channel_key: str, update: Update,
                     restart_args: Sequence[str] = ()) -> None:
    """Start the updater, which waits for this process to end, swaps the
    program folder and starts the new version. The caller must exit promptly.

    Velopack force-closes every other process of this install, so call this
    only straight after :func:`fypa.update_guard.other_processes` found none.
    """
    manager = _manager(channel_key)
    import velopack
    manager.wait_exit_then_apply_updates(
        velopack.VelopackAsset(**dict(update.asset)), silent=True, restart=True,
        restart_args=list(restart_args))
