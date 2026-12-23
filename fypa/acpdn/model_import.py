"""Import a vendor capacitor model as an impedance table.

Supported:

* **Touchstone 2-port** (``.s2p``) as capacitor vendors publish them - the
  part measured either series-through (in the signal path) or shunt-through
  (across it). The fixture is detected from the low-frequency end: a
  capacitor is open there, so the right conversion reads a large |Z| and the
  wrong one a small one.

    series-through:  Z = 2·Z0·(1 − S21) / S21
    shunt-through:   Z = Z0·S21 / (2·(1 − S21))

* **Touchstone 1-port** (``.s1p``, S, Z or Y).
* **SPICE subcircuit** of R, L and C elements (the form Murata, TDK, KEMET
  and others publish), solved by nodal analysis between its first two pins.
  Other element types are reported and ignored.

The result is sampled on a log grid and stored in the project, so the setup
never depends on the original file. Vendor terms generally forbid
redistributing their models; FYPA only reads files the user downloaded.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

import numpy as np

_SI = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "m": 1e-3, "u": 1e-6,
       "µ": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}
_NUM_RE = re.compile(r"^([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*([a-zA-Zµ]*)")


@dataclass
class ImportedModel:
    name: str
    kind: str                 # "s2p-series", "s2p-shunt", "s1p", "spice"
    freqs_hz: np.ndarray
    z: np.ndarray
    warnings: list[str]

    def estimates(self) -> tuple[float | None, float | None, float | None]:
        """(C, ESL, ESR) read off the curve: C from the lowest frequency,
        ESL from the highest, ESR as the minimum real part near
        self-resonance."""
        f, z = self.freqs_hz, self.z
        w = 2 * math.pi * f
        c = l_h = esr = None
        if z[0].imag < 0:
            c = float(-1.0 / (w[0] * z[0].imag))
        if z[-1].imag > 0:
            l_h = float(z[-1].imag / w[-1])
        i = int(np.argmin(np.abs(z)))
        esr = float(abs(z[i].real))
        return c, l_h, esr


def _value(token: str) -> float:
    m = _NUM_RE.match(token.strip())
    if not m:
        raise ValueError(f"not a value: {token!r}")
    num = float(m.group(1))
    suf = m.group(2).lower()
    if suf.startswith("meg"):
        return num * 1e6
    for key in ("t", "g", "k", "m", "u", "µ", "n", "p", "f"):
        if suf.startswith(key):
            return num * _SI[key]
    return num


def _touchstone_rows(text: str):
    unit, fmt, param, rref = 1e9, "MA", "S", 50.0   # Touchstone defaults
    normalised = True        # Touchstone 1.0: Z and Y data are per R
    nums: list[float] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("!", 1)[0].strip()
        if not line:
            continue
        if line.startswith("#"):
            toks = line[1:].upper().split()
            for i, tok in enumerate(toks):
                if tok in ("HZ", "KHZ", "MHZ", "GHZ"):
                    unit = {"HZ": 1.0, "KHZ": 1e3, "MHZ": 1e6,
                            "GHZ": 1e9}[tok]
                elif tok in ("RI", "MA", "DB"):
                    fmt = tok
                elif tok in ("S", "Z", "Y"):
                    param = tok
                elif tok == "R" and i + 1 < len(toks):
                    rref = float(toks[i + 1])
            continue
        if line.startswith("["):
            # Touchstone 2.0 keywords. Version 2 stores Z and Y in ohms and
            # siemens rather than normalised to the reference resistance.
            if line.lower().startswith("[version]") and                     not line.split("]", 1)[1].strip().startswith("1"):
                normalised = False
            continue
        try:
            nums.extend(float(x) for x in line.split())
        except ValueError:
            raise ValueError(f"line {number} is not all numbers") from None
    return unit, fmt, param, rref, nums, normalised


def _pair(fmt: str, a: float, b: float) -> complex:
    if fmt == "RI":
        return complex(a, b)
    mag = a if fmt == "MA" else 10 ** (a / 20.0)
    return mag * complex(math.cos(math.radians(b)), math.sin(math.radians(b)))


def parse_touchstone(text: str, n_ports: int) -> tuple[np.ndarray,
                                                        np.ndarray, str, float]:
    """Frequencies (Hz), the parameter matrix per row (flattened, v1 port
    order), the parameter letter and the reference resistance. Z and Y are
    returned normalised to that resistance whatever the file's version."""
    unit, fmt, param, rref, nums, normalised = _touchstone_rows(text)
    per = 1 + 2 * n_ports * n_ports
    if len(nums) < per:
        raise ValueError("no data rows found")
    rows = len(nums) // per
    arr = np.asarray(nums[:rows * per]).reshape(rows, per)
    f = arr[:, 0] * unit
    m = np.empty((rows, n_ports * n_ports), dtype=np.complex128)
    for k in range(n_ports * n_ports):
        m[:, k] = [_pair(fmt, a, b) for a, b in
                   zip(arr[:, 1 + 2 * k], arr[:, 2 + 2 * k])]
    if not normalised and rref > 0:
        # Touchstone 2.0 Z and Y are in ohms and siemens.
        if param == "Z":
            m = m / rref
        elif param == "Y":
            m = m * rref
    return f, m, param, rref


