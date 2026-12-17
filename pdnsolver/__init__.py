"""pdnsolver - DC PDN finite-element solver, vendored & adapted from padne.

Upstream: https://github.com/atx/padne - GPL-3.0-or-later.
See LICENSE.upstream for the original licence. FYPA uses its own loader
and CLI, Triangle for meshing and optional native kernels. Keep the
linear solver out of spawned mesh workers until explicitly requested.
"""
from importlib import import_module
from typing import TYPE_CHECKING

from . import colormaps, mesh, problem, units

if TYPE_CHECKING:
    from . import solver

__all__ = ["problem", "mesh", "solver", "units", "colormaps"]


def __getattr__(name: str):
    if name == "solver":
        return import_module(".solver", __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(__all__))
