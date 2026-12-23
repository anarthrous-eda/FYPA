"""Capacitor types, package detection and the built-in parasitics library.

Every default value carries where it came from and how much to trust it, so
the Capacitor Models tab can show the source beside the number. The values
are typical figures for one example part per package, not limits; a user
entry or a per-part override always wins.

Shape of the data (decision recorded in plan.md §7.5):

* **MLCC** - ESL is a per-package constant; ESR depends on capacitance and
  package, read from the Intel/Altera PDN Tool 2.0 library and interpolated
  on log capacitance. A single ESR per package is right near 100 nF and off
  by up to 6x at 1 nF, which is why the table is by value.
* **Tantalum** - ESL by EIA case letter (KYOCERA AVX), ESR a per-type
  starting value marked "check datasheet": tantalum ESR is a property of the
  part number, not the case.
* **Polymer and aluminium** - one example per family; aluminium electrolytic
  ESL by can diameter (Vishay).

Values marked ``estimate`` had no primary source found; they are kept close
to their neighbours and say so.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

# --- capacitor types ----------------------------------------------------------

CAP_TYPES: dict[str, str] = {
    "mlcc": "MLCC",
    "mlcc_reverse": "MLCC, reverse geometry",
    "mlcc_3t": "MLCC, 3-terminal",
    "x2y": "X2Y",
    "idc": "Interdigitated (IDC)",
    "tant_mno2": "Tantalum (MnO₂)",
    "tant_polymer": "Tantalum polymer",
    "polymer_chip": "Polymer chip (POSCAP / SP-Cap)",
    "al_polymer": "Aluminium polymer",
    "al_elec": "Aluminium electrolytic",
}

# Types whose ESR is a per-part-number property: the default is a starting
# point the UI asks the user to check against the datasheet.
PER_PART_ESR_TYPES = frozenset({
    "tant_mno2", "tant_polymer", "polymer_chip", "al_polymer", "al_elec"})


# --- sources ------------------------------------------------------------------

@dataclass(frozen=True)
class Source:
    key: str
    title: str
    url: str


SOURCES: dict[str, Source] = {s.key: s for s in (
    Source("intel_pdn2", "Intel/Altera Device-Specific PDN Tool 2.0 user "
           "guide (UG-01157), library tab",
           "https://datasheet.datasheetarchive.com/originals/crawler/"
           "altera.com/ff6b930c8c6c909b33049ce5f0108e15.pdf"),
    Source("avx_mlcc", "KYOCERA AVX, Parasitic Inductance of Multilayer "
           "Ceramic Capacitors (Cain)",
           "https://kyocera-avx.com/docs/techinfo/CeramicCapacitors/"
           "parasitc.pdf"),
    Source("avx_tant", "KYOCERA AVX, Tantalum Technical Summary and "
           "Application Guidelines §1.6",
           "https://www.kyocera-avx.com/docs/techinfo/TechSumAppGuide.pdf"),
    Source("avx_lowl", "KYOCERA AVX low-inductance capacitor catalogue",
           "https://docs.rs-online.com/87ce/0900766b815dede4.pdf"),
    Source("vishay_tant", "Vishay tantalum FAQ (document 40110)",
           "https://www.vishay.com/docs/40110/faq.pdf"),
    Source("vishay_al", "Vishay 150 CRZ aluminium capacitors datasheet",
           "https://www.vishay.com/docs/28395/150crz.pdf"),
    Source("kemet_poly", "KEMET, Capacitors for DC applications "
           "(T520 / T528 / T530)",
           "https://irp.cdn-website.com/e7a7b959/files/uploaded/"
           "Capacitors-for-DC-Applications-Kemet+.pdf"),
    Source("xilinx_ug483", "AMD/Xilinx UG483 7 Series PCB Design Guide, "
           "Table 2-5",
           "https://0x04.net/~mwk/doc/xilinx/ug/ug483_7Series_PCB.pdf"),
    Source("panasonic_poly", "Panasonic polymer capacitors (SP-Cap, POSCAP)",
           "https://industrial.panasonic.com/ww/products/capacitors/"
           "polymer-capacitors"),
    Source("wurth_anp109", "Würth Elektronik ANP109 (aluminium capacitors)",
           "https://www.we-online.com/catalog/media/"
           "o720421v410%20ANP109a%20EN.pdf"),
    Source("samsung_lineup", "Samsung Electro-Mechanics MLCC line-up "
           "(low-ESL parts)",
           "https://product.samsungsem.com/mlcc/lineup-search.do"),
    Source("yageo_np0", "Yageo NP0 microwave MLCC datasheet",
           "https://datasheet.octopart.com/CM0805JRNPO9BN100-Yageo-"
           "datasheet-13693506.pdf"),
    Source("estimate", "No primary source found - estimate between "
           "neighbouring sizes", ""),
)}


# --- MLCC ---------------------------------------------------------------------

# Intel PDN Tool 2.0 library: ESR (Ω) by capacitance (µF) and footprint.
# Read from the user guide's screenshots (low resolution), so individual
# digits are unverified until checked against the spreadsheet itself.
INTEL_ESR_CAPS_UF: tuple[float, ...] = (
    0.001, 0.0022, 0.0047, 0.01, 0.022, 0.047, 0.1, 0.22, 0.47, 1.0, 2.2, 4.7)
INTEL_ESR_OHM: dict[str, tuple[float, ...]] = {
    "0201": (0.101, 0.100, 0.072, 0.052, 0.039, 0.036, 0.026, 0.018, 0.014,
             0.010, 0.008, 0.006),
    "0402": (0.161, 0.115, 0.083, 0.060, 0.043, 0.038, 0.028, 0.020, 0.016,
             0.012, 0.009, 0.007),
    "0603": (0.261, 0.186, 0.134, 0.097, 0.069, 0.050, 0.036, 0.026, 0.023,
             0.017, 0.012, 0.008),
    "0805": (0.276, 0.179, 0.118, 0.078, 0.051, 0.033, 0.022, 0.014, 0.009,
             0.007, 0.006, 0.004),
    "1206": (0.415, 0.269, 0.177, 0.117, 0.076, 0.050, 0.033, 0.021, 0.014,
             0.009, 0.006, 0.005),
}
INTEL_ESR_VERIFIED = False

# Which Intel column a package without its own column reads.
_ESR_COLUMN: dict[str, str] = {
    "01005": "0201", "0201": "0201", "0402": "0402", "0603": "0603",
    "0805": "0805", "1206": "1206", "1210": "1206", "1812": "1206",
    "2220": "1206",
    # Reverse geometry: same electrode area as the standard part of the
    # same body, so the same column.
    "0204": "0201", "0306": "0603", "0508": "0805", "0612": "1206",
}


@dataclass(frozen=True)
class EslEntry:
    """A per-package ESL default with its provenance."""
    esl_nh: float
    source: str
    confidence: str
    alternatives: tuple[str, ...] = ()


# MLCC ESL by imperial case code (decision 8: the Intel set where it has a
# value). ``alternatives`` lists the other published figures so the spread
# is visible in the library view.
MLCC_ESL: dict[str, EslEntry] = {
    "01005": EslEntry(0.20, "estimate", "very low"),
    "0201": EslEntry(0.30, "intel_pdn2", "medium",
                     ("measured extractions 0.05 to 0.15 nH (de-embedded)",)),
    "0402": EslEntry(0.40, "intel_pdn2", "medium",
                     ("TI SPRABJ7 example 0.2 nH", "TDK 0.2 to 0.3 nH",
                      "Xilinx UG933 example 0.9 nH")),
    "0603": EslEntry(0.50, "intel_pdn2", "medium",
                     ("Yageo 0.6 nH", "Murata 0.6 nH",
                      "KYOCERA AVX measured 0.87 nH")),
    "0805": EslEntry(0.60, "intel_pdn2", "medium",
                     ("Yageo 1.0 nH", "KYOCERA AVX measured 1.05 nH",
                      "Xilinx UG483 max 0.5 nH")),
    "1206": EslEntry(1.00, "intel_pdn2", "medium",
                     ("Yageo 1.0 nH", "KYOCERA AVX measured 1.2 nH")),
    "1210": EslEntry(1.00, "xilinx_ug483", "medium",
                     ("KYOCERA AVX measured 0.98 nH",)),
    "1812": EslEntry(1.40, "estimate", "low",
                     ("KYOCERA AVX fit extrapolates to 1.5 nH",)),
    "2220": EslEntry(1.80, "estimate", "low",
                     ("KYOCERA AVX fit extrapolates to 1.6 nH",)),
    "0204": EslEntry(0.20, "estimate", "low"),
    "0306": EslEntry(0.25, "estimate", "low",
                     ("Murata about 0.2 nH", "KYOCERA AVX fit 0.53 nH")),
    "0508": EslEntry(0.30, "estimate", "low",
                     ("KYOCERA AVX measured 0.60 nH",
                      "KYOCERA AVX: reverse geometry is 60 % below standard")),
    "0612": EslEntry(0.35, "estimate", "low",
                     ("KYOCERA AVX measured 0.61 nH",)),
}

REVERSE_GEOMETRY = frozenset({"0204", "0306", "0508", "0612"})


def mlcc_esr_ohm(package: str | None, capacitance_f: float | None) -> float | None:
    """ESR from the Intel table, log-interpolated in capacitance and clamped
    at the table's ends. ``None`` for a package with no column."""
    col = _ESR_COLUMN.get(package or "")
    if col is None:
        return None
    values = INTEL_ESR_OHM[col]
    if not capacitance_f or capacitance_f <= 0:
        return values[INTEL_ESR_CAPS_UF.index(0.1)]
    c_uf = capacitance_f * 1e6
    xs = [math.log10(c) for c in INTEL_ESR_CAPS_UF]
    x = math.log10(c_uf)
    if x <= xs[0]:
        return values[0]
    if x >= xs[-1]:
        return values[-1]
    for i in range(len(xs) - 1):
        if xs[i] <= x <= xs[i + 1]:
            t = (x - xs[i]) / (xs[i + 1] - xs[i])
            lo, hi = math.log10(values[i]), math.log10(values[i + 1])
            return 10 ** (lo + t * (hi - lo))
    return values[-1]