def from_s2p(text: str, name: str = "") -> ImportedModel:
    f, m, param, z0 = parse_touchstone(text, 2)
    if param != "S":
        raise ValueError("only S-parameter 2-port files are supported")
    s21 = m[:, 1]                     # v1 order: S11 S21 S12 S22
    with np.errstate(divide="ignore", invalid="ignore"):
        z_series = 2 * z0 * (1 - s21) / s21
        z_shunt = z0 * s21 / (2 * (1 - s21))
    lo = int(np.argmin(f))
    if abs(z_series[lo]) >= abs(z_shunt[lo]):
        z, kind = z_series, "s2p-series"
    else:
        z, kind = z_shunt, "s2p-shunt"
    ok = np.isfinite(z)
    return ImportedModel(name, kind, f[ok], z[ok], [])


def from_s1p(text: str, name: str = "") -> ImportedModel:
    f, m, param, rref = parse_touchstone(text, 1)
    v = m[:, 0]
    with np.errstate(divide="ignore", invalid="ignore"):
        if param == "S":
            z = rref * (1 + v) / (1 - v)
        elif param == "Y":
            z = rref / v         # Touchstone Y is normalised to 1/R
        else:
            z = v * rref
    ok = np.isfinite(z)
    return ImportedModel(name, "s1p", f[ok], z[ok], [])


# A vendor capacitor model has a few dozen of each.
MAX_SPICE_NODES = 300
MAX_SPICE_ELEMENTS = 5000


def from_spice(text: str, name: str = "",
               freqs_hz: np.ndarray | None = None) -> ImportedModel:
    """Solve an R-L-C subcircuit between its first two pins."""
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("*"):
            continue
        line = line.split(";", 1)[0].strip()
        if line.startswith("+") and lines:
            lines[-1] += " " + line[1:].strip()
        else:
            lines.append(line)
    pins: list[str] | None = None
    elems: list[tuple[str, str, str, float]] = []
    warnings: list[str] = []
    sub_name = name
    inside = False
    for line in lines:
        toks = line.split()
        head = toks[0].upper()
        if head == ".SUBCKT":
            if pins is not None:
                break             # first subcircuit only
            sub_name = name or toks[1]
            pins = [t for t in toks[2:] if "=" not in t]
            inside = True
            continue
        if head.startswith(".ENDS"):
            if inside:
                break
            continue
        if head.startswith("."):
            continue
        if not inside and pins is not None:
            continue
        kind = head[0]
        if kind in "RLC" and len(toks) >= 4:
            try:
                val = _value(toks[3].split("=")[-1])
            except ValueError:
                warnings.append(f"{toks[0]}: value {toks[3]!r} not read")
                continue
            elems.append((kind, toks[1], toks[2], val))
        else:
            warnings.append(f"{toks[0]}: element type not supported, "
                            "ignored")
    if pins is None:
        # A bare netlist: take the nodes of the first element as the pins.
        if not elems:
            raise ValueError("no .SUBCKT and no R/L/C elements found")
        pins = [elems[0][1], elems[0][2]]
    if len(pins) < 2:
        raise ValueError("the subcircuit needs two pins")
    a, b = pins[0], pins[1]
    nodes = sorted({n for e in elems for n in e[1:3]} - {b})
    if a not in nodes:
        raise ValueError("the first pin is not connected to any element")
    if len(nodes) > MAX_SPICE_NODES or len(elems) > MAX_SPICE_ELEMENTS:
        raise ValueError(
            f"the subcircuit has {len(nodes)} nodes and {len(elems)} elements; "
            f"the most FYPA solves is {MAX_SPICE_NODES} and {MAX_SPICE_ELEMENTS}")
    idx = {n: i for i, n in enumerate(nodes)}
    if freqs_hz is None:
        freqs_hz = np.logspace(1, 10, 361)
    z = np.empty(len(freqs_hz), dtype=np.complex128)
    for k, f in enumerate(freqs_hz):
        w = 2 * math.pi * f
        y = np.zeros((len(nodes), len(nodes)), dtype=np.complex128)
        for kind, n1, n2, val in elems:
            if kind == "R":
                g = 1.0 / max(val, 1e-15)
            elif kind == "L":
                g = 1.0 / (1j * w * max(val, 1e-18))
            else:
                g = 1j * w * val
            i1 = idx.get(n1)
            i2 = idx.get(n2)
            if i1 is not None:
                y[i1, i1] += g
            if i2 is not None:
                y[i2, i2] += g
            if i1 is not None and i2 is not None:
                y[i1, i2] -= g
                y[i2, i1] -= g
        # Tiny conductance to the reference keeps floating nodes solvable.
        y[np.diag_indices_from(y)] += 1e-15
        rhs = np.zeros(len(nodes), dtype=np.complex128)
        rhs[idx[a]] = 1.0
        v = np.linalg.solve(y, rhs)
        z[k] = v[idx[a]]
    return ImportedModel(sub_name, "spice", np.asarray(freqs_hz), z,
                         warnings)


def import_file(path: str, text: str) -> ImportedModel:
    """Read a capacitor model file by its extension (or content)."""
    low = path.lower()
    name = re.sub(r"\.[^.]+$", "", path.replace("\\", "/").split("/")[-1])
    if low.endswith(".s2p"):
        return from_s2p(text, name)
    if low.endswith(".s1p"):
        return from_s1p(text, name)
    if re.search(r"^[ \t]*\.subckt", text, re.IGNORECASE | re.MULTILINE) or \
            low.endswith((".lib", ".mod", ".cir", ".sp", ".sub", ".txt")):
        return from_spice(text, name)
    raise ValueError("unrecognised model file - expected .s2p, .s1p or a "
                     "SPICE subcircuit")
