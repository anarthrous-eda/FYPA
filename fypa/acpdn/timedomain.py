"""Noise estimates from Z(f).

Two numbers per probe:

* **Step response** - the voltage excursion for a current step of the
  probe's transient current with a given rise time, from an inverse FFT of
  ``Z(f)·I(f)``. Below the sweep's lowest frequency ``Z`` is held at its
  lowest-frequency real part (the regulator's resistance).
* **Resonant excitation** - a square-wave current at the worst
  anti-resonance: its fundamental is ``(2/π)·I`` peak, so the noise is
  about ``(2/π)·I·|Z_peak|``. Smith, Sandler and Bogatin show this is the
  case a flat target impedance misses ("Target impedance is not enough").
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class NoiseEstimate:
    step_droop_v: float
    step_overshoot_v: float
    resonant_v: float | None
    resonant_freq_hz: float | None
    times_s: np.ndarray
    response_v: np.ndarray


def _z_on_grid(freqs_hz: np.ndarray, z: np.ndarray,
               grid: np.ndarray) -> np.ndarray:
    f = np.asarray(freqs_hz, dtype=np.float64)
    lf = np.log10(f)
    out = np.empty(grid.size, dtype=np.complex128)
    lo = grid <= f[0]
    hi = grid >= f[-1]
    mid = ~(lo | hi)
    lg = np.log10(np.maximum(grid[mid], 1e-9))
    out[mid] = (np.interp(lg, lf, z.real) + 1j * np.interp(lg, lf, z.imag))
    out[lo] = z[0].real
    out[hi] = z[-1]
    return out


def estimate(freqs_hz: np.ndarray, z: np.ndarray, i_step_a: float,
             rise_s: float = 1e-9, worst_peak=None, n_max: int = 1 << 17
             ) -> NoiseEstimate:
    f = np.asarray(freqs_hz, dtype=np.float64)
    # Frequency content worth keeping: a few times the edge's knee
    # (0.35 / rise), at most the sweep.
    f_top = min(float(f[-1]), 0.35 / max(rise_s, 1e-12) * 4)
    # Long enough for the slow (regulator) part of the response: several
    # cycles of the lowest frequency, but no more than 20 kHz's worth - the
    # droop is set well above that.
    t_total = max(8.0 / max(float(f[0]), 20e3), 400 * rise_s)
    n = int(2 ** math.ceil(math.log2(max(t_total * 2.0 * f_top, 1024))))
    n = min(n, n_max)
    # When the window and the bandwidth do not both fit in n_max points,
    # keep the window and give up bandwidth (a slower edge is a smaller,
    # safe-side error than a cut-off response).
    dt = t_total / n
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
                         v[keep] - base)
