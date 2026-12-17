"""Per-user, on-demand Windows CUDA setup. Does not invoke an installer or pip."""

from __future__ import annotations

import ctypes as ct
import hashlib
import multiprocessing as mp
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

_MIB = 1 << 20
Progress = Callable[[str, int], None]
Cancelled = Callable[[], bool]


@dataclass(frozen=True)
class _Wheel:
    label: str
    folder: str
    path: str
    size: int
    sha256: str
    dlls: tuple[str, ...]


# Windows x64 artifacts from the exact releases in packaging/cuda-windows.txt.
# Pin the bytes here so first use needs neither a package resolver nor a
# remotely supplied manifest. The same constants ship in the frozen app.
_WHEELS = (
    _Wheel("cuDSS", "cu12",
           "57/d4/b95515f604ea238363f6079a6d2fde3e0b5ac13d022310e3859174435477/"
           "nvidia_cudss_cu12-1.0.0.35-py3-none-win_amd64.whl", 218_489_456,
           "8526cf87914a2f047f2e470778f4665bf76794e3e2ffc541e3847d25e8b82b07",
           ("cudss64_1.dll", "cudss_mtlayer_vcomp14064_1.dll")),
    _Wheel("CUDA runtime", "cuda_runtime",
           "59/df/e7c3a360be4f7b93cee39271b792669baeb3846c58a4df6dfcf187a7ffab/"
           "nvidia_cuda_runtime_cu12-12.9.79-py3-none-win_amd64.whl", 3_591_604,
           "8e018af8fa02363876860388bd10ccb89eb9ab8fb0aa749aaf58430a9f7c4891",
           ("cudart64_12.dll",)),
    _Wheel("NVRTC", "cuda_nvrtc",
           "52/de/823919be3b9d0ccbf1f784035423c5f18f4267fb0123558d58b813c6ec86/"
           "nvidia_cuda_nvrtc_cu12-12.9.86-py3-none-win_amd64.whl", 76_408_187,
           "72972ebdcf504d69462d3bcd67e7b81edd25d0fb85a2c46d3ea3517666636349",
           ("nvrtc64_120_0.dll", "nvrtc-builtins64_129.dll")),
    _Wheel("cuBLAS", "cublas",
           "45/a1/a17fade6567c57452cfc8f967a40d1035bb9301db52f27808167fbb2be2f/"
           "nvidia_cublas_cu12-12.9.1.4-py3-none-win_amd64.whl", 553_153_899,
           "1e5fee10662e6e52bd71dec533fbbd4971bb70a5f24f3bc3793e5c2e9dc640bf",
           ("cublas64_12.dll", "cublasLt64_12.dll")),
)
# Individual SHA-256 values from the pinned wheels' RECORD files. Check
# them on explicit setup or retest, never on the time-critical solve path.
_DLL_HASHES = {
    "cublas64_12.dll": "90052a83efd1b57a8e3616a6590b335855f81b814a4f16eecb7b5bf6d1b1d4eb",
    "cublasLt64_12.dll": "c3a05ea244c937314afec09f87b91f814c7e27977681f6c67eb51bb06ced3a4a",
    "nvrtc-builtins64_129.dll": "c405226b0b394ed8bdc593bb1419b94a989f93248ed2873e8f2e0e27c1688ca1",
    "nvrtc64_120_0.dll": "0cc63349fedffeec1660b30955e8028b6e4e4c26cf1e41c56dc4569fd5eca82c",
    "cudart64_12.dll": "760c38928bbe5759f7b31ed6692599eb7ec83cedd5702e84c2b72028a89837e1",
    "cudss64_1.dll": "eff4769f0cdd015f35c97e8a59eaeb05fe6a70b8ad7fbb9fe6f1a718a5753d6e",
    "cudss_mtlayer_vcomp14064_1.dll": "c3ec18c93e88f18ea90949f6ad27bc43b7fdd86852a5e17f966b4ec722b9a2f3",
}
_DRIVER_DLL = "nvcuda.dll"  # System driver, never collect it into the frozen app.
DOWNLOAD_MIB = round(sum(w.size for w in _WHEELS) / _MIB)
_RELEASE = hashlib.sha256("".join(w.sha256 for w in _WHEELS).encode()).hexdigest()[:16]


def supported() -> bool:
    return sys.platform == "win32" and sys.maxsize > 2**32


def _destination() -> Path:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    if not local.is_absolute():
        raise OSError("Windows local application data folder is unavailable.")
    return local / "FYPA" / "cuda" / _RELEASE


