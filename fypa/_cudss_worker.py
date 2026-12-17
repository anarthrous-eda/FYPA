"""Optional Windows x64 cuDSS 1.0 worker. Never load CUDA into the GUI.

One resident double-precision factor, one synchronous request at a time.
The parent verifies every answer against the original equations. All
pointers passed to the native libraries stay in this process.
"""

from __future__ import annotations

import ctypes as ct
import os
import time
from contextlib import ExitStack
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path
from typing import NamedTuple

# cuDSS 1.0.0 and CUDA 12.9 enum values, from cudss_data_types.h and
# library_types.h. Check the loaded ABI *before* creating any matrix.
_ANALYZE, _FACTOR, _REFACTOR, _SOLVE = 3, 4, 8, 1008
_REAL64, _INT32 = 1, 10
_GENERAL, _SYMMETRIC = 0, 1
_FULL, _LOWER = 0, 1
_INFO, _MEMORY_ESTIMATES = 0, 13
_HOST_THREADS, _SOLVE_MODE, _IR_STEPS = 14, 4, 5
_TO_DEVICE, _TO_HOST = 1, 2
_MIB = 1 << 20
_ERRORS = ("success", "not initialized", "allocation failed", "invalid value",
           "unsupported", "execution failed", "internal error", "refinement failed")


class Request(NamedTuple):
    """A shared block contains RHS/output, then optional CSR data, columns, offsets."""

    operation: str
    segment: str
    n: int
    nrhs: int
    nnz: int
    symmetric: bool
    digest: str
    pattern: str
    host_budget: int

    @property
    def rhs_bytes(self) -> int:
        return self.n * self.nrhs * 8

    @property
    def size(self) -> int:
        size = self.rhs_bytes
        if self.operation in ("new", "refactor"):
            size += self.nnz * 8
        if self.operation == "new":
            size += (self.n + 1 + self.nnz) * 4
        return size


