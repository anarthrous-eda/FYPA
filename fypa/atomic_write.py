"""Writing a file so that it is whole or not there.

The text goes to a new file with a random name in the same folder, which then
takes the final name. A failed write leaves the old file as it was, and a link
that someone else put in a design's folder is replaced and never written
through.
"""
from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

# mkstemp makes a file only its owner can read. Give the result the mode an
# ordinary new file has. Reading the umask means setting it, so do it once.
_UMASK = os.umask(0o022)
os.umask(_UMASK)


@contextlib.contextmanager
def temporary_beside(path: str | os.PathLike) -> Iterator[Path]:
    """A new empty file beside *path*, which takes *path*'s name at the end of
    the block, or is removed if the block raises."""
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=path.name[:60] + ".", suffix=".tmp",
                                dir=path.parent)
    os.close(fd)
    tmp = Path(name)
    try:
        if os.name != "nt":
            os.chmod(tmp, 0o666 & ~_UMASK)
        yield tmp
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def replacing(path: str | os.PathLike, mode: str = "wb",
              **how: Any) -> Iterator[IO[Any]]:
    """``open(path, mode)`` for a whole new file, by way of
    :func:`temporary_beside`."""
    with temporary_beside(path) as tmp, open(tmp, mode, **how) as f:
        yield f


def write_text(path: str | os.PathLike, text: str) -> None:
    with replacing(path, "w", encoding="utf-8") as f:
        f.write(text)


def write_bytes(path: str | os.PathLike, data: bytes) -> None:
    with replacing(path) as f:
        f.write(data)
