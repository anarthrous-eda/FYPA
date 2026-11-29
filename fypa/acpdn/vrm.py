"""Regulator (VRM) output-impedance models.

Decided in plan.md §6.1: a basic R-L model preset from the regulator type is
the default, marked *assumed* until the user edits it; while assumed, the
region below the loop bandwidth is excluded from pass/fail and shaded on the
plot. An advanced mode adds the four-element model, an imported impedance
(CSV or 1-port Touchstone), a phase count and an "includes output
capacitors" flag.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

KINDS = ("rl", "open", "four", "table")
KIND_LABELS = {
    "rl": "R-L",
    "open": "Open loop (no VRM)",
    "four": "Four-element",
    "table": "Imported impedance",
}

# Presets by regulator type: (R ohm, L henry, loop bandwidth Hz).
# R-L from the Intel/Altera PDN Tool 2.0 VRM presets; bandwidths are
# working values with no source (plan.md §6.1).
PRESETS: dict[str, tuple[float, float, float]] = {
    "ldo": (0.001, 2e-9, 1e6),
    "smps": (0.001, 20e-9, 100e3),
    "source": (0.001, 20e-9, 100e3),
}
PRESET_LABELS = {"ldo": "LDO", "smps": "Switcher", "source": "Source"}

# Smith et al. 1999 four-element defaults.
FOUR_DEFAULTS = {"r0_ohm": 0.001, "lout_h": 4e-9, "rflat_ohm": 0.030,
                 "lslew_h": 67.5e-9}


@dataclass
class VrmModel:
    kind: str = "rl"
    preset: str = "smps"
    r_ohm: float = 0.001
    l_h: float = 20e-9
    bandwidth_hz: float = 100e3
    assumed: bool = True
    advanced: bool = False
    phases: int = 1
    r0_ohm: float = FOUR_DEFAULTS["r0_ohm"]
    lout_h: float = FOUR_DEFAULTS["lout_h"]
    rflat_ohm: float = FOUR_DEFAULTS["rflat_ohm"]
    lslew_h: float = FOUR_DEFAULTS["lslew_h"]
    # Imported impedance: frequency (Hz), real, imaginary (ohms).
    table_f: list[float] = field(default_factory=list)
    table_re: list[float] = field(default_factory=list)
    table_im: list[float] = field(default_factory=list)
    table_name: str = ""
    includes_output_caps: bool = False
    output_caps: list[str] = field(default_factory=list)
    label: str = ""          # directive label of the regulator / source

    @classmethod
    def from_preset(cls, preset: str, label: str = "") -> VrmModel:
        r, l, bw = PRESETS.get(preset, PRESETS["smps"])
        return cls(kind="rl", preset=preset, r_ohm=r, l_h=l,
                   bandwidth_hz=bw, assumed=True, label=label)

    @property
    def is_open(self) -> bool:
        return self.kind == "open"

    def describe(self) -> str:
        p = max(int(self.phases), 1)
        if self.kind == "open":
            return "Open loop (VRM left out)"
        if self.kind == "rl":
            txt = (f"R-L {self.r_ohm * 1e3:.3g} mΩ, {self.l_h * 1e9:.3g} nH")
        elif self.kind == "four":
            txt = (f"Four-element R0 {self.r0_ohm * 1e3:.3g} mΩ, "
                   f"Lout {self.lout_h * 1e9:.3g} nH, "
                   f"Rflat {self.rflat_ohm * 1e3:.3g} mΩ, "
                   f"Lslew {self.lslew_h * 1e9:.3g} nH")
        else:
            txt = f"Imported {self.table_name or 'impedance'}"
        if p > 1 and self.kind in ("rl", "four"):
            txt += f", ÷{p} phases"
        if self.assumed:
            txt += f" - assumed {PRESET_LABELS.get(self.preset, '')} preset"
        return txt

    def impedance(self, omega: np.ndarray) -> np.ndarray | None:
        """Output impedance, or ``None`` for open loop."""
        w = np.asarray(omega, dtype=np.float64)
        p = float(max(int(self.phases), 1))
        if self.kind == "open":
            return None
        if self.kind == "rl":
            return (self.r_ohm + 1j * w * self.l_h) / p
        if self.kind == "four":
            jwl = 1j * w * self.lslew_h
            par = (self.rflat_ohm * jwl) / (self.rflat_ohm + jwl)
            return (self.r0_ohm + 1j * w * self.lout_h + par) / p
        if self.kind == "table" and len(self.table_f) >= 2:
            from fypa.acpdn.network import table_impedance
            z = (np.asarray(self.table_re, dtype=np.float64)
                 + 1j * np.asarray(self.table_im, dtype=np.float64))
            return table_impedance(self.table_f, z, w)
        return (self.r_ohm + 1j * w * self.l_h) / p

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in (
            "kind", "preset", "r_ohm", "l_h", "bandwidth_hz", "assumed",
            "advanced", "phases", "r0_ohm", "lout_h", "rflat_ohm", "lslew_h",
            "table_f", "table_re", "table_im", "table_name",
            "includes_output_caps", "output_caps", "label")}

    @classmethod
    def from_dict(cls, d: dict | None) -> VrmModel:
        m = cls()
        if not d:
            return m
        for k, v in d.items():
            if not hasattr(m, k):
                continue
            try:
                cur = getattr(m, k)
                if isinstance(cur, bool):
                    setattr(m, k, bool(v))
                elif isinstance(cur, int):
                    setattr(m, k, int(v))
                elif isinstance(cur, float):
                    setattr(m, k, float(v))
                elif isinstance(cur, list):
                    setattr(m, k, list(v or []))
                else:
                    setattr(m, k, v)
            except (TypeError, ValueError):
                continue
        if m.kind not in KINDS:
            m.kind = "rl"
        return m


def preset_for_directive(d: dict | None) -> str:
    if d is None:
        return "smps"
    if d.get("role") == "SOURCE":
        return "source"
    rt = str(d.get("regulator_type") or "").upper()
    return "ldo" if rt == "LDO" else "smps"


def rl_from_step(v_droop: float, t_response_s: float, i_step: float,
                 v_settled: float | None = None) -> tuple[float, float]:
    """R-L from a datasheet load-step plot: ``L = V_droop · t / I`` (the
    loop's slew) and ``R`` from the settled droop (0 when none is given)."""
    if i_step <= 0:
        raise ValueError("load step must be positive")
    l_h = v_droop * t_response_s / i_step
    r = (v_settled or 0.0) / i_step
    return r, l_h


def parse_impedance_text(text: str) -> tuple[list[float], list[float],
                                              list[float]]:
    """Read an output-impedance table.

    Accepts a 1-port Touchstone file (``# Hz Z RI|MA|DB R n`` or S parameters
    converted with the reference resistance), or CSV / whitespace columns of
    ``frequency, real, imag`` or ``frequency, |Z|, phase_deg`` (the latter
    when a header line names magnitude/phase).
    """
    freqs: list[float] = []
    re_: list[float] = []
    im_: list[float] = []
    unit = 1.0
    fmt = "RI"
    param = "Z"
    rref = 50.0
    touchstone = False
    normalised = True        # Touchstone 1.0: Z and Y data are per R
    magphase = False
    for raw in text.splitlines():
        line = raw.split("!", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            # Touchstone 2.0 keywords. Version 2 stores Z and Y in ohms and
            # siemens rather than normalised to the reference resistance.
            if line.lower().startswith("[version]") and                     not line.split("]", 1)[1].strip().startswith("1"):
                normalised = False
            continue
        if line.startswith("#"):
            touchstone = True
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
                    try:
                        rref = float(toks[i + 1])
                    except ValueError:
                        pass
            continue
        low = line.lower()
        if not touchstone and any(c.isalpha() for c in low.replace("e", "")):
            # A header row.
            if "mag" in low or "phase" in low or "|z|" in low:
                magphase = True
            continue
        parts = [p for p in line.replace(",", " ").replace(";", " ").split()
                 if p]
        if len(parts) < 3:
            continue
        try:
            f, a, b = (float(parts[0]), float(parts[1]), float(parts[2]))
        except ValueError:
            continue
        if touchstone:
            f *= unit
            if fmt == "RI":
                v = complex(a, b)
            elif fmt == "MA":
                v = a * complex(math.cos(math.radians(b)),
                                math.sin(math.radians(b)))
            else:
                mag = 10 ** (a / 20.0)
                v = mag * complex(math.cos(math.radians(b)),
                                  math.sin(math.radians(b)))
            if param == "S":
                z = rref * (1 + v) / (1 - v) if v != 1 else complex(1e12, 0)
            elif param == "Y":
                scale = rref if normalised else 1.0
                z = scale / v if v != 0 else complex(1e12, 0)
            else:
                z = v * (rref if normalised else 1.0)
            freqs.append(f)
            re_.append(z.real)
            im_.append(z.imag)
        else:
            if magphase:
                z = a * complex(math.cos(math.radians(b)),
                                math.sin(math.radians(b)))
            else:
                z = complex(a, b)
            freqs.append(f)
            re_.append(z.real)
            im_.append(z.imag)
    if len(freqs) < 2:
        raise ValueError("no impedance points found - expected frequency, "
                         "real, imaginary columns or a 1-port Touchstone file")
    return freqs, re_, im_