def _check_files(root: Path) -> Path:
    if not root.is_absolute():
        raise ValueError("FYPA_CUDSS_ROOT must be absolute")
    for wheel in _WHEELS:
        for dll in wheel.dlls:
            if not (root / wheel.folder / "bin" / dll).is_file():
                raise FileNotFoundError(f"Missing CUDA dependency {dll}")
    return root.resolve()


def library_root() -> Path:
    """Find a runtime without any network activity, including on CLI solves."""
    configured = os.getenv("FYPA_CUDSS_ROOT")
    if configured:
        return _check_files(Path(configured))
    if supported() and os.getenv("LOCALAPPDATA"):
        managed = _destination() / "nvidia"
        if managed.is_dir():
            return _check_files(managed)
    from importlib.metadata import distribution
    return _check_files(Path(str(distribution("nvidia-cudss-cu12").locate_file("nvidia"))))


def installed() -> bool:
    try:
        library_root()
    except (OSError, ValueError, ImportError):
        return False
    return True


def _check(cancelled: Cancelled) -> None:
    if cancelled():
        raise CancelledError


def _verified(root: Path, cancelled: Cancelled) -> bool:
    for wheel in _WHEELS:
        for dll in wheel.dlls:
            digest = hashlib.sha256()
            with (root / wheel.folder / "bin" / dll).open("rb") as source:
                while block := source.read(_MIB):
                    _check(cancelled)
                    digest.update(block)
            if digest.hexdigest() != _DLL_HASHES[dll]:
                return False
    return True


def _probe_child(pipe) -> None:
    """Keep even the NVIDIA driver out of the GUI and its DLL search path."""
    try:
        try:
            driver = ct.WinDLL(_DRIVER_DLL, winmode=0x800)  # System32 only
        except OSError as exc:
            raise RuntimeError("Install or update the NVIDIA graphics driver first.") from exc
        count = ct.c_int()
        if driver.cuInit(0) or driver.cuDeviceGetCount(ct.byref(count)) or count.value < 1:
            raise RuntimeError("No usable NVIDIA GPU found. Check the graphics driver.")
        version = ct.c_int()
        if driver.cuDriverGetVersion(ct.byref(version)) or version.value < 12000:
            raise RuntimeError("Update the NVIDIA graphics driver for CUDA 12.")
        device = ct.c_int()
        name = ct.create_string_buffer(256)
        if driver.cuDeviceGet(ct.byref(device), 0) or driver.cuDeviceGetName(
                name, len(name), device.value):
            raise RuntimeError("Could not identify the first NVIDIA GPU.")
        try:
            ct.WinDLL("vcomp140.dll")
        except OSError as exc:
            raise RuntimeError("Install the Microsoft Visual C++ x64 Redistributable first.") from exc
        pipe.send((True, name.value.decode("utf-8", "replace")))
    except Exception as exc:
        pipe.send((False, str(exc)))
    finally:
        pipe.close()


def _probe(cancelled: Cancelled) -> str:
    if not supported():
        raise RuntimeError("CUDA setup requires 64-bit Windows.")
    ctx = mp.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_probe_child, args=(writer,), daemon=True)
    with reader, writer:
        process.start()
        writer.close()
        try:
            end = time.monotonic() + 30
            while not reader.poll(0.1):
                _check(cancelled)
                if not process.is_alive() or time.monotonic() > end:
                    raise RuntimeError("The NVIDIA driver check did not respond.")
            ok, message = reader.recv()
            if not ok:
                raise RuntimeError(message)
            return message
        except EOFError as exc:
            raise RuntimeError("Could not start the NVIDIA driver.") from exc
        finally:
            process.join(0.3)
            if process.is_alive():
                process.terminate()
                process.join(2)
            if not process.is_alive():
                process.close()


def _download(wheel: _Wheel, dest: Path, before: int, progress: Progress,
              cancelled: Cancelled) -> None:
    from urllib.error import URLError
    from urllib.request import urlopen

    total = sum(w.size for w in _WHEELS)
    url = "https://files.pythonhosted.org/packages/" + wheel.path
    digest = hashlib.sha256()
    received = 0
    try:
        with urlopen(url, timeout=15) as response, dest.open("xb") as out:
            while True:
                _check(cancelled)
                block = response.read(_MIB)
                if not block:
                    break
                received += len(block)
                if received > wheel.size:
                    raise ValueError(f"Unexpected size for {wheel.label}.")
                digest.update(block)
                out.write(block)
                done = before + received
                progress(f"Downloading {wheel.label}  ·  {done // _MIB} of {DOWNLOAD_MIB} MiB",
                         int(90 * done / total))
    except (URLError, TimeoutError, ConnectionError) as exc:
        raise RuntimeError("Download interrupted. Check your connection to PyPI and try again.") from exc
    if received != wheel.size or digest.hexdigest() != wheel.sha256:
        raise ValueError(f"Could not verify {wheel.label}. No files were installed. Try again.")


