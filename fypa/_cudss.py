"""Opt-in, isolated, double-precision sparse direct solves for FYPA.

The CPU path remains the default. The worker is disposable on any error,
including native failures and GUI interruption. It only owns device data.
The original system stays in the caller for verification and CPU fallback.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import logging
import multiprocessing as mp
import os
import sys
import threading
import time
from concurrent.futures import CancelledError
from contextvars import ContextVar
from dataclasses import dataclass
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path

import numpy as np

from fypa._cudss_worker import Request, run

log = logging.getLogger(__name__)
_MIN_DOF = 500_000
_TIMEOUT = 120.0
_HOST_RESERVE = 2 << 30
_active: _Client | None = None
_gate = threading.Lock()
_reset_pending = False
_interrupt: ContextVar = ContextVar("gpu_cancellation", default=None)


@contextlib.contextmanager
def interruptible(cancelled, protect):
    """Install GUI callbacks on the calling thread only."""
    token = _interrupt.set((cancelled, protect))
    try:
        yield
    finally:
        _interrupt.reset(token)


def _check():
    callbacks = _interrupt.get()
    if callbacks is not None and callbacks[0]():
        raise CancelledError


@contextlib.contextmanager
def _request_guard():
    callbacks = _interrupt.get()
    if callbacks is not None:
        callbacks[1](True)
    lock = _gate
    try:
        _check()
        if not lock.acquire(blocking=False):
            raise RuntimeError("GPU worker is busy with another solve")
        try:
            # If a reset arrived during the preceding request, release its
            # device state before a new transaction can inspect the factor.
            _consume_reset()
            yield
        finally:
            lock.release()
            if _reset_pending:
                _reset_when_idle()
    finally:
        if callbacks is not None:
            callbacks[1](False)


def _root() -> Path:
    configured = os.getenv("FYPA_CUDSS_ROOT")
    if configured:
        root = Path(configured)
        if not root.is_absolute():
            raise ValueError("FYPA_CUDSS_ROOT must be absolute")
    else:
        from importlib.metadata import distribution
        root = Path(str(distribution("nvidia-cudss-cu12").locate_file("nvidia")))
    for folder, dll in (
        ("cu12", "cudss64_1.dll"), ("cu12", "cudss_mtlayer_vcomp14064_1.dll"),
        ("cuda_nvrtc", "nvrtc64_120_0.dll"), ("cuda_nvrtc", "nvrtc-builtins64_129.dll"),
        ("cuda_runtime", "cudart64_12.dll"), ("cublas", "cublas64_12.dll"),
        ("cublas", "cublasLt64_12.dll"),
    ):
        if not (root / folder / "bin" / dll).is_file():
            raise FileNotFoundError(f"Missing CUDA dependency {dll}")
    return root.resolve()


def _process_reason():
    import __main__
    if os.name != "nt" or sys.maxsize <= 2**32:
        return "this cuDSS build requires 64-bit Windows"
    if mp.current_process().daemon or mp.parent_process() is not None:
        return "nested solver process"
    if not getattr(sys, "frozen", False):
        main = getattr(__main__, "__file__", None)
        # A Windows console launcher can contain __main__.py inside the
        # executable. spawn recognises the module entry point in that case.
        archive = (main and getattr(getattr(__main__, "__spec__", None), "name", None) == "__main__"
                   and Path(main).name == "__main__.py" and Path(main).parent.is_file())
        if not archive and (not main or not Path(main).is_file()):
            return "no importable Python entry point"
    return None


def _eligible(matrix, thermal):
    if thermal:
        return "the thermal loop must use its final conductivity matrix"
    reason = _process_reason()
    if reason:
        return reason
    n = matrix.shape[0]
    if n < _MIN_DOF:
        return f"small matrix ({n} unknowns)"
    if (matrix.shape != (n, n) or matrix.format != "csc"
            or matrix.dtype != np.float64 or not matrix.has_canonical_format
            or n >= 2**31 or not 0 < matrix.nnz < 2**31):
        return "unsupported sparse matrix layout"
    return None


def _ensure_host_memory(size, available):
    # Keep space for the caller, transfer, result and verification arrays.
    # The supplied Windows limit is the minimum of physical and commit headroom.
    budget = available() - 4 * size - _HOST_RESERVE
    if size <= 0 or budget <= 0:
        raise MemoryError(f"Not enough host memory for {size} bytes of shared data")
    return budget


class _Client:
    """Single factor, shared-memory bulk transfers, small synchronous control pipe."""

    def __init__(self, root):
        self.root = root
        self.last = None
        self.keep = False
        self.threads = min(16, os.cpu_count() or 1)
        ctx = mp.get_context("spawn")
        self.pipe, child = ctx.Pipe()
        self.process = ctx.Process(target=run, args=(child, root, self.threads),
                                   name="FYPA cuDSS", daemon=True)
        try:
            self.process.start()
        except BaseException:
            self.pipe.close()
            raise
        finally:
            child.close()

    def close(self, force=False):
        process, self.process = self.process, None
        if process is None:
            return
        if not force:
            with contextlib.suppress(OSError, EOFError):
                self.pipe.send(None)
        self.pipe.close()
        if not force:
            process.join(timeout=0.5)
        if process.is_alive():
            process.terminate()
        process.join(timeout=2.0)
        if not process.is_alive():
            process.close()

    def _rpc(self, req):
        self.pipe.send(req)
        until = time.monotonic() + _TIMEOUT
        while not self.pipe.poll(0.05):
            _check()
            if self.process is None:
                raise RuntimeError("CUDA worker was released")
            if not self.process.is_alive():
                raise RuntimeError(f"CUDA worker exited ({self.process.exitcode})")
            if time.monotonic() >= until:
                raise TimeoutError("CUDA worker timed out")
        _check()
        try:
            answer = self.pipe.recv()
        except EOFError as exc:
            raise RuntimeError("CUDA worker closed its pipe unexpectedly") from exc
        if not isinstance(answer, dict):
            raise RuntimeError(answer)
        if not {"estimate_mib", "free_mib", "seconds"}.issubset(answer):
            raise RuntimeError("Incomplete response from CUDA worker")
        return answer

    def solve(self, original, rhs, symmetric, digest, available, *, transpose=False):
        start = time.perf_counter()
        n = original.shape[0]
        if (rhs.dtype != np.float64 or rhs.ndim not in (1, 2)
                or rhs.shape[0] != n or not rhs.size or not np.isfinite(rhs).all()):
            raise ValueError("Invalid right-hand side")
        same = self.last is not None and self.last.symmetric == symmetric
        csr = None
        if same and self.last.digest == digest:
            operation = "adjoint" if transpose else "forward"
            pattern, nnz = self.last.pattern, self.last.nnz
        elif transpose:
            raise RuntimeError("The forward factor is no longer available")
        else:
            _ensure_host_memory(original.data.nbytes + rhs.nbytes, available)
            if not np.isfinite(original.data).all():
                raise ValueError("Non-finite matrix values")
            # A CSC matrix is already the CSR storage for its transpose.
            # Preserve ordering and avoid another allocation and permutation.
            csr = original.T
            if (csr.indices.dtype != np.int32 or csr.indptr.dtype != np.int32
                    or not csr.has_canonical_format):
                raise ValueError("cuDSS requires canonical 32-bit CSR indices")
            nnz = csr.nnz
            h = hashlib.sha256(csr.indptr)
            h.update(csr.indices)
            pattern = h.hexdigest()
            operation = "refactor" if same and self.last.pattern == pattern else "new"

        req = Request(operation, "", n, rhs.size // n, nnz, symmetric, digest, pattern, 0)
        req = req._replace(host_budget=_ensure_host_memory(req.size, available))
        _check()
        # The child consumes the RHS first and writes its answer into the
        # same segment. The caller's arrays remain unchanged even on failure.
        shared = SharedMemory(create=True, size=req.size)
        try:
            out = np.ndarray(rhs.shape, dtype=np.float64, buffer=shared.buf, order="F")
            out[...] = rhs
            if csr is not None:
                arrays = (csr.data,) if operation == "refactor" else (
                    csr.data, csr.indices, csr.indptr)
                offset = req.rhs_bytes
                for array in arrays:
                    np.ndarray(array.shape, dtype=array.dtype, buffer=shared.buf,
                               offset=offset)[...] = array
                    offset += array.nbytes
            _check()
            # Recheck after the shared page copies and after device work.
            # A different application may have consumed memory in the meantime.
            budget = min(req.host_budget, _ensure_host_memory(req.rhs_bytes, available))
            stats = self._rpc(req._replace(segment=shared.name, host_budget=budget))
            _ensure_host_memory(req.rhs_bytes, available)
            answer = out.copy(order="F")
            if available() <= _HOST_RESERVE:
                raise MemoryError("Host memory headroom fell below 2 GiB")
        finally:
            shared.close()
            shared.unlink()
        self.last = req
        self.keep = stats["estimate_mib"] <= min(2048, stats["free_mib"] // 3)
        log.info(
            "NVIDIA cuDSS 1.0 FP64 %s, %s, n=%d, rhs=%d, threads=%d, "
            "%.3f s including transfer (worker %.3f s), estimate=%d MiB, "
            "free=%d MiB, retain=%s",
            operation, "symmetric" if symmetric else "general", n, req.nrhs,
            self.threads, time.perf_counter() - start, stats["seconds"],
            stats["estimate_mib"], stats["free_mib"], self.keep)
        return answer


def prepare(n_vertices: int, available) -> None:
    """Overlap process and CUDA initialization with CPU system assembly.

    The final reduced matrix is still checked before proceeding. If no
    request is made the worker releases itself after a short idle timeout.
    """
    global _active
    if _active is not None or n_vertices < _MIN_DOF or _process_reason():
        return
    try:
        with _request_guard():
            if _active is None and available() > _HOST_RESERVE + (512 << 20):
                _active = _Client(_root())
    except CancelledError:
        raise
    except Exception as exc:
        # Forward selection retries with the actual matrix and diagnoses
        # any persistent runtime or compatibility failure.
        log.debug("Could not prepare the optional CUDA worker (%s)", exc)


def _retire(client, *, force=False):
    global _active
    if client is not None:
        if _active is client:
            _active = None
        client.close(force=force)


def _consume_reset():
    global _reset_pending
    if _reset_pending:
        _reset_pending = False
        _retire(_active)


def _reset_when_idle(*, protect=False):
    lock = _gate
    if not lock.acquire(blocking=False):
        return
    callbacks = _interrupt.get() if protect and _active is not None else None
    try:
        # Disposal can outlast the GUI's hard-cancel grace. Finish releasing
        # the process even when cancellation was already requested.
        if callbacks is not None:
            callbacks[1](True)
        _consume_reset()
    finally:
        lock.release()
        if callbacks is not None:
            callbacks[1](False)


def close(*, force=False):
    """Evict all device data on cache reset, mode changes, cancellation or exit."""
    global _gate, _reset_pending
    if force:
        # The terminated solve thread may have held the old gate.
        _gate = threading.Lock()
        _reset_pending = False
        _retire(_active, force=True)
        return
    # Never block the GUI on a worker request. If another thread owns
    # the gate it will consume this request immediately after releasing it.
    _reset_pending = True
    _reset_when_idle(protect=True)


atexit.register(close)


def _verify(matrix, result, rhs, rtol, atol):
    """Check each original equation column separately in double precision."""
    if result.shape != rhs.shape or not np.isfinite(result).all():
        raise ArithmeticError("Non-finite or malformed cuDSS answer")
    err = np.linalg.norm(matrix @ result - rhs, axis=0)
    # A stricter relative acceptance threshold is specific to the optional
    # accelerator. CPU tolerances and the absolute floor are unchanged.
    tol = np.maximum(atol, min(rtol, 1e-8) * np.linalg.norm(rhs, axis=0))
    if not np.isfinite(err).all() or not np.isfinite(tol).all() or np.any(err > tol):
        raise ArithmeticError(f"cuDSS residual exceeds tolerance ({np.max(err):.4g})")
    return float(np.max(err))


@dataclass
class Result:
    x: np.ndarray
    norm: float
    client: _Client
    digest: str
    symmetric: bool
    limits: tuple[float, float]
    failed: bool = False

    def adjoint(self, matrix, rhs, digest, available):
        if self.failed:
            return None
        try:
            with _request_guard():
                if self.client is not _active or self.digest != digest:
                    raise RuntimeError("Changed matrix or evicted forward factor")
                try:
                    lam = self.client.solve(
                        matrix, rhs, self.symmetric, digest, available, transpose=True)
                    _verify(matrix.T, lam, rhs, *self.limits)
                    _check()
                    return lam
                except BaseException:
                    _retire(self.client, force=True)
                    raise
        except CancelledError:
            close()
            raise
        except Exception as exc:
            self.failed = True
            log.warning("cuDSS adjoint failed (%s). Using the CPU solver.", exc)
            return None

    def finish(self):
        if not self.client.keep and self.client is _active:
            close()


def forward(matrix, rhs, symmetric, thermal, fingerprint, available, rtol, atol):
    """Return a verified answer and transpose capability, or None for CPU."""
    global _active
    try:
        reason = _eligible(matrix, thermal)
        if reason:
            close()
            log.info("Using the CPU solver for this request (%s).", reason)
            return None
        with _request_guard():
            try:
                _ensure_host_memory(matrix.data.nbytes + rhs.nbytes, available)
                root = _root()
                if (_active is None or _active.root != root
                        or _active.process is None or not _active.process.is_alive()):
                    _retire(_active)
                    _active = _Client(root)
                digest = fingerprint(matrix)
                x = _active.solve(matrix, rhs, symmetric, digest, available)
                norm = _verify(matrix, x, rhs, rtol, atol)
                _check()
                return Result(x, norm, _active, digest, symmetric, (rtol, atol))
            except BaseException:
                _retire(_active, force=True)
                raise
    except CancelledError:
        close()
        raise
    except Exception as exc:
        log.warning("cuDSS forward failed (%s). Using the CPU solver.", exc)
        return None
