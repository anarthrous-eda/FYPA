"""Noise estimates from Z(f).

Two numbers per probe:

* **Step response** - the voltage excursion for a current step of the
  probe's transient current with a given rise time, from an inverse FFT of
  ``Z(f)·I(f)``. Below the sweep's lowest frequency ``Z`` is held at its
  lowest-frequency real part (the regulator's resistance). Above the sweep
  it is extended causally from the last point: ``R + jωL`` when the curve
  ends inductive (the usual case), ``R + 1/(jωC)`` when it ends capacitive.
* **Resonant excitation** - a square-wave current at the worst
  anti-resonance: its fundamental is ``(2/π)·I`` peak, so the noise is
  about ``(2/π)·I·|Z_peak|``. Smith, Sandler and Bogatin show this is the
  case a flat target impedance misses ("Target impedance is not enough").

**Sampling.** The first droop of a PDN is set by its highest-frequency
anti-resonance, so the time step is chosen first: fine enough to resolve
the edge (a quarter of the rise time) and the whole sweep (Nyquist at 1.25x
its top). The window then gets as long as the point budget allows, up to
the length the regulator's slow response needs. Giving up bandwidth instead
would drop exactly the peaks that set the droop, and under-state it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

# Window wanted: several cycles of the lowest frequency, but no more than
# 20 kHz's worth - the droop is set well above that.
_WINDOW_CYCLES = 4.0
_WINDOW_F_FLOOR_HZ = 20e3
_EDGE_SAMPLES = 4.0          # time steps per rise time
_NYQUIST_MARGIN = 1.25       # Nyquist / top of the sweep


@dataclass(frozen=True)
class NoiseEstimate:
    step_droop_v: float
    step_overshoot_v: float
    resonant_v: float | None
    resonant_freq_hz: float | None
    times_s: np.ndarray
    response_v: np.ndarray
    bandwidth_hz: float = 0.0        # Nyquist of the FFT grid
    window_s: float = 0.0            # FFT period
    window_short: bool = False       # shorter than the regulator response wants


def _z_on_grid(freqs_hz: np.ndarray, z: np.ndarray,
               grid: np.ndarray) -> np.ndarray:
    f = np.asarray(freqs_hz, dtype=np.float64)
    z = np.asarray(z, dtype=np.complex128)
    lf = np.log10(f)
    out = np.empty(grid.size, dtype=np.complex128)
    lo = grid <= f[0]
    hi = grid >= f[-1]
    mid = ~(lo | hi)
    lg = np.log10(np.maximum(grid[mid], 1e-9))
    out[mid] = (np.interp(lg, lf, z.real) + 1j * np.interp(lg, lf, z.imag))
    out[lo] = z[0].real
    if hi.any():
        w_end = 2.0 * math.pi * float(f[-1])
        w_hi = 2.0 * math.pi * grid[hi]
        r_end, x_end = float(z[-1].real), float(z[-1].imag)
        if x_end >= 0.0:
            out[hi] = r_end + 1j * w_hi * (x_end / w_end)
        else:
            out[hi] = r_end + 1j * x_end * (w_end / w_hi)
    return out


def sampling(freqs_hz: np.ndarray, rise_s: float, n_max: int
             ) -> tuple[int, float, bool]:
    """(points, time step, window short) for the step-response FFT."""
    f = np.asarray(freqs_hz, dtype=np.float64)
    rise = max(rise_s, 1e-12)
    dt = min(rise / _EDGE_SAMPLES, 0.5 / (_NYQUIST_MARGIN * float(f[-1])))
    t_want = max(_WINDOW_CYCLES / max(float(f[0]), _WINDOW_F_FLOOR_HZ),
                 400.0 * rise)
    n = int(2 ** math.ceil(math.log2(max(t_want / dt, 1024))))
    short = n > n_max
    return min(n, n_max), dt, short


def estimate(freqs_hz: np.ndarray, z: np.ndarray, i_step_a: float,
             rise_s: float = 1e-9, worst_peak=None, n_max: int = 1 << 21
             ) -> NoiseEstimate:
    f = np.asarray(freqs_hz, dtype=np.float64)
    rise_s = max(rise_s, 1e-12)
    n, dt, short = sampling(f, rise_s, n_max)
    t = np.arange(n) * dt
    # A step up at T/8 and down at 5T/8 (periodic, so the FFT is honest).
    t_up, t_dn = n * dt / 8, 5 * n * dt / 8
    i_t = i_step_a * (np.clip((t - t_up) / rise_s, 0, 1)
                      - np.clip((t - t_dn) / rise_s, 0, 1))
    spec = np.fft.rfft(i_t)
    grid = np.fft.rfftfreq(n, dt)
    zg = _z_on_grid(f, z, grid)
    v = np.fft.irfft(spec * zg, n)
    first = (t >= t_up) & (t < t_dn)
    base = float(np.median(v[: max(int(n / 16), 2)]))
    droop = float(np.max(v[first]) - base) if first.any() else 0.0
    second = t >= t_dn
    overshoot = float(base - np.min(v[second])) if second.any() else 0.0
    res_v = res_f = None
    if worst_peak is not None:
        res_f = float(worst_peak.freq_hz)
        res_v = float((2.0 / math.pi) * i_step_a * worst_peak.z_ohm)
    keep = (t >= t_up - 10 * rise_s) & (t <= t_up + 0.25 * (t_dn - t_up))
    return NoiseEstimate(droop, overshoot, res_v, res_f, t[keep] - t_up,
                         v[keep] - base, bandwidth_hz=0.5 / dt,
                         window_s=n * dt, window_short=short)
