"""A solution or design cache from someone else must not run code."""
from __future__ import annotations

import dataclasses
import io
import os
import pickle
import sys
import typing
from collections import defaultdict
from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import LinearRing, Point

from fypa import safe_pickle
from fypa.cli import _load_solution_pickle
from fypa.lean_solution import (
    LeanLayer,
    LeanLayerSolution,
    LeanProblem,
    LeanSolution,
    _PackedRings,
    _XYRows,
)


class _Call:
    def __init__(self, fn, *args):
        self.fn, self.args = fn, args

    def __reduce__(self):
        return self.fn, self.args


def _solution(triangles=((0, 1, 2),)):
    xy = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
    return LeanSolution(
        problem=LeanProblem([LeanLayer("Top", 1.0, Point(0, 0).buffer(1))]),
        layer_solutions=[LeanLayerSolution(
            [xy], [np.array(triangles, dtype=np.int32)], [np.zeros(3)], [None])])


@pytest.mark.parametrize("payload", [
    lambda marker: _Call(os.system, f"echo x > {marker}"),
    lambda marker: _Call(os.mkdir, str(marker)),
    lambda marker: _Call(eval, f"open({str(marker)!r}, 'w')"),
    lambda marker: _Call(getattr, np.ndarray, "tofile"),
    lambda marker: _Call(np.load, str(marker)),
])
def test_code_in_a_solution_is_refused(tmp_path, payload):
    marker = tmp_path / "ran"
    path = tmp_path / "bad.pkl"
    path.write_bytes(pickle.dumps({"solution": payload(marker), "metadata": {}}))
    with pytest.raises(pickle.UnpicklingError):
        _load_solution_pickle(path)
    assert not marker.exists()


@pytest.mark.parametrize("name", ["__init__.__globals__", "np", "import_module", "pickle"])
def test_only_record_classes_of_a_listed_module_load(name):
    # STACK_GLOBAL follows dots, so a listed module must not lead further.
    stream = (b"\x80\x04\x8c\x12fypa.lean_solution\x8c"
              + bytes([len(name)]) + name.encode() + b"\x93.")
    with pytest.raises(safe_pickle.UnsafePickleError):
        safe_pickle.loads(stream)


def test_arrays_cannot_be_laid_over_raw_addresses():
    for call in (
        _Call(np.ndarray, (1,), np.dtype("O"), bytearray(8)),
        _Call(np._core.numeric._frombuffer, bytearray(8), np.dtype("O"), (1,), "C"),
    ):
        with pytest.raises(pickle.UnpicklingError):
            safe_pickle.loads(pickle.dumps(call))


def test_a_pickled_dtype_cannot_be_altered():
    class Altered:
        def __reduce__(self):
            return np.dtype, ("O", False, True), (3, "|", None, None, None, -1, -1, 0)
    dtype = safe_pickle.loads(pickle.dumps(Altered()))
    assert dtype is np.dtype("O") and dtype.hasobject
    with pytest.raises(safe_pickle.UnsafePickleError):
        safe_pickle.loads(pickle.dumps(np.zeros(2, dtype=[("a", "O"), ("b", "i4")])))


def test_what_fypa_writes_still_loads():
    rows = np.arange(12.0).reshape(6, 2)
    value = {
        "c": rows, "fortran": np.asfortranarray(rows), "strided": rows[::2],
        "ints": np.arange(4, dtype=np.uint8), "bools": np.array([True, False]),
        "objects": np.array(["a", None], dtype=object), "empty": np.zeros((0, 3)),
        "scalar": np.float64(1.5), "int": np.int32(3), "flag": np.bool_(True),
        "sets": ({1}, frozenset({2})), "path": Path("a") / "b",
        "map": defaultdict(list, {1: [2]}), "ring": LinearRing([(0, 0), (1, 0), (1, 1)]),
    }
    for protocol in (4, 5):
        got = safe_pickle.loads(pickle.dumps(value, protocol))
        assert got.keys() == value.keys()
        for key, want in value.items():
            if isinstance(want, np.ndarray):
                np.testing.assert_array_equal(got[key], want)
                assert got[key].dtype == want.dtype
            else:
                assert got[key] == want and type(got[key]) is type(want), key
    packed = _PackedRings(_XYRows(rows), [2, 0, 4])
    assert safe_pickle.loads(pickle.dumps(packed)) == pickle.loads(pickle.dumps(packed))


def test_solution_file_loads_and_a_damaged_mesh_is_refused(tmp_path):
    path = tmp_path / "s.pkl"
    path.write_bytes(pickle.dumps({"solution": _solution(), "metadata": {"k": 1}}))
    solution, metadata = _load_solution_pickle(path)
    assert metadata == {"k": 1} and solution.problem.layers[0].name == "Top"
    path.write_bytes(pickle.dumps({"solution": _solution(((0, 1, 9),)), "metadata": {}}))
    with pytest.raises(ValueError, match="mesh is damaged"):
        _load_solution_pickle(path)


def _classes_in(hint):
    if isinstance(hint, type):
        yield hint
    for arg in typing.get_args(hint):
        yield from _classes_in(arg)


def test_every_record_a_cached_design_holds_is_allowed():
    """A class missing here would quietly turn every reopen into a full
    re-extract, so follow the declared field types from the top."""
    from fypa.altium.annotations import AnnotationResult
    from fypa.altium.extract import ExtractedProject
    from fypa.altium_geometry import GeometryLayer
    from fypa.viewer.features import BoardFeatures

    todo = [ExtractedProject, GeometryLayer, AnnotationResult, LeanSolution, BoardFeatures]
    seen = set()
    while todo:
        cls = todo.pop()
        if cls in seen or not dataclasses.is_dataclass(cls):
            continue
        seen.add(cls)
        assert safe_pickle._resolve(cls.__module__, cls.__name__) is cls
        for hint in typing.get_type_hints(cls, vars(sys.modules[cls.__module__])).values():
            todo += _classes_in(hint)
    assert len(seen) > 20


def test_external_references_are_refused():
    buffer = io.BytesIO()
    pickler = pickle.Pickler(buffer)
    pickler.persistent_id = lambda obj: "x" if obj == "ref" else None
    pickler.dump(["ref"])
    with pytest.raises(pickle.UnpicklingError):
        safe_pickle.loads(buffer.getvalue())