# --- tantalum, polymer, aluminium --------------------------------------------

# ESL by EIA case letter. AVX's moulded TAJ-family figures are the default;
# Vishay's moulded figures are listed as the alternative.
TANT_ESL: dict[str, EslEntry] = {
    "A": EslEntry(1.8, "avx_tant", "medium", ("Vishay moulded 1.2 nH",)),
    "B": EslEntry(1.8, "avx_tant", "medium", ("Vishay moulded 1.6 nH",)),
    "C": EslEntry(2.2, "avx_tant", "medium", ("Vishay moulded 2.4 nH",)),
    "D": EslEntry(2.4, "avx_tant", "medium",
                  ("Vishay moulded 2.7 nH", "Xilinx UG483 max 2.0 nH",
                   "AVX multi-anode D 1.0 nH")),
    "E": EslEntry(2.5, "avx_tant", "medium", ("Vishay moulded 2.9 nH",)),
    "V": EslEntry(2.4, "avx_tant", "medium",
                  ("Vishay moulded 2.5 nH", "KEMET T520V 1.8 nH")),
    "X": EslEntry(2.4, "avx_tant", "medium", ("KEMET T530X 2.4 nH",)),
}
TANT_CASE_METRIC: dict[str, str] = {
    "A": "3216-18", "B": "3528-21", "C": "6032-28", "D": "7343-31",
    "E": "7343-43", "V": "7343-20", "X": "7343-43",
}


