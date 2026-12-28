# -*- mode: python ; coding: utf-8 -*-
#
# PyInstaller spec for FYPA  --  onedir build
#
# Run via packaging/build_dist.bat (venv activated), or manually from the
# project root:
#   pyinstaller packaging/FYPA.spec
#
# This spec lives in packaging/, but the project files it references sit one
# level up at the repo root. SPECPATH (injected by PyInstaller) is this file's
# own directory, so _REPO_ROOT below resolves correctly no matter what the
# current working directory is.

import os
import sys
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.metadata import PackageNotFoundError, files

from PyInstaller.utils.hooks import collect_submodules

_REPO_ROOT = os.path.abspath(os.path.join(SPECPATH, os.pardir))

# The example designs go beside FYPA.exe, copied at the end of this file.
# Listing them here first stops the build at once, with the reason, if one is
# missing.
sys.path.insert(0, SPECPATH)
import ship_examples
ship_examples.shipped_files()

# altium_monkey loads ~16 submodules via importlib.import_module at package
# import time (_mark_declared_public_surfaces) plus more in its lazy __getattr__.
# Static analysis misses these, so pull the whole package in explicitly.
_altium_monkey_submodules = collect_submodules('altium_monkey')

# The import worker enables extra indexes only for matching reader
# sources. Keep the reviewed files next to the packed bytecode so the
# same hashes as in development can be checked.
_reader_sources = {
    'altium_monkey.' + name: 'pyz+py'
    for name in (
        'altium_design', '_compiler_source', 'altium_design_compiler',
        'altium_compiled_design_support', 'altium_netlist_wire_connectivity',
        'altium_netlist_single_sheet', 'altium_netlist_model', 'altium_schdoc',
        '_harness_definitions', 'altium_record_sch__signal_harness',
        'altium_record_sch__bus', 'altium_record_sch__wire', 'altium_record_types',
        'altium_schlib_container', 'altium_utilities',
    )
}
try:
    _reader_files = files('altium-monkey') or []
except PackageNotFoundError:
    _reader_files = []
_reader_notices = [
    (str(item.locate()), 'licenses/altium-monkey/' + '/'.join(item.parts[2:-1]))
    for item in _reader_files
    if len(item.parts) >= 3 and item.parts[1] == 'licenses'
]
try:
    _reader_notices += [
        (str(item.locate()), 'licenses/allegro-brd-decoder')
        for item in files('allegro-brd-decoder') or []
        if len(item.parts) >= 3 and item.parts[1] == 'licenses'
    ]
except PackageNotFoundError:
    pass

# Only request extensions that match this interpreter.
_native_kernel = [
    f"{package}.{name}" for package, name in
    (('pdnsolver', '_native'), ('fypa', '_clipper_native'))
    if any(os.path.isfile(os.path.join(_REPO_ROOT, package, name + suffix))
           for suffix in EXTENSION_SUFFIXES)
]


def _pardiso_runtime():
    """Collect the installed wheels' CPU dispatch libraries and notices.

    pypardiso uses ctypes, then mkl_rt loads a CPU-specific kernel at run
    time. Static DLL scanning alone leaves a frozen solve on SuperLU.
    """
    if os.name != 'nt' or os.environ.get('FYPA_BUNDLE_MKL') == '0':
        return [], []
    libraries, notices = [], []
    for package in ('mkl', 'onemkl-license', 'intel-openmp'):
        try:
            entries = files(package)
        except PackageNotFoundError:
            entries = None
        if not entries:
            print(f"Skipping MKL bundle because the {package} wheel is missing.")
            return [], []
        for item in entries:
            name = item.name.lower()
            if name.endswith('.dll') and (
                name in ('libiomp5md.dll', 'libimalloc.dll')
                or name.startswith(('mkl_rt.', 'mkl_core.', 'mkl_intel_thread.',
                                    'mkl_sequential.', 'mkl_vml_', 'mkl_avx',
                                    'mkl_mc', 'mkl_def.'))
            ):
                libraries.append((str(item.locate()), '.'))
            elif name == 'license.txt' or name.startswith('third-party-programs'):
                notices.append((str(item.locate()), 'licenses/' + package))
    return libraries, notices


_solver_bins, _solver_notices = _pardiso_runtime()

# cascadio ships the Open CASCADE DLLs in a sibling directory.
from PyInstaller.utils.hooks import collect_delvewheel_libs_directory
_step_data, _step_bins = collect_delvewheel_libs_directory("cascadio")

