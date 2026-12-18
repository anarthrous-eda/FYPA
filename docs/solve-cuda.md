# Experimental NVIDIA solver on Windows

**Start with the CPU solver.** CUDA is most useful for repeated DC solves
on large boards, particularly after a resistance edit. The GPU can reuse
the ordering of a sparse matrix while factoring its changed values.
Reading the board, building the mesh, assembling the equations and
preparing the viewer still run on the CPU.

CUDA is independent of the [mesh quality setting](solve-performance.md).
The worker uses double precision in Standard, Accurate and Draft. Draft
still has the same coarser mesh and reduced spatial accuracy. For a
critical result, check the same design on the CPU at the same settings,
then check convergence with finer elements.

## Enable CUDA in FYPA

1. In the launcher or an open board, go to **Settings → Solver** (under *Performance and GPU*).
2. Tick **Use NVIDIA CUDA (experimental)**. Leave the progress window open
   while FYPA checks the GPU, installs any missing libraries and runs a
   small double-precision solve. You can cancel at any time.
3. When the GPU name appears, run your design as usual. The choice applies
   to the next solve and survives a restart. **Properties** shows which
   solver actually ran. Enabling CUDA leaves displayed results alone.

**First use** requires 64-bit Windows and a compatible NVIDIA GPU.
FYPA checks the driver and the Microsoft Visual C++ x64 runtime before
downloading anything. If either needs attention, follow the link in
Settings to [NVIDIA drivers](https://www.nvidia.com/en-us/drivers/) or
[Microsoft Visual C++ downloads](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist)
and try again. FYPA leaves system drivers and runtimes under your control.
The packaged app needs no Python, pip or CUDA Toolkit installation.

**Download and storage.** If no suitable libraries are present, FYPA
downloads four pinned Windows packages from PyPI (812 MiB total via
`files.pythonhosted.org`). Allow 2 GiB free on the Windows profile drive.
FYPA verifies each package's size and SHA-256 digest, extracts only the
required libraries and licence notices, and tests the result before
saving the setting. The files use about 1.1 GiB under
`%LOCALAPPDATA%\FYPA\cuda`. There is no download on launch, on opening
a project or on importing shared settings.

**To switch back**, untick the box. The files stay available for offline
reuse. **Test GPU** verifies the managed files and runs a real GPU solve
without downloading. If that test fails, FYPA switches back to CPU.
Enable again to repair missing or damaged managed files. Cancelled or
unsuccessful first-time setup leaves the CPU selected.

CUDA temporarily pauses **Run solve in a subprocess** because the GPU
solver starts its own worker. Turning CUDA off restores that choice.
An explicit `FYPA_SOLVE_SUBPROCESS=1` forces the CPU. An explicit
`--backend` or `FYPA_CUDSS` selection takes precedence over the saved
GUI choice. Start FYPA normally to manage CUDA in Settings.

## Measured benefits and costs

These measurements are from one Windows x64 desktop with a Core Ultra 7
265K, an RTX 5080 with 16 GiB, driver 621.47 and Python 3.12. PARDISO used
eight CPU threads. cuDSS used up to sixteen host threads. Both paths
used the same CPU extension, meshes, loads and sensitivity targets.

| Standard mesh | CPU first | GPU first | CPU repeat | GPU repeat | Estimated device workspace |
|---|---:|---:|---:|---:|---:|
| Sandbox, 519,990 unknowns | 3.052 s | 2.723 s | 148 ms | 80 ms | 362 MiB |
| Board B, 747,078 unknowns | 8.648 s | 8.466 s | 554 ms | 472 ms | 506 MiB |

Each value is a median of three paired fresh processes, alternating
which ran first. The first solve includes design loading, solving,
viewer data and writing the solution. It includes worker startup,
transfers and verification. The repeat rebuilds the result in the
same process, with no second file write. The ordering above held in
each pair. The GPU kernel disk cache was already populated.

**The first run can be slower.** With an empty kernel cache the Sandbox
first solve took 5.905 s on GPU and 3.065 s on CPU in one additional
pair. The corresponding repeats took 80 ms and 150 ms. On two smaller
systems with 252,440 and 422,322 unknowns the process elapsed time
increased. The current threshold is 500,000 reduced unknowns.

Peak host memory sampled across the process tree rose from 1,058 to
1,070 MiB on Sandbox and from 2,121 to 2,153 MiB on Board B. Sampling
every 150 ms can miss short peaks and count shared pages twice. Device
workspace estimates exclude the driver and other applications.

### What changes after a resistance edit

The following times cover only the solver with an existing mesh,
including new matrix values, numeric factorization, the forward solve
and new adjoints. Each test changed all physical via and series
resistors by +3.125%, -3.125% and +6.25% of nominal. The second pass
reversed board and processor order. Each median covers six edits.

| Design | Resistors changed | CPU | GPU | Time saved |
|---|---:|---:|---:|---:|
| Sandbox | 93 | 1.128 s | 0.618 s | 45.3% |
| Board B | 3,981 | 2.289 s | 0.679 s | 70.3% |

All twelve paired edits passed the checks on the original equations.
No report verdict changed. The maximum load voltage difference was
2.78 × 10⁻¹¹ V. The +3.125% edits also had independent CPU forward and
transpose checks, with a worst relative vector difference of
9.87 × 10⁻¹². These are measurements on these boards, with no guarantee
of an error bound on another circuit.

## Optional manual setup for developers

Use the existing working FYPA environment. This optional backend has been
tested with the 64-bit Windows libraries in
[`packaging/cuda-windows.txt`](../packaging/cuda-windows.txt) and the
Microsoft Visual C++ x64 runtime, including VCOMP140. The NVIDIA
libraries occupy about 1.2 GiB unpacked. They are separate from the
regular application, lock file and Windows distribution.

In PowerShell at the repository root, install the pinned binary wheels
in a new local directory from a trusted package index. Only the worker
loads DLLs from this directory. Keep the directory under your control.

```powershell
$dest = Join-Path $PWD '.cache\cuda-libs'
if (Test-Path -LiteralPath $dest) { throw 'Choose a new CUDA library directory.' }
uv pip install --no-deps --only-binary :all: --target $dest -r packaging/cuda-windows.txt
if ($LASTEXITCODE -ne 0) { throw 'CUDA library installation failed.' }
```

For a later session, set `$dest` to the existing directory. To enable
the worker for this shell, check the hardware and run FYPA, use
the following commands. Running pytest as a Python module gives the
worker a valid multiprocessing entry point on Windows.

```powershell
$env:FYPA_CUDSS_ROOT = (Resolve-Path (Join-Path $dest 'nvidia')).Path
$env:FYPA_CUDSS = '1'
uv run --no-sync python -m pytest -q tests/test_cudss.py
if ($LASTEXITCODE -ne 0) { throw 'Check the NVIDIA driver and library versions.' }
uv run --no-sync python FYPA.py
```

For one command, set `--backend cuda` or `--backend cpu` on `gui`,
`solve` or `check`. This overrides `FYPA_CUDSS` for that session only.
The command line does not download packages or read the GUI preference.
It can reuse the libraries installed by Settings without extra flags.
An explicit `FYPA_CUDSS_ROOT` points to a manually managed directory and
takes priority. To compare the same Standard check on both backends, run

```powershell
$board = 'ExampleDesigns/Sandbox/Sandbox.PrjPcb'
uv run --no-sync python FYPA.py check $board --backend cpu -o cpu.json
uv run --no-sync python FYPA.py check $board --backend cuda -o cuda.json
```

The Properties tab and the report setup table show the actual solver.
If CUDA was requested, an extra row explains device use or CPU selection.
JSON includes these rows under `setup_rows`.

To time both paths on a board, use fresh output directories. The
helper records the actual method in each result. Restore the default
CPU path for later launches by setting `FYPA_CUDSS` to `0`.

```powershell
$board = 'ExampleDesigns/Sandbox/Sandbox.PrjPcb'
uv run --no-sync python scripts/benchmark_solve.py $board .cache/bench-gpu
$env:FYPA_CUDSS = '0'
uv run --no-sync python scripts/benchmark_solve.py $board .cache/bench-cpu
```

Check `times.json` and the solve log. A device solve reports
`cudss-sym` or `cudss`. A verified device forward solve followed
by a CPU adjoint retry adds `+cpu-adjoint`. A CPU method indicates
that selection or recovery used the CPU.

## Safeguards and limits

* The child checks cuDSS 1.0.0 and CUDA runtime 12.9 before creating
  matrices. It uses device 0 as visible to the worker. Small systems,
  coupled thermal runs and nested solver processes stay on the CPU.
  The worker can start during assembly, before the reduced size is known.
* The worker uses two refinement steps. The parent checks each forward
  and transposed residual separately, using the original equations.
  The tolerance is the larger of 10⁻⁹ and 10⁻⁸ times the right-hand
  side norm, or the stricter configured relative limit with the same
  absolute floor. Single precision failed the residual tests in trials.
* Host capacity must exceed four times the shared block size plus
  2 GiB of headroom. The device reserve is the larger of 1 GiB and
  one eighth of device memory. A factor estimated above 2 GiB or one
  third of free device memory is released after the solve. Other
  applications can still change available memory during a request.
* The child holds at most one factor. Reuse checks both matrix structure
  and values. It exits after ten idle minutes. Cancellation, an explicit
  cache reset or the next CPU-only solve releases it earlier. Missing
  libraries, unsupported layouts, failed checks and worker errors log a
  reason and retry on the CPU. A cancelled request stays cancelled.
* The experimental solve cache is `solve-cudss.pkl`. It shares the
  extraction and geometry caches with the CPU solver. An automatic
  re-open retries a transient failure. Explicitly linked project files
  and exports can recover the saved result even after a CPU retry.