def _unpack(wheel: _Wheel, archive: Path, stage: Path, cancelled: Cancelled) -> None:
    # Only select known DLLs and their associated notices. Never execute
    # wheel code or interpret a member name as a destination path.
    folder = stage / "nvidia" / wheel.folder / "bin"
    folder.mkdir(parents=True)
    package = wheel.path.rsplit("/", 1)[1].split("-py3-")[0]
    license_name = "LICENSE.txt" if wheel.folder == "cu12" else "License.txt"
    members = [(f"nvidia/{wheel.folder}/bin/{dll}", folder / dll) for dll in wheel.dlls]
    members.append((f"{package}.dist-info/licenses/{license_name}", folder.parent / license_name))
    with ZipFile(archive) as data:
        for name, path in members:
            with data.open(name) as src, path.open("xb") as dst:
                while block := src.read(_MIB):
                    _check(cancelled)
                    dst.write(block)


def _test_solver(root: Path, cancelled: Cancelled) -> None:
    """Require an actual verified GPU result. No CPU fallback for this test."""
    import numpy as np
    from scipy.sparse import csc_matrix

    from fypa import _cudss
    from pdnsolver import solver

    a = csc_matrix(np.array([[3., -1., 1.], [-1., 2., 0.], [1., 0., 0.]]))
    b = np.array([1., 0., 2.])
    client = _cudss._Client(root)
    try:
        with _cudss.interruptible(cancelled, lambda active: None):
            x = client.solve(a, b, True, solver._csr_fingerprint(a), solver._available_memory)
            _cudss._verify(a, x, b, 1e-8, 1e-9)
    finally:
        client.close(force=cancelled())


def _publish(stage: Path, destination: Path, cancelled: Cancelled) -> None:
    # A second FYPA instance may have finished while we downloaded. Leave
    # healthy installs alone. Preserve any damaged directory, including files
    # we do not own, outside the temporary directory that gets deleted.
    if not destination.exists():
        try:
            stage.rename(destination)
            return
        except FileExistsError:
            pass
    root = destination / "nvidia"
    try:
        _check_files(root)
    except FileNotFoundError:
        pass
    else:
        if _verified(root, cancelled):
            return
    _check(cancelled)
    backup = Path(tempfile.mkdtemp(prefix="incomplete-", dir=destination.parent)) / "runtime"
    destination.rename(backup)
    try:
        stage.rename(destination)
    except OSError:
        if not destination.exists():
            backup.rename(destination)
        raise


def setup(progress: Progress, cancelled: Cancelled, *, allow_download: bool = True) -> str:
    """Only called on explicit user action. Return the tested device name."""
    _check(cancelled)
    progress("Checking the NVIDIA driver and GPU…", -1)
    device = _probe(cancelled)
    _check(cancelled)

    def test(root):
        progress(f"Testing a double-precision solve on {device}…", -1)
        try:
            _test_solver(root, cancelled)
        except CancelledError:
            raise
        except Exception as exc:
            raise RuntimeError(f"GPU test failed on {device}. {exc}") from exc
        _check(cancelled)

    if os.getenv("FYPA_CUDSS_ROOT"):
        try:
            root = library_root()
        except (OSError, ValueError) as exc:
            raise RuntimeError("Check the CUDA folder specified by FYPA_CUDSS_ROOT.") from exc
        test(root)
        return device

    destination = _destination()
    if installed():
        root = library_root()
        progress("Checking installed CUDA libraries…", -1)
        if root != (destination / "nvidia").resolve() or _verified(root, cancelled):
            test(root)
            return device
    if not allow_download:
        raise RuntimeError("CUDA files are missing or damaged. Enable again to repair them.")
    _check(cancelled)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(destination.parent).free < 2 << 30:
        raise OSError("Free at least 2 GiB on the Windows profile drive and try again.")
    with tempfile.TemporaryDirectory(prefix="setup-", dir=destination.parent) as tmp:
        work = Path(tmp)
        stage = work / "runtime"
        before = 0
        for wheel in _WHEELS:
            _check(cancelled)
            progress(f"Connecting to PyPI for {wheel.label}…", -1)
            archive = work / "package.whl"
            _download(wheel, archive, before, progress, cancelled)
            progress(f"Installing {wheel.label}…", -1)
            _unpack(wheel, archive, stage, cancelled)
            archive.unlink()
            before += wheel.size
        _check(cancelled)
        test(_check_files(stage / "nvidia"))
        _publish(stage, destination, cancelled)
    return device
