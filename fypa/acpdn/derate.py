"""Capacitance derating and frequency-dependent ESR.

**DC bias.** Class-II ceramics (X5R, X7R, …) lose capacitance under DC
bias. The loss is set by the field in each dielectric layer, and the layers
are thinner the more capacitance a part packs into its body, so the loss
follows capacitance per volume far more than case size or rating. Vendors
publish per-part curves (Murata SimSurfing, TDK SEAT, KEMET K-SIM); FYPA
cannot ship those, so the default is an *estimate* from a formula, and every
group can take the vendor's number instead::

    vol_eff = (L - 0.13) (W - 0.13) (T - 0.10)          body in mm, mm^3
    V0      = K[dielectric] * (C_uF / vol_eff)^-0.42 * V_rated^0.13
    C / C0  = (1 + (V / V0)^2.2)^-0.57

``(V / V0)^2`` is, to within the fitted exponents, the energy stored per
unit of active volume at the bias, so every part follows one curve against
it; ``K`` shifts it per dielectric. The subtracted millimetres stand for the
inactive ceramic round the electrode stack. The body height is not known
from a design, so the full standard height of the case is used (right for
about 90 % of parts; a low-profile part loses a few points more than
estimated).

Source: constants fitted by least squares to 1,407 published DC-bias curves
of class-II MLCCs from TDK, Murata and Samsung (rated 4-100 V, 01005 to
1210, 25 °C, small AC signal). Fitting on two vendors and testing on the
third gave a mean error of 6 points of capacitance change (80 % of points
within 10), against 27 for the case-size estimate this replaces. Parts that
match in every input FYPA knows still differ by about 7 points between
vendors, so this is near the limit of any estimate from those inputs. Low
confidence: Y5V/Z5U, ratings above 100 V, case sizes outside 01005-1210,
and bias above the rating. C0G/NP0 and non-ceramic parts are not derated
for bias.

**Temperature, ageing.** User percentages per group (defaults 0).

**Tolerance.** Used by the tolerance envelope, not by the nominal curve.

**Frequency-dependent ESR.** A capacitor's dielectric loss adds a real part
``DF / (ωC)`` - large at low frequency, negligible near resonance. Typical
dissipation factors: X7R/X5R about 1-2 % at 1 kHz, C0G under 0.1 %
(Knowles AN0036). The library ESR stays as the value at self-resonance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

DIELECTRICS = ("C0G", "X5R", "X6S", "X7R", "X7S", "X7T", "X8R", "X8L",
               "Y5V", "Z5U")
CLASS_I = frozenset({"C0G"})

# --- DC-bias formula (see the module docstring for the fit) -----------------
# V0 scale per dielectric, volts. Z5U has no data and takes Y5V's.
_K_V0: dict[str, float] = {
    "X5R": 5.4, "X6S": 5.3, "X7R": 6.7, "X7S": 5.9, "X7T": 6.5,
    "X8R": 8.5, "X8L": 8.4, "Y5V": 2.3, "Z5U": 2.3,
}
_LOW_CONFIDENCE_DIELECTRICS = frozenset({"Y5V", "Z5U"})
_B_DENSITY = 0.42      # exponent on capacitance per volume
_C_RATING = 0.13       # exponent on the rated voltage
_MARGIN_LW_MM = 0.13   # inactive ceramic, length and width
_MARGIN_T_MM = 0.10    # inactive ceramic, height
_P_SHAPE = 2.2
_Q_SHAPE = 0.57
_MAX_LOSS = 0.95
_FIT_MAX_RATED_V = 100.0

# Body length, width and full standard height (mm) by imperial case key.
# The fitted range is 01005-1210; the rest are extrapolated (the formula
# only sees the volume, so reverse-geometry parts reuse it unchanged).
_CASE_MM: dict[str, tuple[float, float, float]] = {
    "01005": (0.4, 0.2, 0.2), "0201": (0.6, 0.3, 0.3),
    "0402": (1.0, 0.5, 0.5), "0603": (1.6, 0.8, 0.8),
    "0805": (2.0, 1.25, 1.25), "1206": (3.2, 1.6, 1.6),
    "1210": (3.2, 2.5, 2.5), "1812": (4.5, 3.2, 2.5),
    "2220": (5.7, 5.0, 2.5),
    "0204": (0.5, 1.0, 0.3), "0306": (0.8, 1.6, 0.5),
    "0508": (1.25, 2.0, 0.85), "0612": (1.6, 3.2, 0.85),
}
_FITTED_CASES = frozenset({"01005", "0201", "0402", "0603", "0805", "1206",
                           "1210"})
_FALLBACK_CASE = "0603"

# Typical dissipation factor (tan δ) at low frequency.
DF_TYPICAL = {"C0G": 0.001, "X5R": 0.02, "X6S": 0.02, "X7R": 0.015,
              "X7S": 0.015, "X7T": 0.015, "X8R": 0.015, "X8L": 0.015,
              "Y5V": 0.05, "Z5U": 0.05}

STANDARD_RATINGS_V = (2.5, 4.0, 6.3, 10.0, 16.0, 25.0, 35.0, 50.0, 63.0,
                      100.0, 200.0, 250.0, 500.0)

_DIELECTRIC_RE = re.compile(
    r"(?<![A-Z0-9])(C0G|COG|NP0|NPO|X5R|X6S|X7R|X7S|X7T|X8R|X8L|Y5V|Z5U)"
    r"(?![A-Z0-9])",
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
    dc_source: str            # "estimate", "user", "none (C0G)", "n/a", "off"
    rated_v: float | None
    rated_assumed: bool
    bias_v: float | None
    note: str = ""
    # Reasons the estimate is outside its fitted range; empty = in range.
    low_confidence: tuple[str, ...] = ()
    # The derate() arguments, so factor_at() can redo it for another value.
    inputs: dict[str, Any] = field(default_factory=dict, compare=False,
                                   repr=False)

    def factor_at(self, capacitance_f: float | None) -> float:
        """The factor a part of ``capacitance_f`` in the same case, rating
        and dielectric would get - the optimiser's candidates of another
        value. User-entered and switched-off derating are kept as they are."""
        if self.dc_source != "estimate" or not self.inputs \
                or not capacitance_f or capacitance_f <= 0:
            return self.factor
        args: dict[str, Any] = dict(self.inputs)
        args["capacitance_f"] = capacitance_f
        return derate(**args).factor


def case_dimensions_mm(package: str | None
                       ) -> tuple[tuple[float, float, float], bool]:
    """(length, width, full standard height) in mm for a case size, and
    whether the case is assumed (unknown case: 0603)."""
    dims = _CASE_MM.get(package or "")
    if dims is None:
        return _CASE_MM[_FALLBACK_CASE], True
    return dims, False


def dc_bias_retained(capacitance_f: float, package: str | None,
                     dielectric: str | None, bias_v: float,
                     rated_v: float) -> float:
    """Fraction of the nominal capacitance left at ``bias_v`` (the formula
    in the module docstring). Unknown dielectric: X7R."""
    if bias_v <= 0:
        return 1.0
    (length, width, height), _ = case_dimensions_mm(package)
    vol = ((length - _MARGIN_LW_MM) * (width - _MARGIN_LW_MM)
           * (height - _MARGIN_T_MM))
    k = _K_V0.get(dielectric or "X7R", _K_V0["X7R"])
    v0 = (k * (capacitance_f * 1e6 / vol) ** -_B_DENSITY
          * rated_v ** _C_RATING)
    return (1.0 + (bias_v / v0) ** _P_SHAPE) ** -_Q_SHAPE


def dc_bias_loss_estimate(cap_type: str | None, package: str | None,
                          dielectric: str | None, bias_v: float | None,
                          rated_v: float | None,
                          capacitance_f: float | None = None
                          ) -> tuple[float, str, float | None, bool,
                                     tuple[str, ...]]:
    """(fraction lost, source, rating used, rating assumed, low-confidence
    reasons)."""
    if cap_type not in ("mlcc", "mlcc_reverse", "mlcc_3t", "x2y", "idc"):
        return 0.0, "n/a", rated_v, False, ()
    if dielectric in CLASS_I:
        return 0.0, "none (C0G)", rated_v, False, ()
    if not bias_v or bias_v <= 0 or not capacitance_f or capacitance_f <= 0:
        return 0.0, "n/a", rated_v, False, ()
    assumed = False
    if not rated_v or rated_v <= 0:
        rated_v = assumed_rating(bias_v)
        assumed = True
    reasons: list[str] = []
    _, case_assumed = case_dimensions_mm(package)
    if case_assumed:
        reasons.append(f"case size unknown, {_FALLBACK_CASE} assumed")
    elif package not in _FITTED_CASES:
        reasons.append(f"{package} is outside the fitted 01005-1210 range")
    if dielectric in _LOW_CONFIDENCE_DIELECTRICS:
        reasons.append(f"{dielectric} is poorly predicted")
    if rated_v > _FIT_MAX_RATED_V:
        reasons.append(f"ratings above {_FIT_MAX_RATED_V:g} V lose more "
                       "than estimated")
    if bias_v > rated_v:
        reasons.append("bias above the rating")
    loss = 1.0 - dc_bias_retained(capacitance_f, package, dielectric,
                                  bias_v, rated_v)
    return min(loss, _MAX_LOSS), "estimate", rated_v, assumed, tuple(reasons)


def derate(cap_type: str | None, package: str | None,
           dielectric: str | None, bias_v: float | None,
           rated_v: float | None, *, capacitance_f: float | None = None,
           enabled: bool = True, dc_bias_pct: float | None = None,
           temp_pct: float = 0.0, ageing_pct: float = 0.0) -> Derating:
    """Effective-capacitance factor for one part of nominal
    ``capacitance_f``. ``dc_bias_pct`` (the vendor's loss at this bias, %)
    replaces the estimate when given."""
    inputs: dict[str, Any] = {
        "cap_type": cap_type, "package": package, "dielectric": dielectric,
        "bias_v": bias_v, "rated_v": rated_v,
        "capacitance_f": capacitance_f, "enabled": enabled,
        "dc_bias_pct": dc_bias_pct, "temp_pct": temp_pct,
        "ageing_pct": ageing_pct}
    if not enabled:
        return Derating(1.0, 0.0, "off", rated_v, False, bias_v,
                        inputs=inputs)
    reasons: tuple[str, ...] = ()
    if dc_bias_pct is not None:
        loss, src, assumed = dc_bias_pct / 100.0, "user", False
    else:
        loss, src, rated_v, assumed, reasons = dc_bias_loss_estimate(
            cap_type, package, dielectric, bias_v, rated_v, capacitance_f)
    factor = (1.0 - loss) * (1.0 - temp_pct / 100.0) \
        * (1.0 - ageing_pct / 100.0)
    factor = max(factor, 0.01)
    note = ""
    if src == "estimate":
        note = (f"DC bias {bias_v:.3g} V on a {rated_v:g} V part"
                + (" (rating assumed)" if assumed else "")
                + f": about {loss * 100:.0f} % lost (estimate from "
                "capacitance per volume, typically within 10 points)")
        if reasons:
            note += "; low confidence: " + "; ".join(reasons)
    elif src == "user":
        note = f"DC bias loss {loss * 100:.0f} % (entered)"
    return Derating(factor, loss, src, rated_v, assumed, bias_v, note,
                    reasons, inputs)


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

