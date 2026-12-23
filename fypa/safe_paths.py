"""Checks on file paths that come from a design or project file.

A design from someone else can name any path. A Windows network path
(``\\\\server\\share\\x``) needs care before *anything* is done with it, even
asking if the file exists: Windows signs in to the server to find out. So the
checks here only look at the text and never touch the disk, and they use the
Windows rules on every system.

A design may still list files in other folders and on other drives, which is
normal for shared sheets, and a design that is itself on a server may list
files on that same share.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

_SEPARATORS = "\\/"


class OtherComputerError(ValueError):
    """A design or project file names a file on another computer."""

    def __init__(self, message: str, share: str = ""):
        super().__init__(message)
        self.share = share


def network_share(path: str | os.PathLike | None) -> str | None:
    """The ``//server/share`` that *path* is on, in lower case; ``None`` for
    a local path. A device path (``\\\\?\\``, ``\\\\.\\``, ``\\??\\``) also
    counts, as it can lead to a server too."""
    text = os.fspath(path or "").strip().strip('"').strip()
    if text[:1] in _SEPARATORS and text[1:4] in ("??\\", "??/"):
        text = "\\\\?\\" + text[4:]
    if len(text) < 2 or text[0] not in _SEPARATORS or text[1] not in _SEPARATORS:
        return None
    parts = [p for p in re.split(r"[\\/]+", text) if p]
    if len(parts) > 3 and parts[0] == "?" and parts[1].lower() == "unc":
        parts = parts[2:]
    return "//" + "/".join(parts[:2]).lower()


def on_other_share(path: str | os.PathLike | None, *near: str | os.PathLike) -> bool:
    """True when *path* is on a network share that none of the *near* paths
    (the design itself, a folder the user set up) is on."""
    share = network_share(path)
    return share is not None and all(network_share(n) != share for n in near)


def refuse_other_share(path: str | os.PathLike, near: str | os.PathLike) -> None:
    """Raise :class:`OtherComputerError` if :func:`on_other_share`."""
    if on_other_share(path, near):
        raise OtherComputerError(
            f"{Path(near).name} lists a file on another computer:\n{path}\n\n"
            "FYPA does not open it, because Windows would sign in to that "
            "computer with your account. If you know this computer, map the "
            "share to a drive letter, or copy the files beside the design, "
            "and change the path.", network_share(path) or "")


def is_inside(path: str | os.PathLike, *folders: str | os.PathLike | None) -> bool:
    """True when *path*, with links followed, is in or below one of
    *folders*."""
    try:
        real = Path(path).resolve()
        return any(real.is_relative_to(Path(f).resolve()) for f in folders if f)
    except (OSError, ValueError):
        return False


_WINDOWS_DEVICE = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.IGNORECASE)


def file_name(text: str, fallback: str = "export") -> str:
    """*text* (a net, case or board name) as one plain file name."""
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]+', "_", str(text)).strip(" .")[:120]
    if not name:
        return fallback
    return f"_{name}" if _WINDOWS_DEVICE.match(name) else name


def base_name(path: object) -> str:
    """The last part of a Windows or POSIX path, on either system."""
    return re.split(r"[\\/]", str(path or "").rstrip("\\/"))[-1]


# A full Windows, network or POSIX path up to its last separator. A folder name
# may hold spaces but not end in one, so that "/a/b and /c/d" is two paths.
_FOLDERS = re.compile(
    r"(?:(?<![A-Za-z])[A-Za-z]:[\\/]|\\\\(?=[^\\\s])|(?<![\w./:])/(?=[^/\s]))"
    r"(?:[^\\/\n\"'<>|:*?]{0,254}[^\\/\s\"'<>|:*?][\\/])*")


def without_folders(text: str) -> str:
    """*text* with each full path in it cut to the file's name."""
    return _FOLDERS.sub("", text)