a = Analysis(
    [os.path.join(_REPO_ROOT, 'FYPA.py')],
    pathex=[],
    binaries=_solver_bins + _step_bins,
    module_collection_mode=_reader_sources,
    datas=_step_data + _reader_notices + _solver_notices + [
        (os.path.join(SPECPATH, 'Clipper2-LICENSE.txt'), 'licenses/clipper2'),
        # Icon files used by the app window / taskbar
        (os.path.join(_REPO_ROOT, 'assets'), 'assets'),
    ],
    hiddenimports=_native_kernel + [
        "cascadio", "cascadio._core",
        # PyOpenGL resolves its platform backend and array handlers at runtime
        # via string-based imports - static analysis cannot see them.
        'OpenGL.platform.win32',
        'OpenGL.arrays.numpymodule',
        'OpenGL.arrays.ctypespointers',
        # PySide6 OpenGL modules imported in pdnsolver/ui.py and gl_mesh_viewer.py
        'PySide6.QtOpenGL',
        'PySide6.QtOpenGLWidgets',
        # scipy uses lazy sub-module loading; hooks sometimes miss these
        'scipy.sparse.linalg',
        'scipy.sparse.csgraph',
        # matplotlib non-interactive backend used internally for colormap work
        'matplotlib.backends.backend_agg',
        # Clipper2 fuse backend (compiled pybind11 ext) is imported behind a
        # try/except in fypa/_clipper_fuse.py, which PyInstaller's analysis can
        # skip - name it explicitly so the default fuse backend ships.
        'pyclipr', 'pyclipr.version',
        # Datasheet text for the Topology tab's Auto setup - imported behind a
        # try/except in fypa/autosetup/datasheets.py, like pyclipr above.
        'pypdf',
        # 3Dconnexion SpaceMouse (optional extra: uv sync --extra spacemouse)
        'pynavlib',
        'pynavlib.pynavlib_interface',
        # KiCad import: imported inside functions where a KiCad path
        # is met - named so a frozen build can't ship without it.
        'fypa.kicad',
        'fypa.kicad.extract',
        'fypa.kicad.sexpr',
        'fypa.design_source',
        # Allegro .brd import, met the same way, and its decoder.
        'fypa.allegro',
        'fypa.allegro.extract',
        'fypa.allegro.stackup',
        'allegro_brd', 'allegro_brd.blocks', 'allegro_brd.brdfile',
        'allegro_brd.build', 'allegro_brd.errors', 'allegro_brd.header',
        'allegro_brd.model', 'allegro_brd.validate', 'allegro_brd.version',
        # Installer / updater, imported inside functions in fypa/updates.py.
        'velopack', 'velopack.velopack',
    ] + _altium_monkey_submodules,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Trim ~400 MB of unused dependencies. altium_monkey has a deferred
    # `import cadquery` inside compute_step_model_bounds_mils for STEP-file
    # 3D-model bounds inference -- FYPA only does 2D copper FEM, so the
    # cadquery / OpenCASCADE / VTK / casadi stack is dead weight.
    # The cadquery import is guarded by try/except ImportError, so removing
    # it just means a clean RuntimeError if STEP bounds inference is ever
    # triggered (which FYPA's read-only PDN analysis never does).
    excludes=[
        'tkinter',           # ~10 MB, never used
        # ---- cadquery / OpenCASCADE stack: ~370 MB ----
        'cadquery',
        'OCP',               # cadquery_ocp Python bindings
        'cadquery_ocp',
        'vtk',
        'vtkmodules',        # 3D viz used by cadquery, not by FYPA
        'casadi',            # constraint solver used by cadquery
        # ---- unused PySide6 modules: ~18 MB ----
        # FYPA only uses QtCore / QtGui / QtWidgets / QtOpenGL /
        # QtOpenGLWidgets / QtSvg. Everything else is QML / PDF /
        # virtual-keyboard infrastructure we never touch.
        'PySide6.QtQml',
        'PySide6.QtQmlModels',
        'PySide6.QtQmlWorkerScript',
        'PySide6.QtQuick',
        'PySide6.QtQuickWidgets',
        'PySide6.QtPdf',
        'PySide6.QtPdfWidgets',
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='FYPA',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # GUI launcher - no terminal window. CLI subcommands still run but their
    # stdout/stderr is discarded; rely on the file logger for diagnostics.
    console=False,
    icon=os.path.join(_REPO_ROOT, 'assets', 'icon.ico'),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name='FYPA',
)

# Only the git-tracked files of the examples listed in fypa/examples.py: the
# ExampleDesigns folder on a developer's disk holds other boards as well.
_shipped = ship_examples.copy_examples(ship_examples.Path(coll.name))
print(f"Copied {len(_shipped)} example design files to "
      f"{os.path.join(coll.name, ship_examples.EXAMPLES_DIR)}")