class _Runtime:
    """Load versioned DLLs by absolute path. Child-only search path for NVRTC."""

    def __init__(self, root: Path):
        paths = [root / name / "bin" for name in
                 ("cu12", "cuda_runtime", "cuda_nvrtc", "cublas")]
        self.search = [os.add_dll_directory(str(folder)) for folder in paths]
        os.environ["PATH"] = os.pathsep.join([*map(str, paths), os.environ["PATH"]])
        cuda = ct.WinDLL(str(paths[1] / "cudart64_12.dll"))
        dss = ct.WinDLL(str(paths[0] / "cudss64_1.dll"))
        self.thread_lib = os.fsencode(paths[0] / "cudss_mtlayer_vcomp14064_1.dll")
        p, i, q, z = ct.c_void_p, ct.c_int, ct.c_int64, ct.c_size_t
        ptr = ct.POINTER
        error = cuda.cudaGetErrorString
        error.argtypes = [i]
        error.restype = ct.c_char_p

        def bind(dll, name, *args):
            native = getattr(dll, name)
            native.argtypes = list(args)
            native.restype = i

            def call(*values):
                code = native(*values)
                if code:
                    if dll is cuda:
                        reason = (error(code) or b"unknown").decode("ascii", "replace")
                    else:
                        reason = _ERRORS[code] if 0 < code < len(_ERRORS) else "unknown"
                    raise RuntimeError(f"{name} failed ({code}, {reason})")
            return call

        prop = bind(dss, "cudssGetProperty", i, ptr(i))
        version = []
        for k in range(3):
            v = i()
            prop(k, ct.byref(v))
            version.append(v.value)
        runtime_version = i()
        bind(cuda, "cudaRuntimeGetVersion", ptr(i))(ct.byref(runtime_version))
        if version != [1, 0, 0] or runtime_version.value != 12090:
            raise RuntimeError(f"Untested cuDSS {version} or CUDA {runtime_version.value}")

        self.allocate = bind(cuda, "cudaMalloc", ptr(p), z)
        self.release = bind(cuda, "cudaFree", p)
        self.copy = bind(cuda, "cudaMemcpy", p, p, z, i)
        self.sync = bind(cuda, "cudaDeviceSynchronize")
        self.memory = bind(cuda, "cudaMemGetInfo", ptr(z), ptr(z))
        self.create = bind(dss, "cudssCreate", ptr(p))
        self.destroy = bind(dss, "cudssDestroy", p)
        self.threading = bind(dss, "cudssSetThreadingLayer", p, ct.c_char_p)
        self.config = bind(dss, "cudssConfigCreate", ptr(p))
        self.free_config = bind(dss, "cudssConfigDestroy", p)
        self.setting = bind(dss, "cudssConfigSet", p, i, p, z)
        self.data = bind(dss, "cudssDataCreate", p, ptr(p))
        self.free_data = bind(dss, "cudssDataDestroy", p, p)
        self.query = bind(dss, "cudssDataGet", p, p, i, p, z, ptr(z))
        self.dense = bind(dss, "cudssMatrixCreateDn", ptr(p), q, q, q, p, i, i)
        self.csr = bind(dss, "cudssMatrixCreateCsr", ptr(p), q, q, q, p, p, p, p,
                        i, i, i, i, i, i)
        self.free_matrix = bind(dss, "cudssMatrixDestroy", p)
        self.execute = bind(dss, "cudssExecute", p, i, p, p, p, p, p)
        bind(cuda, "cudaSetDevice", i)(0)
        self.sync()

    def require_memory(self, size: int) -> int:
        """Leave desktop headroom before upload, factorization and larger batches."""
        free, total = ct.c_size_t(), ct.c_size_t()
        self.memory(ct.byref(free), ct.byref(total))
        reserve = max(1024 * _MIB, total.value // 8)
        if size < 0 or size + reserve > free.value:
            raise MemoryError(
                f"GPU memory budget exceeded ({size // _MIB} MiB requested, "
                f"{free.value // _MIB} MiB available with {reserve // _MIB} MiB reserved)")
        return free.value // _MIB


class _Factor(ExitStack):
    """Own one complete cuDSS factorization. Destroy all objects in reverse order."""

    def __init__(self, rt: _Runtime, req: Request, base: int, threads: int):
        super().__init__()
        self.rt = rt
        self.key = req
        self.handle = ct.c_void_p()
        self.config = ct.c_void_p()
        self.data = ct.c_void_p()
        self.matrix = ct.c_void_p()
        self.estimate = 0
        try:
            rt.require_memory(req.size + req.rhs_bytes)
            rt.create(ct.byref(self.handle))
            self.callback(rt.destroy, self.handle)
            if threads > 1:
                rt.threading(self.handle, rt.thread_lib)
            rt.config(ct.byref(self.config))
            self.callback(rt.free_config, self.config)
            self.set(_HOST_THREADS, threads)
            # Ill-scaled regulator rows can pass the normal tolerance
            # yet perturb a small terminal difference. Refine in FP64.
            self.set(_IR_STEPS, 2)
            rt.data(self.handle, ct.byref(self.data))
            self.callback(rt.free_data, self.handle, self.data)
            address = base + req.rhs_bytes

            def upload(size):
                nonlocal address
                device = self.buffer(self, size)
                rt.copy(device, address, size, _TO_DEVICE)
                address += size
                return device

            self.values = upload(req.nnz * 8)
            cols = upload(req.nnz * 4)
            offsets = upload((req.n + 1) * 4)
            rt.csr(ct.byref(self.matrix), req.n, req.n, req.nnz, offsets, None,
                   cols, self.values, _INT32, _INT32, _REAL64,
                   _SYMMETRIC if req.symmetric else _GENERAL,
                   _LOWER if req.symmetric else _FULL, 0)
            self.callback(rt.free_matrix, self.matrix)
        except BaseException:
            self.close()
            raise

    def buffer(self, lifetime, size):
        device = ct.c_void_p()
        self.rt.allocate(ct.byref(device), size)
        lifetime.callback(self.rt.release, device)
        return device

    def set(self, key, value):
        data = ct.c_int(value)
        self.rt.setting(self.config, key, ct.byref(data), ct.sizeof(data))

    def get(self, key, target):
        used = ct.c_size_t()
        self.rt.query(self.handle, self.data, key, ct.byref(target),
                      ct.sizeof(target), ct.byref(used))
        if used.value != ct.sizeof(target):
            raise RuntimeError(f"Unexpected cuDSS result size for query {key}")

    def phase(self, phase, solution, rhs):
        self.rt.execute(self.handle, phase, self.config, self.data, self.matrix,
                        solution, rhs)
        self.rt.sync()
        info = ct.c_int()
        self.get(_INFO, info)
        if info.value:
            raise ArithmeticError(f"cuDSS phase {phase} failed at pivot {info.value}")

    def run(self, req: Request, base: int) -> dict:
        rt = self.rt
        if ((req.n, req.nnz, req.pattern, req.symmetric) !=
                (self.key.n, self.key.nnz, self.key.pattern, self.key.symmetric)):
            raise RuntimeError("Sparse factor pattern changed")
        if req.operation != "refactor" and req.digest != self.key.digest:
            raise RuntimeError("Sparse factor values changed")
        # A later block of adjoints can be larger than the single RHS used
        # for analysis. Budget separately for data and refinement workspace.
        rt.require_memory(8 * req.rhs_bytes)

        with ExitStack() as stack:
            def dense():
                buffer = self.buffer(stack, req.rhs_bytes)
                matrix = ct.c_void_p()
                rt.dense(ct.byref(matrix), req.n, req.nrhs, req.n, buffer, _REAL64, 0)
                stack.callback(rt.free_matrix, matrix)
                return buffer, matrix

            src, rhs = dense()
            dst, solution = dense()
            rt.copy(src, base, req.rhs_bytes, _TO_DEVICE)
            # Input stores A.T. Its lower half corresponds to the original
            # upper half. LU needs the transpose only on forward requests.
            self.set(_SOLVE_MODE, int(req.operation != "adjoint" and not req.symmetric))
            if req.operation == "new":
                self.phase(_ANALYZE, solution, rhs)
                estimates = (ct.c_int64 * 16)()
                self.get(_MEMORY_ESTIMATES, estimates)
                # cuDSS 1.0 reports separate device and host peaks. Slot 6
                # must indicate a final estimate after symbolic analysis.
                self.estimate = estimates[1]
                if self.estimate <= 0 or estimates[6] != 2:
                    raise MemoryError("No final cuDSS memory estimate available")
                if not 0 <= estimates[3] < req.host_budget:
                    raise MemoryError("Insufficient host memory for cuDSS analysis")
                rt.require_memory(self.estimate + 8 * req.rhs_bytes)
                self.phase(_FACTOR, solution, rhs)
            elif req.operation == "refactor":
                rt.copy(self.values, base + req.rhs_bytes, req.nnz * 8, _TO_DEVICE)
                self.phase(_REFACTOR, solution, rhs)
                self.key = req
            self.phase(_SOLVE, solution, rhs)
            rt.copy(base, dst, req.rhs_bytes, _TO_HOST)
        return {"estimate_mib": self.estimate // _MIB, "free_mib": rt.require_memory(0)}


def run(pipe, root: Path, threads: int):
    """Do not touch the user's project, caches, or GUI in the CUDA process."""
    factor = None
    try:
        rt = _Runtime(root)
        while pipe.poll(15 if factor is None else 600):
            req = pipe.recv()
            if req is None:
                return
            if (not isinstance(req, Request) or req.operation not in
                    ("new", "forward", "adjoint", "refactor") or
                    min(req.n, req.nnz, req.nrhs) < 1 or
                    max(req.n, req.nnz, req.nrhs) >= 2**31):
                raise ValueError("Invalid cuDSS request")
            start = time.perf_counter()
            with ExitStack() as stack:
                shared = SharedMemory(name=req.segment)
                stack.callback(shared.close)
                view = shared.buf
                if view is None or shared.size < req.size:
                    raise ValueError("Truncated cuDSS transfer")
                address = ct.addressof(ct.c_char.from_buffer(view))
                if req.operation == "new":
                    if factor is not None:
                        factor.close()
                        factor = None
                    factor = _Factor(rt, req, address, threads)
                if factor is None:
                    raise RuntimeError("Missing cuDSS factor")
                stats = factor.run(req, address)
            stats["seconds"] = time.perf_counter() - start
            pipe.send(stats)
    except (EOFError, BrokenPipeError):
        pass
    except Exception as exc:
        try:
            pipe.send(f"{type(exc).__name__}: {exc}")
        except (EOFError, OSError):
            pass
    finally:
        pipe.close()
        if factor is not None:
            factor.close()
