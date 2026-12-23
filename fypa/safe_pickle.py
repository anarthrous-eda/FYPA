"""Read FYPA's pickle files without letting them run code.

``pickle.load`` imports and calls whatever the file names, so opening a
solution or a ``.fypa`` project from someone else would run their code. FYPA's
own files need only a few record classes, NumPy arrays and Shapely geometry.
:func:`load` builds exactly those and refuses everything else.

A closed list of names is not enough for NumPy by itself. A pickled ``dtype``
can be altered as it loads, and an object array laid over raw bytes reads them
as memory addresses. So the NumPy names resolve to the small checked functions
below, never to NumPy's own constructors.

To store a new class in a solution or a design cache: a dataclass or an enum
in one of :data:`_RECORD_MODULES` works as it is. Anything else has to be
added to :data:`_NAMES`, and must be harmless when called with any arguments.
"""
from __future__ import annotations

import enum
import io
import pickle
from collections import OrderedDict, defaultdict
from dataclasses import is_dataclass
from functools import cache
from importlib import import_module

import numpy as np


class UnsafePickleError(pickle.UnpicklingError):
    """The file asks for something a FYPA file never contains."""


# Modules whose dataclasses and enums are plain records.
_RECORD_MODULES = frozenset({
    "altium_monkey.altium_netlist_model",
    "fypa.altium.annotations",
    "fypa.altium.extract",
    "fypa.altium.loader",
    "fypa.altium.variants",
    "fypa.altium_geometry",
    "fypa.copper_roi",
    "fypa.gerber.extract",
    "fypa.lean_solution",
    "fypa.viewer.features",
    "fypa.whatif_vias",
    "fypa.worst_case",
    "pdnsolver.mesh",
    "pdnsolver.problem",
    "pdnsolver.solver",
})

# Other classes that are only data.
_RECORD_CLASSES = frozenset({
    ("fypa.altium._region_holes", "PackedHoles"),
    ("fypa.altium.loader", "LoadedProject"),
    ("pdnsolver.mesh", "IndexStore"),
    ("pdnsolver.mesh", "Mesh"),
})


def _plain_dtype(spec, _align=False, _copy=True):
    """The shared built-in dtype for ``spec``. NumPy ignores the state a pickle
    then applies to it, so a file can't alter how the array's memory is read."""
    if type(spec) is str:
        try:
            dtype = np.dtype(spec)
        except TypeError:
            dtype = None
        if (dtype is not None and dtype.kind in "biufcO" and dtype.isbuiltin == 1
                and dtype is np.dtype(dtype.type)):
            return dtype
    raise UnsafePickleError(f"unexpected array type {spec!r}")


def _raw_dtype(dtype):
    """``dtype``, if raw bytes may be read as it."""
    if not isinstance(dtype, np.dtype) or dtype.hasobject or dtype.kind not in "biufc":
        raise UnsafePickleError("array data does not match its type")
    return dtype


def _ndarray(shape, dtype, buffer, offset=0):
    """``np.ndarray(...)`` as :func:`fypa.lean_solution.dump_with_copper`
    writes it: a view into a shared block. NumPy checks it fits the block."""
    return np.ndarray(shape, _raw_dtype(dtype), buffer, offset)


def _frombuffer(buffer, dtype, shape, order, axis_order=None):
    array = np.frombuffer(buffer, dtype=_raw_dtype(dtype))
    if order == "K" and axis_order is not None:
        return array.reshape(shape, order="C").transpose(axis_order)
    return array.reshape(shape, order=order)


def _reconstruct(subtype, shape, _typecode):
    """An empty array, which the pickle then fills through NumPy's own checks."""
    if subtype is not _ndarray or tuple(shape) != (0,):
        raise UnsafePickleError("unexpected array layout")
    return np.ndarray.__new__(np.ndarray, (0,), np.dtype("i1"))


def _scalar(dtype, data):
    dtype = _raw_dtype(dtype)
    if not isinstance(data, bytes) or len(data) != dtype.itemsize:
        raise UnsafePickleError("number data does not match its type")
    return np.frombuffer(data, dtype=dtype)[0]


def _getattr(obj, name):
    """Only the one lookup FYPA writes (``_XYRows.__reduce__``)."""
    if obj is _ndarray and name == "tolist":
        return np.ndarray.tolist
    raise UnsafePickleError(f"unexpected attribute {name!r}")


def _getitem(rows, index):
    if not isinstance(rows, list) or not isinstance(index, slice):
        raise UnsafePickleError("unexpected lookup")
    return rows[index]


def _iter(rows):
    if not isinstance(rows, list):
        raise UnsafePickleError("unexpected iteration")
    return iter(rows)


_NUMPY_INTERNAL = {
    ("multiarray", "_reconstruct"): _reconstruct,
    ("multiarray", "scalar"): _scalar,
    ("numeric", "_frombuffer"): _frombuffer,
}

_NAMES: dict[tuple[str, str], object] = {
    ("builtins", "bytearray"): bytearray,
    ("builtins", "complex"): complex,
    ("builtins", "frozenset"): frozenset,
    ("builtins", "getattr"): _getattr,
    ("builtins", "iter"): _iter,
    ("builtins", "list"): list,
    ("builtins", "map"): map,
    ("builtins", "range"): range,
    ("builtins", "set"): set,
    ("builtins", "slice"): slice,
    ("_operator", "getitem"): _getitem,
    ("collections", "OrderedDict"): OrderedDict,
    ("collections", "defaultdict"): defaultdict,
    ("numpy", "dtype"): _plain_dtype,
    ("numpy", "ndarray"): _ndarray,
    # NumPy 2 and NumPy 1 names for the same functions.
    **{(f"numpy.{core}.{module}", name): fn
       for core in ("_core", "core")
       for (module, name), fn in _NUMPY_INTERNAL.items()},
}


def _path(*parts):
    """A path from either platform, as this one's own path type."""
    from pathlib import Path
    if not all(isinstance(p, str) for p in parts):
        raise UnsafePickleError("unexpected path")
    return Path(*parts)


for _module in ("pathlib", "pathlib._local"):
    for _name in ("PosixPath", "WindowsPath", "PurePosixPath", "PureWindowsPath"):
        _NAMES[_module, _name] = _path
del _module, _name


@cache
def _resolve(module: str, name: str):
    found = _NAMES.get((module, name))
    if found is not None:
        return found
    listed = (module, name) in _RECORD_CLASSES
    if listed or module in _RECORD_MODULES:
        obj = getattr(import_module(module), name, None)
        if isinstance(obj, type) and obj.__module__ == module and (
                listed or is_dataclass(obj) or issubclass(obj, enum.Enum)):
            return obj
    if (module, name) in (("shapely.io", "from_wkb"), ("shapely", "from_wkb")):
        import shapely
        return shapely.from_wkb
    if (module, name) == ("shapely.geometry.polygon", "_unpickle_linearring"):
        from shapely.geometry import polygon
        return polygon._unpickle_linearring
    raise UnsafePickleError(
        f"This file asks for {module}.{name}, which FYPA files never use. It "
        "may be damaged, or made to run code, so FYPA has not opened it.")


class _Unpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str):
        return _resolve(module, name)

    def persistent_load(self, pid):
        raise UnsafePickleError("unexpected external reference")


def load(stream):
    """``pickle.load`` for FYPA's own data only."""
    return _Unpickler(stream).load()


def loads(data: bytes):
    """``pickle.loads`` for FYPA's own data only."""
    return load(io.BytesIO(data))
