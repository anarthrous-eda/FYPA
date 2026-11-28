"""Capacitance derating and frequency-dependent ESR.

**DC bias.** Class-II ceramics (X5R, X7R, …) lose capacitance under DC bias,
and the loss grows as the dielectric layers get thinner - smaller cases and
higher capacitance in a case lose more. Vendors publish per-part curves
(Murata SimSurfing, TDK SEAT, KEMET K-SIM); FYPA cannot ship those, so the
default is a generic *estimate* anchored on two published points and marked
as such, and every group can take the vendor's number instead:

* 0.1 µF 10 V X7R at its rated 10 V: about 25 % lost in 0402 and about 70 %
  in 0201 (RS DesignSpark, "Downsizing to smaller MLCCs").

The estimate scales with ``(V / V_rated)^1.2`` from those anchors, by case
size; C0G/NP0 and non-ceramic parts are not derated for bias. It is a
starting point for a first review only.

**Temperature, ageing.** User percentages per group (defaults 0).

**Tolerance.** Used by the tolerance envelope, not by the nominal curve.

**Frequency-dependent ESR.** A capacitor's dielectric loss adds a real part
``DF / (ωC)`` - large at low frequency, negligible near resonance. Typical
dissipation factors: X7R/X5R about 1-2 % at 1 kHz, C0G under 0.1 %
(Knowles AN0036). The library ESR stays as the value at self-resonance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DIELECTRICS = ("C0G", "X5R", "X6S", "X7R", "X7S", "X8R", "Y5V", "Z5U")
CLASS_I = frozenset({"C0G"})

# Bias loss at the rated voltage, by imperial case size (fraction of C).
# 0402 and 0201 are the DesignSpark anchors; the rest are interpolated by
# case volume and marked as estimates.
_LOSS_AT_RATED: dict[str, float] = {
    "01005": 0.80, "0201": 0.70, "0402": 0.25, "0603": 0.22, "0805": 0.20,
    "1206": 0.18, "1210": 0.16, "1812": 0.14, "2220": 0.12,
    "0204": 0.70, "0306": 0.22, "0508": 0.20, "0612": 0.18,
}
# Relative severity by dielectric (class II only).
_DIELECTRIC_FACTOR = {"X5R": 1.15, "X6S": 1.1, "X7R": 1.0, "X7S": 1.05,
                      "X8R": 1.0, "Y5V": 1.8, "Z5U": 1.8}
_MAX_LOSS = 0.9

# Typical dissipation factor (tan δ) at low frequency.
DF_TYPICAL = {"C0G": 0.001, "X5R": 0.02, "X6S": 0.02, "X7R": 0.015,
              "X7S": 0.015, "X8R": 0.015, "Y5V": 0.05, "Z5U": 0.05}

STANDARD_RATINGS_V = (2.5, 4.0, 6.3, 10.0, 16.0, 25.0, 35.0, 50.0, 63.0,
                      100.0, 200.0, 250.0, 500.0)

_DIELECTRIC_RE = re.compile(
    r"(?<![A-Z0-9])(C0G|COG|NP0|NPO|X5R|X6S|X7R|X7S|X8R|Y5V|Z5U)(?![A-Z0-9])",
    re.IGNORECASE)


def detect_dielectric(*param_dicts) -> str | None:
    """Dielectric code from any part parameter (Comment, Value, Description,
    Dielectric, …); None when no value names one."""
    for params in param_dicts:
        for v in (params or {}).values():
            m = _DIELECTRIC_RE.search(str(v))
            if m:
                code = m.group(1).upper()
                if code in ("COG", "NP0", "NPO"):
                    return "C0G"
                return code
    return None


def assumed_rating(v_bias: float) -> float:
    """A plausible rating when the part names none: the smallest standard
    rating at least 1.6x the bias (a common design rule)."""
    for r in STANDARD_RATINGS_V:
        if r >= 1.6 * v_bias:
            return r
    return STANDARD_RATINGS_V[-1]


@dataclass(frozen=True)
class Derating:
    """What derating did to one part."""
    factor: float             # effective / nominal capacitance
    dc_loss: float            # fraction lost to DC bias
    dc_source: str            # "estimate", "user", "none (C0G)", "n/a"
    rated_v: float | None
    rated_assumed: bool
    bias_v: float | None
    note: str = ""


def dc_bias_loss_estimate(cap_type: str | None, package: str | None,
                          dielectric: str | None, bias_v: float | None,
                          rated_v: float | None) -> tuple[float, str, float | None, bool]:
    """(fraction lost, source, rating used, rating assumed)."""
    if cap_type not in ("mlcc", "mlcc_reverse", "mlcc_3t", "x2y", "idc"):
        return 0.0, "n/a", rated_v, False
    if dielectric in CLASS_I:
        return 0.0, "none (C0G)", rated_v, False
    if not bias_v or bias_v <= 0:
        return 0.0, "n/a", rated_v, False
    assumed = False
    if not rated_v or rated_v <= 0:
        rated_v = assumed_rating(bias_v)
        assumed = True
    base = _LOSS_AT_RATED.get(package or "", 0.2)
    k = _DIELECTRIC_FACTOR.get(dielectric or "X7R", 1.0)
    r = min(bias_v / rated_v, 1.5)
    loss = min(base * k * r ** 1.2, _MAX_LOSS)
    return loss, "estimate", rated_v, assumed


def derate(cap_type: str | None, package: str | None,
           dielectric: str | None, bias_v: float | None,
           rated_v: float | None, *, enabled: bool = True,
           dc_bias_pct: float | None = None, temp_pct: float = 0.0,
           ageing_pct: float = 0.0) -> Derating:
    """Effective-capacitance factor for one part. ``dc_bias_pct`` (the
    vendor's loss at this bias, %) replaces the estimate when given."""
    if not enabled:
        return Derating(1.0, 0.0, "off", rated_v, False, bias_v)
    if dc_bias_pct is not None:
        loss, src, assumed = dc_bias_pct / 100.0, "user", False
    else:
        loss, src, rated_v, assumed = dc_bias_loss_estimate(
            cap_type, package, dielectric, bias_v, rated_v)
    factor = (1.0 - loss) * (1.0 - temp_pct / 100.0) \
        * (1.0 - ageing_pct / 100.0)
    factor = max(factor, 0.01)
    note = ""
    if src == "estimate":
        note = (f"DC bias {bias_v:.3g} V on a {rated_v:g} V part"
                + (" (rating assumed)" if assumed else "")
                + f": about {loss * 100:.0f} % lost (generic estimate)")
    elif src == "user":
        note = f"DC bias loss {loss * 100:.0f} % (entered)"
    return Derating(factor, loss, src, rated_v, assumed, bias_v, note)


def dissipation_factor(cap_type: str | None, dielectric: str | None
                       ) -> float:
    """DF for the frequency-dependent ESR term; 0 for parts whose library
    ESR is already a low-frequency value (tantalum, aluminium)."""
    if cap_type not in ("mlcc", "mlcc_reverse", "mlcc_3t", "x2y", "idc"):
        return 0.0
    return DF_TYPICAL.get(dielectric or "X7R", 0.015)


def esr_at(esr_ohm: float, df: float, omega, c_f: float):
    """ESR including the dielectric-loss term ``DF/(ωC)``."""
    if df <= 0 or c_f <= 0:
        return esr_ohm
    return esr_ohm + df / (omega * c_f)

