"""Build the optional native DC kernels with the active Python and NumPy.

Run from the FYPA root with `uv run --no-sync python scripts/build_native.py`.
Use --zig PATH on Windows if the Visual C++ build tools are unavailable.
Use --clipper-sdist PATH for the independent parallel copper union extension.
The build is offline and verifies the source archive before opening it.
"""
import argparse
import hashlib
import io
import os
import subprocess
import sys
import sysconfig
import tarfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path("pdnsolver/_native.cpp")
FUSE = Path("fypa/_clipper_native.cpp")
BUILD = Path("build/native")
CLIPPER = BUILD / "clipper2"
# The pyclipr 0.1.8 source distribution in uv.lock.
_SDIST_HASH = "ff8360330f827dc4801a57cd18d3bc925814b6a9a05f14be1e0f8f72cc27488f"


def _extract_engine(archive: Path) -> None:
    """Use only the exact Clipper2 release used by the supported binding."""
    with archive.open("rb") as stream:
        data = stream.read(4_553_790 + 1)
    if hashlib.sha256(data).hexdigest() != _SDIST_HASH:
        raise ValueError("Expected the pyclipr 0.1.8 source archive pinned in uv.lock.")
    base = "pyclipr-0.1.8/external/clipper2/"
    lib = base + "CPP/Clipper2Lib/"
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            name = member.name
            if name == base + "LICENSE":
                target = CLIPPER / "LICENSE"
            elif name == lib + "src/clipper.engine.cpp":
                target = CLIPPER / "clipper.engine.cpp"
            elif name.startswith(lib + "include/clipper2/") and name.endswith(".h"):
                target = CLIPPER / "include/clipper2" / Path(name).name
            else:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source:
                target.write_bytes(source.read())
    notice = CLIPPER / "LICENSE"
    notice.write_bytes(b"Clipper2, Copyright Angus Johnson 2010-2025\n\n" + notice.read_bytes())


def _zig_build(zig: Path, copper: bool) -> None:
    python_lib = Path(sys.base_prefix) / "libs" / f"python{sys.version_info[0]}{sys.version_info[1]}.lib"
    # Target the baseline CPU for distribution to older machines.
    flags = [
        "-mcpu=baseline", "-shared", "-O3", "-ffp-contract=off", "-fno-fast-math",
        "-fno-strict-aliasing", "-I" + sysconfig.get_path("include"), "-I" + np.get_include(),
    ]
    BUILD.mkdir(parents=True, exist_ok=True)
    output = SOURCE.with_suffix(sysconfig.get_config_var("EXT_SUFFIX"))
    subprocess.run([
        str(zig), "cc", *flags, "-x", "c++", "-fno-exceptions", "-fno-rtti", "-nostdlib++",
        str(ROOT / SOURCE), "-x", "none", str(python_lib), "-o", output.name,
    ], cwd=BUILD, check=True)
    (BUILD / output.name).replace(output)
    if copper:
        output = FUSE.with_suffix(sysconfig.get_config_var("EXT_SUFFIX"))
        subprocess.run([
            str(zig), "c++", *flags, "-std=c++17", "-DUSINGZ=1", "-DNDEBUG",
            "-I" + str(ROOT / CLIPPER / "include"), str(ROOT / FUSE),
            str(ROOT / CLIPPER / "clipper.engine.cpp"), str(python_lib), "-o", output.name,
        ], cwd=BUILD, check=True)
        (BUILD / output.name).replace(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", type=Path, help="Path to zig.exe (Windows only)")
    parser.add_argument("--clipper-sdist", type=Path, help="Local pyclipr-0.1.8.tar.gz for copper union")
    args = parser.parse_args()
    if args.zig and sys.platform != "win32":
        parser.error("Use the default system compiler on this platform.")
    zig = args.zig.resolve() if args.zig else None
    sdist = args.clipper_sdist.resolve() if args.clipper_sdist else None
    os.chdir(ROOT)
    if sdist:
        try:
            _extract_engine(sdist)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    if zig:
        _zig_build(zig, sdist is not None)
        return

    from setuptools import Extension, setup

    flags = (["/O2", "/fp:strict"] if sys.platform == "win32" else
             ["-O3", "-fno-fast-math", "-ffp-contract=off", "-fno-strict-aliasing"])
    modules = [Extension(
        "pdnsolver._native", [str(SOURCE)], include_dirs=[np.get_include()],
        extra_compile_args=flags, language="c++",
    )]
    if sdist:
        standard = ["/std:c++17", "/EHsc"] if sys.platform == "win32" else ["-std=c++17"]
        modules.append(Extension(
            "fypa._clipper_native", [str(FUSE), str(CLIPPER / "clipper.engine.cpp")],
            include_dirs=[np.get_include(), str(CLIPPER / "include")],
            define_macros=[("USINGZ", "1")], extra_compile_args=flags + standard, language="c++",
        ))
    setup(packages=[], ext_modules=modules, script_args=["build_ext", "--inplace", "--force"])


if __name__ == "__main__":
    main()