@dataclass(frozen=True)
class EsrEntry:
    esr_ohm: float
    source: str
    confidence: str


TANT_MNO2_ESR: dict[str, EsrEntry] = {
    "A": EsrEntry(3.5, "avx_tant", "low"),
    "B": EsrEntry(3.5, "avx_tant", "low"),
    "C": EsrEntry(1.5, "estimate", "very low"),
    "D": EsrEntry(0.9, "avx_tant", "low"),
    "E": EsrEntry(0.9, "estimate", "very low"),
    "V": EsrEntry(0.9, "estimate", "very low"),
    "X": EsrEntry(0.9, "estimate", "very low"),
}
TANT_POLYMER_ESR: dict[str, EsrEntry] = {
    "A": EsrEntry(0.070, "estimate", "very low"),
    "B": EsrEntry(0.035, "kemet_poly", "medium"),
    "C": EsrEntry(0.040, "estimate", "very low"),
    "D": EsrEntry(0.025, "xilinx_ug483", "low"),
    "E": EsrEntry(0.010, "estimate", "low"),
    "V": EsrEntry(0.006, "kemet_poly", "medium"),
    "X": EsrEntry(0.005, "kemet_poly", "medium"),
}

# Aluminium electrolytic ESL by can diameter (mm, lower bound).
AL_ELEC_ESL_BY_DIAMETER: tuple[tuple[float, EslEntry], ...] = (
    (0.0, EslEntry(6.0, "estimate", "low",
                   ("no data below Ø8 mm; Vishay Ø8 mm 6 nH",))),
    (8.0, EslEntry(6.0, "vishay_al", "medium")),
    (10.0, EslEntry(8.0, "vishay_al", "medium")),
    (12.5, EslEntry(11.0, "vishay_al", "medium")),
)


