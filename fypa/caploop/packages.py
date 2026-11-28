"""SMD capacitor package library - typical ESL / ESR per case size.

The mounted loop inductance FYPA extracts from geometry is only half of what a
capacitor contributes to a rail's impedance; the part itself adds its own
equivalent series inductance (ESL) and resistance (ESR). Those are properties
of the component, not of the board, so they cannot be derived from the layout.

Rather than demand a vendor S-parameter model per part, FYPA ships a table of
**typical values per SMD case size**, which the user can edit, and allows a
per-part override for the capacitors that matter. The defaults are ordinary
X5R/X7R MLCC figures near self-resonance - good enough to place the rail's
anti-resonances within a factor of about two, which is what a first-pass PDN
review needs. For a sign-off number, override the handful of caps that set the
minimum with values from the vendor's model.

**Only SMD chip packages are supported.** Electrolytics, tantalum D-case bricks
and any through-hole part have neither a meaningful case-size code nor an ESL
that a table could predict; those capacitors are reported as unsupported and
excluded from the impedance model unless the user gives them an explicit
per-part ESR / ESL override.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class PackageModel:
    """Typical parasitics of one SMD case size."""
    name: str
    esl_h: float
    esr_ohm: float

    @property
    def esl_nh(self) -> float:
        return self.esl_h * 1e9

    @property
    def esr_mohm(self) -> float:
        return self.esr_ohm * 1e3


def _pkg(name: str, esl_nh: float, esr_mohm: float) -> PackageModel:
    return PackageModel(name, esl_nh * 1e-9, esr_mohm * 1e-3)


# Imperial case code → typical MLCC parasitics. ESL grows with body length
# (the current has further to travel between terminations). Reverse-geometry
# parts (0204, 0306, …) put the terminations on the long edges and so
# undercut the equivalent standard part's ESL.
#
# ESL follows the Intel/Altera PDN Tool 2.0 library where it has a value
# (0201-1206); the rest are estimates - see fypa.acpdn.library.MLCC_ESL for
# the source and the other published figures per size. The ESR here is the
# Intel value at 100 nF and is only a *reference*: while it is unedited, a
# capacitor's ESR comes from the by-value table
# (fypa.acpdn.library.mlcc_esr_ohm), because MLCC ESR depends far more on
# capacitance than on case size. Editing it here applies that flat value to
# every part of the size.
DEFAULT_PACKAGE_MODELS: dict[str, PackageModel] = {
    "01005": _pkg("01005", 0.20, 26.0),
    "0201":  _pkg("0201",  0.30, 26.0),
    "0402":  _pkg("0402",  0.40, 28.0),
    "0603":  _pkg("0603",  0.50, 36.0),
    "0805":  _pkg("0805",  0.60, 22.0),
    "1206":  _pkg("1206",  1.00, 33.0),
    "1210":  _pkg("1210",  1.00, 33.0),
    "1812":  _pkg("1812",  1.40, 33.0),
    "2220":  _pkg("2220",  1.80, 33.0),
    # Reverse-geometry (terminations on the long sides).
    "0204":  _pkg("0204",  0.20, 26.0),
    "0306":  _pkg("0306",  0.25, 36.0),
    "0508":  _pkg("0508",  0.30, 22.0),
    "0612":  _pkg("0612",  0.35, 33.0),
}

# Metric (mm×0.1) case code → imperial. Note the collision: "0603" is imperial
# 0603 *and* the metric code for an 0201. The metric reading is only taken when
# the footprint name says so - see :func:`detect_package`.
_METRIC_TO_IMPERIAL: dict[str, str] = {
    "0402": "01005",
    "0603": "0201",
    "1005": "0402",
    "1608": "0603",
    "2012": "0805",
    "3216": "1206",
    "3225": "1210",
    "4532": "1812",
    "5750": "2220",
}

# Imperial codes that are also valid metric codes for a *different* body size.
_AMBIGUOUS_CODES = frozenset({"0402", "0603"})

_IMPERIAL_TO_METRIC: dict[str, str] = {
    imperial: metric for metric, imperial in _METRIC_TO_IMPERIAL.items()
}

FootprintConvention = Literal["auto", "metric", "imperial"]
FOOTPRINT_CONVENTIONS: tuple[str, ...] = ("auto", "metric", "imperial")

# IPC-7351 chip-capacitor land names, e.g. "CAPC1608X90N" - the digits are
# always metric.
_IPC_RE = re.compile(r"CAPC(\d{4})X\d+", re.IGNORECASE)
# KiCad-style "C_0402_1005Metric", or anything spelling out the convention.
_METRIC_RE = re.compile(r"(\d{4})\s*metric", re.IGNORECASE)
# A bare case code delimited by anything that isn't a digit.
_CODE_RE = re.compile(r"(?<!\d)(\d{4,5})(?!\d)")


def _has_explicit_imperial_marker(footprint: str, code: str) -> bool:
    """True when *footprint* names an imperial land pattern, not a bare code."""
    if code not in _AMBIGUOUS_CODES:
        return False
    # Underscore-delimited land name: C_0402_SL, FOOT_0603_X
    if re.search(rf'[_/\-]{re.escape(code)}(?:[_/\-]|$)', footprint, re.I):
        return True
    # Component prefix: C0402, C_0402, R0603. A trailing  does not
    # match before an underscore (both are word characters), so
    # C0402_SL and C0402-SL classified as different body sizes.
    if re.search(
            rf'(?:^|[_/\-])[CRLD](?:[_\-]?){re.escape(code)}(?![0-9])',
            footprint, re.I):
        return True
    return False


def _code_match_priority(code: str, footprint: str) -> int:
    """Higher = more confident. Used to pick among several bare codes."""
    if (code in _AMBIGUOUS_CODES
            and _has_explicit_imperial_marker(footprint, code)):
        return 4
    # An imperial key the name spells out outranks a bare metric-only token,
    # which is often an incidental part-number or dimension suffix. The other
    # order made C_0805_3216 resolve to 1206 instead of the 0805 it names.
    if code in DEFAULT_PACKAGE_MODELS and code not in _AMBIGUOUS_CODES:
        return 3
    if code in _METRIC_TO_IMPERIAL and code not in DEFAULT_PACKAGE_MODELS:
        return 2
    if code in _AMBIGUOUS_CODES:
        return 1
    return 0


# Substrings marking a part that has no SMD chip case size. Checked only
# before accepting a BARE metric code, because the EIA tantalum case codes
# overlap the metric chip table at exactly one point: A-case 3216 is also
# metric 3216 (imperial 1206). The others (3528, 6032, 7343) are not in the
# table and already resolve to None.
_NON_CHIP_MARKERS: tuple[str, ...] = ("TANT", "POLY", "ELEC", "ALUM",
                                      "CAPMP", "CAPAE")


def _is_non_chip_footprint(footprint: str) -> bool:
    """True when the name marks a part with no chip case size."""
    upper = footprint.upper()
    return any(marker in upper for marker in _NON_CHIP_MARKERS)


def _resolve_bare_code(
    code: str,
    conv: FootprintConvention,
    footprint: str,
) -> str | None:
    if code in _AMBIGUOUS_CODES:
        # An explicit convention answers the question the marker heuristic
        # exists to GUESS, so it wins. Testing the marker first meant a user
        # who selected Metric saw no change on C0603 / CAP_0603 / C_0603_SL --
        # the overwhelmingly common shapes, and the whole reason to select it.
        if conv == "metric":
            return _METRIC_TO_IMPERIAL.get(code)
        if conv == "imperial":
            return code
        # Auto: the imperial reading either way. The marker only raises the
        # match priority (see _code_match_priority); it does not change this.
        return code
    if code in DEFAULT_PACKAGE_MODELS:
        return code
    if code in _METRIC_TO_IMPERIAL:
        if conv == "imperial":
            # No imperial 1608 or 3216 chip package exists, so under a
            # declared imperial library this token is not a case code at all.
            return None
        if _is_non_chip_footprint(footprint):
            # Restores the module contract: a tantalum reports as unsupported
            # instead of silently taking MLCC parasitics two orders of
            # magnitude away from its real ESR.
            return None
        return _METRIC_TO_IMPERIAL[code]
    return None


def normalize_footprint_convention(convention: str) -> FootprintConvention:
    """Return a valid convention name, defaulting to ``auto``."""
    if convention in FOOTPRINT_CONVENTIONS:
        return convention  # type: ignore[return-value]
    return "auto"


def format_package_label(
    package: str | None,
    convention: str = "imperial",
) -> str:
    """Display label for a canonical (imperial-keyed) package name."""
    if not package:
        return "-"
    conv = normalize_footprint_convention(convention)
    if conv == "metric":
        return _IMPERIAL_TO_METRIC.get(package, package)
    return package


def package_detection_tooltip(
    footprint: str,
    package: str | None,
) -> str:
    """Tooltip for the Capacitors-tab Pkg column."""
    if not package:
        return (
            f"{footprint!r} is not a recognised SMD chip package. "
            "Set ESL and ESR on this part to include it in the "
            "impedance model.")
    imperial_label = format_package_label(package, "imperial")
    metric = _IMPERIAL_TO_METRIC.get(package)
    if metric:
        body = (
            f"SMD case size parsed from footprint {footprint!r} → "
            f"{imperial_label} ({metric} metric).")
    else:
        body = (
            f"SMD case size parsed from footprint {footprint!r} → "
            f"{imperial_label}.")
    return body + " It selects the default ESL / ESR from the package library."


def detect_package(
    footprint: str,
    *,
    convention: str = "auto",
) -> str | None:
    """Imperial case code for an SMD footprint name, or ``None``.

    Handles the conventions seen in the wild - a bare imperial code
    (``C_0402_SL``, ``0603``), a bare metric one (``1005B``, ``1608C``),
    an explicit metric suffix (``C_0402_1005Metric``), and IPC-7351 land
    names (``CAPC1608X90N``) whose digits are always metric.

    The return value is always the **imperial canonical key** used by
    :class:`PackageLibrary`, regardless of ``convention``. ``convention``
    only disambiguates bare ``0402`` / ``0603`` codes that exist in both
    systems.

    Returns ``None`` for anything else, which is the signal that the part is
    not an SMD chip capacitor and needs a per-part override to take part in the
    impedance model.
    """
    if not footprint:
        return None

    conv = normalize_footprint_convention(convention)

    ipc = _IPC_RE.search(footprint)
    if ipc:
        return _METRIC_TO_IMPERIAL.get(ipc.group(1))

    metric = _METRIC_RE.search(footprint)
    if metric:
        return _METRIC_TO_IMPERIAL.get(metric.group(1))

    best: tuple[int, int, str] | None = None
    for match in _CODE_RE.finditer(footprint):
        code = match.group(1)
        pkg = _resolve_bare_code(code, conv, footprint)
        if pkg is None:
            continue
        key = (_code_match_priority(code, footprint), -match.start(), pkg)
        if best is None or key > best:
            best = key
    return best[2] if best is not None else None


class PackageLibrary:
    """The editable case-size table, as shown in the Impedance tab's setup.

    Starts from :data:`DEFAULT_PACKAGE_MODELS`; user edits are stored per
    package name and round-trip through the ``.fypa`` project file. Only the
    values are editable - the set of packages is fixed, because it is what
    :func:`detect_package` can recognise.
    """

    def __init__(self, models: dict[str, PackageModel] | None = None) -> None:
        self._models = dict(models or DEFAULT_PACKAGE_MODELS)

    def __iter__(self):
        # Ordered by body size (the dict's insertion order), not alphabetically:
        # a table that runs 01005 → 2220 reads like a datasheet.
        return iter(self._models.values())

    def __len__(self) -> int:
        return len(self._models)

    def get(self, package: str | None) -> PackageModel | None:
        if not package:
            return None
        return self._models.get(package)

    def set_values(self, package: str, esl_h: float, esr_ohm: float) -> None:
        if package not in self._models:
            raise KeyError(f"unknown package {package!r}")
        self._models[package] = PackageModel(package, esl_h, esr_ohm)

    def reset(self) -> None:
        self._models = dict(DEFAULT_PACKAGE_MODELS)

    def is_default(self, package: str) -> bool:
        return self._models.get(package) == DEFAULT_PACKAGE_MODELS.get(package)

    def esl_is_default(self, package: str | None) -> bool:
        m, d = self._models.get(package or ""), DEFAULT_PACKAGE_MODELS.get(
            package or "")
        return m is None or d is None or m.esl_h == d.esl_h

    def esr_is_default(self, package: str | None) -> bool:
        m, d = self._models.get(package or ""), DEFAULT_PACKAGE_MODELS.get(
            package or "")
        return m is None or d is None or m.esr_ohm == d.esr_ohm

    def to_dict(self) -> dict:
        """Only the packages the user actually changed, so a later revision of
        the built-in defaults reaches projects that never overrode them."""
        return {
            name: {"esl_h": m.esl_h, "esr_ohm": m.esr_ohm}
            for name, m in self._models.items()
            if m != DEFAULT_PACKAGE_MODELS.get(name)
        }

    @classmethod
    def from_dict(cls, d: dict | None) -> PackageLibrary:
        lib = cls()
        for name, values in (d or {}).items():
            if name not in lib._models:
                continue        # a package this build no longer knows
            try:
                lib.set_values(name, float(values["esl_h"]),
                               float(values["esr_ohm"]))
            except (KeyError, TypeError, ValueError):
                continue
        return lib
