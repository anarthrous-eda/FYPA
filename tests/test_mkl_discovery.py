"""PARDISO runtime discovery in a Windows wheel or a frozen installation."""
from __future__ import annotations

import builtins
import ctypes.util
import os
import sys

import pytest

from pdnsolver import solver as S


@pytest.fixture
def windows_venv(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: None)
    local = tmp_path / "Library" / "bin"
    local.mkdir(parents=True)
    return local


def test_versioned_wheel_runtime_and_existing_path(windows_venv, monkeypatch):
    (windows_venv / "mkl_rt_other.dll").touch()
    assert S._windows_mkl_runtime() is None
    dll = windows_venv / "mkl_rt.3.dll"
    dll.touch()
    assert S._windows_mkl_runtime() == str(dll)
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: "on-path.dll")
    assert S._windows_mkl_runtime() is None


def test_runtime_in_frozen_bundle(windows_venv, tmp_path, monkeypatch):
    (windows_venv / "mkl_rt.3.dll").touch()
    bundle = tmp_path / "frozen" / "_internal"
    bundle.mkdir(parents=True)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    assert S._windows_mkl_runtime() is None
    dll = bundle / "mkl_rt.dll"
    dll.touch()
    assert S._windows_mkl_runtime() == str(dll)


def test_override_and_fallback_on_unusable_runtime(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delitem(sys.modules, "pypardiso", raising=False)
    monkeypatch.setattr(S, "_windows_mkl_runtime", lambda: "unusable.dll")
    original = builtins.__import__
    paths = []

    def load(name, *args, **kwargs):
        if name != "pypardiso":
            return original(name, *args, **kwargs)
        paths.append(os.environ.get("PYPARDISO_MKL_RT"))
        if paths[-1] == "unusable.dll":
            raise OSError("bad DLL")
        return "usable"

    monkeypatch.setattr(builtins, "__import__", load)
    monkeypatch.setenv("PYPARDISO_MKL_RT", "explicit.dll")
    assert S._import_pardiso() == "usable"
    assert paths == ["explicit.dll"]
    monkeypatch.delenv("PYPARDISO_MKL_RT")
    assert S._import_pardiso() == "usable"
    assert paths == ["explicit.dll", "unusable.dll", None]
    assert "PYPARDISO_MKL_RT" not in os.environ


def test_frozen_cache_follows_embedded_solver_and_reader(monkeypatch, tmp_path):
    from fypa import cli
    from fypa.altium import extract

    binary = tmp_path / "FYPA.exe"
    binary.write_bytes(b"first frozen archive")
    prj = tmp_path / "board.PrjPcb"
    prj.touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(binary))

    def keys():
        return (extract._code_identity(), cli._design_info_fingerprint(prj),
                cli._project_fingerprint(prj))

    try:
        before = keys()
        assert before[0]["extract_src"] == before[1]["tool_source_hashes"][str(binary)]
        assert before == keys()
        assert extract._frozen_tool_hash.cache_info().currsize == 1
        binary.write_bytes(b"other frozen archive")
        extract._frozen_tool_hash.cache_clear()  # simulate a fresh process
        assert all(a != b for a, b in zip(before, keys(), strict=True))
    finally:
        extract._frozen_tool_hash.cache_clear()


def test_design_and_solve_cache_distinguish_reader_versions(monkeypatch, tmp_path):
    import importlib.metadata

    from fypa import cli

    def keys():
        return (cli._design_info_fingerprint(prj), cli._project_fingerprint(prj))

    prj = tmp_path / "board.PrjPcb"
    prj.touch()
    before = keys()
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "replacement")
    assert all(a != b for a, b in zip(before, keys(), strict=True))