@dataclass(frozen=True)
class FamilyEntry:
    esl_nh: float
    esr_ohm: float
    esl_source: str
    esr_source: str
    confidence: str
    note: str = ""


FAMILY_DEFAULTS: dict[str, FamilyEntry] = {
    "mlcc_3t": FamilyEntry(0.065, 0.010, "samsung_lineup", "estimate",
                           "medium"),
    "x2y": FamilyEntry(0.056, 0.010, "intel_pdn2", "intel_pdn2", "medium"),
    "idc": FamilyEntry(0.060, 0.010, "avx_lowl", "estimate", "medium",
                       "0508 IDC 50 pH, 0612 IDC 60 pH"),
    "polymer_chip": FamilyEntry(0.7, 0.006, "panasonic_poly",
                                "panasonic_poly", "medium",
                                "POSCAP; SP-Cap low-ESL series 0.5 nH"),
    "al_polymer": FamilyEntry(3.9, 0.0207, "wurth_anp109", "wurth_anp109",
                              "medium", "one 47 µF 16 V part"),
    "al_elec": FamilyEntry(8.0, 0.411, "vishay_al", "wurth_anp109", "medium",
                           "ESL by can diameter where the footprint gives it"),
}


# --- the resolved default -----------------------------------------------------

@dataclass(frozen=True)
class DefaultModel:
    """What the library says for one (type, package, capacitance)."""
    cap_type: str
    package: str | None
    esl_h: float | None
    esr_ohm: float | None
    esl_source: str = ""
    esr_source: str = ""
    confidence: str = ""
    alternatives: tuple[str, ...] = ()
    check_datasheet: bool = False

    @property
    def known(self) -> bool:
        return self.esl_h is not None and self.esr_ohm is not None

    def source_text(self) -> str:
        if not self.known:
            return "No library entry"
        a = SOURCES.get(self.esl_source)
        b = SOURCES.get(self.esr_source)
        parts = []
        if a is not None:
            parts.append(f"ESL: {_short(a)}")
        if b is not None:
            parts.append(f"ESR: {_short(b)}")
        return "; ".join(parts)


def _short(s: Source) -> str:
    if s.key == "estimate":
        return "estimate"
    return s.title.split(",")[0].split(" (")[0]


def default_model(cap_type: str, package: str | None,
                  capacitance_f: float | None) -> DefaultModel:
    """Library default for one capacitor."""
    if cap_type in ("mlcc", "mlcc_reverse"):
        entry = MLCC_ESL.get(package or "")
        esr = mlcc_esr_ohm(package, capacitance_f)
        if entry is None or esr is None:
            return DefaultModel(cap_type, package, None, None)
        return DefaultModel(
            cap_type, package, entry.esl_nh * 1e-9, esr,
            esl_source=entry.source, esr_source="intel_pdn2",
            confidence=entry.confidence, alternatives=entry.alternatives)
    if cap_type in ("tant_mno2", "tant_polymer"):
        case = package or "D"
        esl = TANT_ESL.get(case, TANT_ESL["D"])
        table = TANT_MNO2_ESR if cap_type == "tant_mno2" else TANT_POLYMER_ESR
        esr = table.get(case, table["D"])
        return DefaultModel(
            cap_type, case, esl.esl_nh * 1e-9, esr.esr_ohm,
            esl_source=esl.source, esr_source=esr.source,
            confidence=esr.confidence, alternatives=esl.alternatives,
            check_datasheet=True)
    if cap_type == "al_elec":
        fam = FAMILY_DEFAULTS["al_elec"]
        esl_entry = None
        diameter = _diameter_of(package)
        if diameter is not None:
            for lo, e in AL_ELEC_ESL_BY_DIAMETER:
                if diameter >= lo:
                    esl_entry = e
        esl_nh = esl_entry.esl_nh if esl_entry else fam.esl_nh
        return DefaultModel(
            cap_type, package, esl_nh * 1e-9, fam.esr_ohm,
            esl_source=(esl_entry.source if esl_entry else "estimate"),
            esr_source=fam.esr_source, confidence="low",
            alternatives=(esl_entry.alternatives if esl_entry else ()),
            check_datasheet=True)
    fam = FAMILY_DEFAULTS.get(cap_type)
    if fam is None:
        return DefaultModel(cap_type, package, None, None)
    return DefaultModel(
        cap_type, package, fam.esl_nh * 1e-9, fam.esr_ohm,
        esl_source=fam.esl_source, esr_source=fam.esr_source,
        confidence=fam.confidence,
        alternatives=((fam.note,) if fam.note else ()),
        check_datasheet=cap_type in PER_PART_ESR_TYPES)


