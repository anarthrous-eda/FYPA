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
from typing import Any, NamedTuple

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


class Progress(NamedTuple):
    """How far a download is, in bytes. Once all of it has arrived, Velopack
    still has to check it and rebuild the package from the deltas."""

    done: int
    total: int


#: Velopack's percentage once every delta has arrived.
_DELTAS_ARRIVED = 70


class _Meter:
    """Works out the :class:`Progress` of a download.

    Velopack itself says little: a percentage in steps of 5 for a whole
    package, and for deltas nothing until each one is complete. So this looks
    at the size of the file Velopack is writing. What Velopack says is still
    used, to know which file that is and in case it can't be seen.

    Made before the download starts, in the process that runs it, and handed
    to the one that shows it.
    """

    def __init__(self, folder: Path, deltas: Sequence[tuple[str, int]],
                 full: tuple[str, int]) -> None:
        self._folder = folder
        self._deltas = bool(deltas)
        self._parts = list(deltas) or [full]
        self._full = full
        self._arrived = 0               # complete parts
        self._done = 0
        # What a cancelled download left behind, until Velopack overwrites it.
        self._stale = {name: self._size(name) for name, _ in (*deltas, full)}

    def _size(self, name: str) -> int:
        """The size of the unfinished file Velopack keeps for *name*."""
        try:
            return (self._folder / Path(name).with_suffix(".partial").name).stat().st_size
        except OSError:                 # not there yet, or already renamed
            return 0

    def _total(self) -> int:
        return sum(size for _, size in self._parts)

    def report(self, percent: int) -> None:
        """Take in a percentage from Velopack."""
        if not self._deltas:
            self._done = max(self._done, self._total() * min(percent, 100) // 100)
            return
        count = len(self._parts)
        if self._arrived < count:
            # Sent as each delta completes, counting from 0.
            if percent == int(self._arrived / count * _DELTAS_ARRIVED):
                self._arrived += 1
                return
        elif percent >= _DELTAS_ARRIVED:
            return
        # Out of step: a delta failed, and Velopack has started again with the
        # whole package.
        self._deltas, self._parts = False, [self._full]
        self._arrived = self._done = 0
        self.report(percent)

    def progress(self) -> Progress:
        done = sum(size for _, size in self._parts[:self._arrived])
        if self._arrived < len(self._parts):
            name, size = self._parts[self._arrived]
            written = self._size(name)
            if written != self._stale.get(name):
                self._stale.pop(name, None)
                done += min(written, size)
        self._done = max(self._done, done)
        return Progress(self._done, self._total())


def _meter(info: Any) -> _Meter:
    root = install_root()
    assert root is not None             # _manager() has checked
    deltas = [] if info.IsDowngrade else info.DeltasToTarget
    target = info.TargetFullRelease
    return _Meter(root / "packages", [(d.FileName, d.Size) for d in deltas],
                  (target.FileName, target.Size))


def _download_child(connection: Any, channel_key: str, version: str) -> None:
    """Download *version*. Sends ``("meter", meter)`` and Velopack's
    ``("percent", n)``, then ``("done", None)`` or ``("error", text)``.

    A process of its own because Velopack cannot stop a download; the user's
    Cancel ends this process instead.
    """
    try:
        manager = _manager(channel_key)
        found = _find(manager)
        if found is None or found[1].version != version:
            raise RuntimeError(
                "The available version changed. Check for updates again.")
        connection.send(("meter", _meter(found[0])))
        manager.download_updates(
            found[0], lambda percent: connection.send(("percent", int(percent))))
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
        self._meter: _Meter | None = None
        self._receive, send = context.Pipe(duplex=False)
        self._process = context.Process(
            target=_download_child, args=(send, channel_key, update.version),
            daemon=True, name="FYPA update download")
        self._process.start()
        send.close()

    def poll(self) -> list[tuple[str, Any]]:
        """The news since the last call: ``("progress", Progress)`` while it
        is known, then ``("done", None)`` or ``("error", text)``."""
        ending: list[tuple[str, Any]] = []
        try:
            while self._receive.poll():
                kind, value = self._receive.recv()
                if kind == "meter":
                    self._meter = value
                elif kind == "percent":
                    if self._meter is not None:
                        self._meter.report(value)
                else:
                    ending.append((kind, value))
        except (EOFError, OSError):
            if not ending:
                ending.append(("error", "The download stopped unexpectedly."))
        if self._meter is None:
            return ending
        return [("progress", self._meter.progress()), *ending]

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
