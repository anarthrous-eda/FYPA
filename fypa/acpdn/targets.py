"""Target-impedance masks.

A mask is flat, a set of frequency bands, or a list of points
(log-interpolated), and stops at a cut-off frequency above which board
decoupling no longer helps (package and die capacitance take over - Intel's
F_EFFECTIVE, TI's F_MAX). The check also starts above a lower limit when the
regulator model is only assumed (plan.md §6.1).

The calculator is the classic ``V · ripple% / I``, with TI's optional 0.5
factor on the current (SWPA222A §4 divides by 0.5·I_max) and a share of the
ripple budget that can be reserved for DC drop - FYPA knows the DC drop at
each load from its own solve and can fill that share in.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

KINDS = ("flat", "bands", "points")

# Smith, Sandler and Bogatin, "Target impedance is not enough": a peak
# above about 1.57x the flat target can exceed the noise budget under a
# resonant excitation even though a step stays inside it.
ROBUST_PEAK_FACTOR = 1.57


@dataclass
class TargetMask:
    kind: str = "flat"
    z_ohm: float = math.inf                     # flat value
    bands: list[tuple[float, float, float]] = field(default_factory=list)
    points: list[tuple[float, float]] = field(default_factory=list)
    f_cutoff_hz: float = 100e6
    # Calculator inputs, kept so the form can show where the flat value came
    # from. ``derived`` = the flat value follows them.
    voltage_v: float = 0.0
    ripple_pct: float = 5.0
    transient_current_a: float = 1.0
    current_factor: float = 1.0                 # 1.0, or 0.5 per TI
    dc_share_pct: float = 0.0                   # of the ripple budget
    derived: bool = True

    def recompute(self) -> None:
        if self.derived and self.kind == "flat":
            self.z_ohm = calculate(self.voltage_v, self.ripple_pct,
                                   self.transient_current_a,
                                   self.current_factor, self.dc_share_pct)

    def at(self, freqs_hz: np.ndarray) -> np.ndarray:
        """Mask value at each frequency; ``inf`` where nothing is required."""
        f = np.asarray(freqs_hz, dtype=np.float64)
        out = np.full(f.shape, np.inf)
        if self.kind == "flat":
            if math.isfinite(self.z_ohm) and self.z_ohm > 0:
                out[:] = self.z_ohm
        elif self.kind == "bands":
            for lo, hi, z in self.bands:
                sel = (f >= lo) & (f <= hi)
                out[sel] = np.minimum(out[sel], z)
        elif self.kind == "points" and len(self.points) >= 1:
            pts = sorted(p for p in self.points if p[0] > 0 and p[1] > 0)
            if len(pts) == 1:
                out[:] = pts[0][1]
            elif pts:
                pf = np.log10([p[0] for p in pts])
                pz = np.log10([p[1] for p in pts])
                lf = np.log10(np.maximum(f, 1e-3))
                inside = (lf >= pf[0]) & (lf <= pf[-1])
                out[inside] = 10 ** np.interp(lf[inside], pf, pz)
        out[f > self.f_cutoff_hz] = np.inf
        return out

    def is_set(self) -> bool:
        if self.kind == "flat":
            return math.isfinite(self.z_ohm) and self.z_ohm > 0
        if self.kind == "bands":
            return bool(self.bands)
        return bool(self.points)

    def describe(self) -> str:
        if not self.is_set():
            return "No target"
        cut = f" to {self.f_cutoff_hz / 1e6:.3g} MHz"
        if self.kind == "flat":
            return f"{self.z_ohm * 1e3:.3g} mΩ{cut}"
        if self.kind == "bands":
            return f"{len(self.bands)} band(s){cut}"
        return f"{len(self.points)} point(s){cut}"

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "z_ohm": None if not math.isfinite(self.z_ohm) else self.z_ohm,
            "bands": [list(b) for b in self.bands],
            "points": [list(p) for p in self.points],
            "f_cutoff_hz": self.f_cutoff_hz,
            "voltage_v": self.voltage_v, "ripple_pct": self.ripple_pct,
            "transient_current_a": self.transient_current_a,
            "current_factor": self.current_factor,
            "dc_share_pct": self.dc_share_pct, "derived": self.derived,
        }

    @classmethod
    def from_dict(cls, d: dict | None) -> TargetMask:
        m = cls()
        if not d:
            return m
        kind = str(d.get("kind") or "")
        m.kind = kind if kind in KINDS else "flat"
        z = d.get("z_ohm")
        m.z_ohm = math.inf if z in (None, "") else float(z)
        m.bands = [(float(b[0]), float(b[1]), float(b[2]))
                   for b in d.get("bands") or [] if len(b) >= 3]
        m.points = [(float(p[0]), float(p[1]))
                    for p in d.get("points") or [] if len(p) >= 2]
        for k in ("f_cutoff_hz", "voltage_v", "ripple_pct",
                  "transient_current_a", "current_factor", "dc_share_pct"):
            if d.get(k) is not None:
                try:
                    setattr(m, k, float(d[k]))
                except (TypeError, ValueError):
                    pass
        m.derived = bool(d.get("derived", True))
        return m


def calculate(voltage_v: float, ripple_pct: float, transient_a: float,
              current_factor: float = 1.0, dc_share_pct: float = 0.0
              ) -> float:
    """``V · ripple% · (1 - DC share) / (factor · I)``; ``inf`` when there is
    no current to hold the rail against."""
    if transient_a <= 0 or voltage_v <= 0 or ripple_pct <= 0:
        return math.inf
    budget = voltage_v * ripple_pct / 100.0
    budget *= max(0.0, 1.0 - dc_share_pct / 100.0)
    return budget / (max(current_factor, 1e-9) * transient_a)


def dc_share_from_drop(voltage_v: float, ripple_pct: float,
                       dc_drop_v: float) -> float:
    """The share (%) of the ripple budget the DC drop at a load already uses,
    clamped to 0-100."""
    budget = voltage_v * ripple_pct / 100.0
    if budget <= 0:
        return 0.0
    return float(min(max(100.0 * dc_drop_v / budget, 0.0), 100.0))


def parse_points_text(text: str) -> list[tuple[float, float]]:
    """Mask points from CSV / whitespace columns ``frequency_Hz, ohms``."""
    pts: list[tuple[float, float]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.replace(",", " ").replace(";", " ").split()
        if len(parts) < 2:
            continue
        try:
            pts.append((float(parts[0]), float(parts[1])))
        except ValueError:
            continue
    if not pts:
        raise ValueError("no frequency, ohms pairs found")
    return pts


@dataclass(frozen=True)
class Verdict:
    """How a curve does against its mask."""
    has_target: bool
    passes: bool
    worst_ratio: float              # max |Z| / mask over the checked band
    first_breach_hz: float | None
    reached_hz: float               # highest f from the bottom never breached
    z_at_cutoff_ohm: float | None   # TI's "impedance at required frequency"
    checked_from_hz: float


def judge(freqs_hz: np.ndarray, z_mag: np.ndarray, mask: TargetMask,
          check_from_hz: float = 0.0) -> Verdict:
    f = np.asarray(freqs_hz, dtype=np.float64)
    z = np.asarray(z_mag, dtype=np.float64)
    lim = mask.at(f)
    band = np.isfinite(lim) & (f >= check_from_hz)
    if not mask.is_set() or not band.any():
        return Verdict(False, True, 0.0, None, float(f[-1]), None,
                       check_from_hz)
    ratio = np.where(band, z / lim, 0.0)
    over = np.flatnonzero(band & (z > lim))
    worst = float(np.max(ratio))
    first = float(f[over[0]]) if over.size else None
    reached = float(f[-1]) if not over.size else float(
        f[max(over[0] - 1, 0)])
    cut = mask.f_cutoff_hz
    z_cut = float(np.interp(math.log10(cut), np.log10(f), z)) \
        if f[0] <= cut <= f[-1] else None
    return Verdict(True, not over.size, worst, first, reached, z_cut,
                   check_from_hz)