def _diameter_of(package: str | None) -> float | None:
    if package and package.startswith("D") and package[1:]:
        try:
            return float(package[1:])
        except ValueError:
            return None
    return None


# --- classification from the footprint ---------------------------------------

_TANT_MARKERS = ("TANT", "CAPMP", "TAJ", "TPS", "T491", "T495", "TCJ",
                 "TLJ", "TMJ", "TRJ", "THJ", "293D", "593D", "TR3")
_TANT_POLY_MARKERS = ("T520", "T530", "T528", "TPE", "TCJ", "POLYMER")
_POLY_CHIP_MARKERS = ("POSCAP", "SPCAP", "SP-CAP", "SP_CAP", "TPF", "TPB")
_AL_MARKERS = ("CAPAE", "ELEC", "ALUM", "CP_RADIAL", "RADIAL", "CPOL",
               "OSCON", "SVP", "CAP-ALU", "ALU_")
_AL_POLY_MARKERS = ("OSCON", "SVP", "SVPF", "POLY")
_X2Y_MARKERS = ("X2Y",)
_IDC_MARKERS = ("IDC", "LICA", "LLA", "LLM")
_3T_MARKERS = ("NFM", "3T", "FEEDTHRU", "FEEDTHROUGH", "3TERM", "YFF")

_CASE_RE = re.compile(
    r"(?:CASE|TANT|SIZE)[\s_\-]?([ABCDEVXY])(?![A-Z0-9])", re.IGNORECASE)
_CASE_SUFFIX_RE = re.compile(r"(?<![A-Z0-9])([ABCDEV])[\s_\-]?CASE",
                             re.IGNORECASE)
_EIA_RE = re.compile(r"(3216|3528|6032|7343|7360|7361)(?:[\-_X]?(\d{2,3}))?")
_DIAM_RE = re.compile(r"(?:_D|DIA|Ø|\bD)(\d{1,2}(?:\.\d+)?)\s*MM", re.IGNORECASE)
_CAPAE_RE = re.compile(r"CAPAE(\d{3,4})X", re.IGNORECASE)


def _has(upper: str, markers: tuple[str, ...]) -> bool:
    return any(m in upper for m in markers)


def _tant_case(upper: str) -> str | None:
    m = _CASE_RE.search(upper) or _CASE_SUFFIX_RE.search(upper)
    if m:
        letter = m.group(1).upper()
        return "X" if letter == "Y" else letter
    m = _EIA_RE.search(upper)
    if m:
        code, height = m.group(1), m.group(2)
        h = None
        if height:
            h = float(height) / (100.0 if len(height) == 3 else 10.0)
        if code == "3216":
            return "A"
        if code == "3528":
            return "B"
        if code == "6032":
            return "C"
        if h is not None and h >= 3.8:
            return "E"
        if h is not None and h <= 2.2:
            return "V"
        return "D"
    return None


def _can_diameter(upper: str) -> float | None:
    m = _CAPAE_RE.search(upper)
    if m:
        digits = m.group(1)
        return float(digits) / (100.0 if len(digits) >= 3 else 10.0)
    m = _DIAM_RE.search(upper)
    if m:
        return float(m.group(1))
    return None


def classify(footprint: str | None, chip_package: str | None
             ) -> tuple[str | None, str | None]:
    """``(cap_type, library_package)`` from the footprint name and the
    already-detected chip case size. ``(None, None)`` when nothing fits -
    the part then needs a user model to be included.

    The package key depends on the type: an imperial case code for MLCCs,
    an EIA case letter for tantalum, ``"D<mm>"`` for an aluminium can.
    """
    upper = (footprint or "").upper()
    # Tantalum first: "TANTALUM" contains "ALUM".
    if _has(upper, _TANT_MARKERS) or (_tant_case(upper) and chip_package is None
                                      and _EIA_RE.search(upper)):
        case = _tant_case(upper) or "D"
        if _has(upper, _TANT_POLY_MARKERS):
            return "tant_polymer", case
        return "tant_mno2", case
    if _has(upper, _POLY_CHIP_MARKERS):
        return "polymer_chip", None
    if _has(upper, _AL_MARKERS):
        d = _can_diameter(upper)
        pkg = None if d is None else f"D{d:g}"
        if _has(upper, _AL_POLY_MARKERS):
            return "al_polymer", pkg
        return "al_elec", pkg
    if chip_package:
        if _has(upper, _X2Y_MARKERS):
            return "x2y", chip_package
        if _has(upper, _3T_MARKERS):
            return "mlcc_3t", chip_package
        if _has(upper, _IDC_MARKERS):
            return "idc", chip_package
        if chip_package in REVERSE_GEOMETRY:
            return "mlcc_reverse", chip_package
        return "mlcc", chip_package
    return None, None


def package_label(cap_type: str | None, package: str | None,
                  convention: str = "imperial") -> str:
    """Display label for a library package key."""
    if not package:
        return "-"
    if cap_type in ("tant_mno2", "tant_polymer"):
        return f"{package} ({TANT_CASE_METRIC.get(package, '?')})"
    if cap_type in ("al_elec", "al_polymer") and package.startswith("D"):
        return f"Ø{package[1:]} mm"
    from fypa.caploop.packages import format_package_label
    return format_package_label(package, convention)


# --- groups -------------------------------------------------------------------

GROUP_BY = ("package_value", "package", "part_number")


def group_key(cap_type: str | None, package: str | None,
              capacitance_f: float | None, group_by: str = "package_value",
              part_number: str | None = None) -> str:
    """The key capacitors share a model under. Grouping by part number
    falls back to package and value for a part that names none."""
    t = cap_type or "unknown"
    p = package or "-"
    if group_by == "part_number" and part_number:
        return f"{t}|{p}|pn:{part_number}"
    if group_by == "package":
        return f"{t}|{p}"
    if capacitance_f and capacitance_f > 0:
        c = f"{capacitance_f:.3g}"
    else:
        c = "?"
    return f"{t}|{p}|{c}"


def _number(v: Any) -> float:
    x = float(v)
    if not math.isfinite(x):
        raise ValueError("a value is not a finite number")
    return x


@dataclass
class ModelChoice:
    """One candidate model for a group (decision: several per group with one
    in use, the PIPro pattern)."""
    name: str
    esl_h: float
    esr_ohm: float
    cost: float | None = None
    includes_mounting: bool = False
    note: str = ""
    # An imported vendor model (fypa.acpdn.model_import): the impedance
    # table replaces C / ESR / ESL, which then only describe it.
    table_f: list[float] = field(default_factory=list)
    table_re: list[float] = field(default_factory=list)
    table_im: list[float] = field(default_factory=list)
    source_file: str = ""
    # A candidate of another value in the same footprint (the optimiser's
    # "three 100 nF for one 1 µF"); None = the group's own value.
    capacitance_f: float | None = None

    @property
    def is_table(self) -> bool:
        return len(self.table_f) >= 2

    def to_dict(self) -> dict:
        return {"name": self.name, "esl_h": self.esl_h,
                "esr_ohm": self.esr_ohm, "cost": self.cost,
                "includes_mounting": self.includes_mounting,
                "note": self.note, "table_f": list(self.table_f),
                "table_re": list(self.table_re),
                "table_im": list(self.table_im),
                "source_file": self.source_file,
                "capacitance_f": self.capacitance_f}

    @classmethod
    def from_dict(cls, d: dict) -> ModelChoice:
        tables = [[_number(x) for x in d.get(k) or []]
                  for k in ("table_f", "table_re", "table_im")]
        if len({len(t) for t in tables}) > 1:
            raise ValueError("the columns of its table differ in length")
        return cls(name=str(d.get("name") or "User"),
                   esl_h=_number(d["esl_h"]), esr_ohm=_number(d["esr_ohm"]),
                   cost=(None if d.get("cost") in (None, "")
                         else _number(d["cost"])),
                   includes_mounting=bool(d.get("includes_mounting", False)),
                   note=str(d.get("note") or ""),
                   table_f=tables[0], table_re=tables[1], table_im=tables[2],
                   source_file=str(d.get("source_file") or ""),
                   capacitance_f=(None if d.get("capacitance_f") in (None, "")
                                  else _number(d["capacitance_f"])))


@dataclass
class GroupModel:
    """User state for one group: candidate models, which is in use, and an
    optional type correction. No candidates = the library default."""
    key: str
    models: list[ModelChoice] = field(default_factory=list)
    active: int = -1            # -1 = library default
    cap_type: str | None = None  # user correction of the detected type
    package: str | None = None   # user correction of the library package
    cost: float | None = None    # unit cost when the library model is in use
    # Derating (fypa.acpdn.derate). None = the default for the part.
    dielectric: str | None = None
    rated_v: float | None = None
    dc_bias_pct: float | None = None   # vendor's loss at this bias, %
    temp_pct: float = 0.0
    ageing_pct: float = 0.0
    tolerance_pct: float | None = None

    def active_model(self) -> ModelChoice | None:
        if 0 <= self.active < len(self.models):
            return self.models[self.active]
        return None

    def to_dict(self) -> dict:
        return {"models": [m.to_dict() for m in self.models],
                "active": self.active, "cap_type": self.cap_type,
                "package": self.package, "cost": self.cost,
                "dielectric": self.dielectric, "rated_v": self.rated_v,
                "dc_bias_pct": self.dc_bias_pct, "temp_pct": self.temp_pct,
                "ageing_pct": self.ageing_pct,
                "tolerance_pct": self.tolerance_pct}

    def has_settings(self) -> bool:
        return bool(self.models or self.cap_type or self.package
                    or self.cost is not None or self.dielectric
                    or self.rated_v is not None
                    or self.dc_bias_pct is not None or self.temp_pct
                    or self.ageing_pct or self.tolerance_pct is not None)

    @classmethod
    def from_dict(cls, key: str, d: dict) -> GroupModel:
        models = []
        for m in d.get("models") or []:
            try:
                models.append(ModelChoice.from_dict(m))
            except (KeyError, TypeError, ValueError):
                continue
        active = int(d.get("active", -1))
        if active >= len(models):
            active = -1
        cost = d.get("cost")

        def _opt(k):
            v = d.get(k)
            return None if v in (None, "") else _number(v)

        def _word(k):
            v = d.get(k)
            if v is not None and not isinstance(v, str):
                raise ValueError(f"{k} is not text")
            return v or None

        cap_type = _word("cap_type")
        if cap_type is not None and cap_type not in CAP_TYPES:
            raise ValueError(f"unknown capacitor type {cap_type[:40]!r}")
        return cls(key=key, models=models, active=active,
                   cap_type=cap_type, package=_word("package"),
                   cost=None if cost in (None, "") else _number(cost),
                   dielectric=_word("dielectric"),
                   rated_v=_opt("rated_v"), dc_bias_pct=_opt("dc_bias_pct"),
                   temp_pct=_number(d.get("temp_pct") or 0.0),
                   ageing_pct=_number(d.get("ageing_pct") or 0.0),
                   tolerance_pct=_opt("tolerance_pct"))


@dataclass(frozen=True)
class ResolvedModel:
    """The model one capacitor ends up with, and why."""
    cap_type: str | None
    package: str | None
    esl_h: float | None
    esr_ohm: float | None
    origin: str               # "override", "group", "library", "none"
    source_text: str
    confidence: str = ""
    check_datasheet: bool = False
    includes_mounting: bool = False
    cost: float | None = None
    table: ModelChoice | None = None      # imported impedance in use

    @property
    def known(self) -> bool:
        return self.esl_h is not None and self.esr_ohm is not None


def resolve(cap_type: str | None, package: str | None,
            capacitance_f: float | None, group: GroupModel | None,
            esl_override: float | None = None,
            esr_override: float | None = None,
            package_library=None) -> ResolvedModel:
    """Resolution order (plan.md §7.2): per-part override, then the group's
    model in use, then the library default."""
    if group is not None:
        cap_type = group.cap_type or cap_type
        package = group.package or package
    lib = (default_model(cap_type, package, capacitance_f) if cap_type
           else DefaultModel("", package, None, None))
    esl, esr = lib.esl_h, lib.esr_ohm
    origin = "library" if lib.known else "none"
    text = lib.source_text()
    conf = lib.confidence
    includes_mounting = False
    cost = group.cost if group is not None else None

    # A user edit of the package table (Capacitor Models > Library) is a
    # library change for every part of that size.
    if package_library is not None and cap_type in ("mlcc", "mlcc_reverse"):
        pm = package_library.get(package)
        if pm is not None:
            if not package_library.esl_is_default(package):
                esl = pm.esl_h
                text = "Package table (edited)"
                origin = "library"
            if not package_library.esr_is_default(package):
                esr = pm.esr_ohm
                text = "Package table (edited)"
                origin = "library"

    chosen = group.active_model() if group is not None else None
    if chosen is not None:
        esl, esr = chosen.esl_h, chosen.esr_ohm
        origin = "group"
        text = f"Group model: {chosen.name}"
        conf = "user"
        includes_mounting = chosen.includes_mounting
        cost = chosen.cost if chosen.cost is not None else cost
        if chosen.is_table:
            text = f"Imported model: {chosen.name}"
    if esl_override is not None or esr_override is not None:
        if esl_override is not None:
            esl = esl_override
        if esr_override is not None:
            esr = esr_override
        origin = "override"
        text = "Per-part override"
        conf = "user"
    return ResolvedModel(
        cap_type=cap_type, package=package, esl_h=esl, esr_ohm=esr,
        origin=origin if (esl is not None and esr is not None) else "none",
        source_text=text, confidence=conf,
        check_datasheet=lib.check_datasheet and origin == "library",
        includes_mounting=includes_mounting, cost=cost,
        table=chosen if (chosen is not None and chosen.is_table
                         and origin == "group") else None)


def srf_hz(capacitance_f: float | None, l_h: float | None) -> float | None:
    if not capacitance_f or not l_h or capacitance_f <= 0 or l_h <= 0:
        return None
    return 1.0 / (2.0 * math.pi * math.sqrt(capacitance_f * l_h))


def library_rows() -> list[dict]:
    """Every built-in entry, flattened for the library view."""
    rows: list[dict] = []
    for pkg, e in MLCC_ESL.items():
        t = "mlcc_reverse" if pkg in REVERSE_GEOMETRY else "mlcc"
        esr100 = mlcc_esr_ohm(pkg, 100e-9)
        rows.append({"type": t, "package": pkg, "esl_nh": e.esl_nh,
                     "esr": f"{esr100 * 1e3:.3g} mΩ at 100 nF (by value)"
                     if esr100 else "-",
                     "source": SOURCES[e.source], "esr_source":
                     SOURCES["intel_pdn2"], "confidence": e.confidence,
                     "alternatives": e.alternatives})
    for case, e in TANT_ESL.items():
        for t, table in (("tant_mno2", TANT_MNO2_ESR),
                         ("tant_polymer", TANT_POLYMER_ESR)):
            r = table[case]
            rows.append({"type": t, "package": case, "esl_nh": e.esl_nh,
                         "esr": f"{_fmt_ohm(r.esr_ohm)} (check datasheet)",
                         "source": SOURCES[e.source],
                         "esr_source": SOURCES[r.source],
                         "confidence": r.confidence,
                         "alternatives": e.alternatives})
    for lo, e in AL_ELEC_ESL_BY_DIAMETER[1:]:
        rows.append({"type": "al_elec", "package": f"D{lo:g}",
                     "esl_nh": e.esl_nh,
                     "esr": f"{_fmt_ohm(FAMILY_DEFAULTS['al_elec'].esr_ohm)} "
                            "(check datasheet)",
                     "source": SOURCES[e.source],
                     "esr_source": SOURCES["wurth_anp109"],
                     "confidence": e.confidence,
                     "alternatives": e.alternatives})
    for t, fam in FAMILY_DEFAULTS.items():
        if t == "al_elec":
            continue
        rows.append({"type": t, "package": "-", "esl_nh": fam.esl_nh,
                     "esr": _fmt_ohm(fam.esr_ohm),
                     "source": SOURCES[fam.esl_source],
                     "esr_source": SOURCES[fam.esr_source],
                     "confidence": fam.confidence,
                     "alternatives": ((fam.note,) if fam.note else ())})
    return rows


def _fmt_ohm(r: float) -> str:
    return f"{r * 1e3:.3g} mΩ" if r < 1.0 else f"{r:.3g} Ω"
