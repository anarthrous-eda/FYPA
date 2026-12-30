"""Attach shunt branches (capacitors, the regulator) to an N-port and read
the impedance left at the observation ports.

With ``Z`` the cavity's port matrix, ``p`` the probe ports and ``l`` the
ports carrying a branch of impedance ``Z_b``, the probes see

    Z_eff = Z_pp − Z_pl · (Z_ll + diag Z_b)⁻¹ · Z_lp

per frequency. The cavity is solved once; changing a capacitor's value,
model or presence only changes ``Z_b`` and costs a small dense solve - which
is what makes cases and capacitor effectiveness cheap (plan.md §5.2).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np


def table_impedance(freqs_hz, z_table, omega: np.ndarray) -> np.ndarray:
    """A measured / imported impedance, log-interpolated in frequency
    (magnitude and unwrapped phase).

    Outside the table each end is extended as the element it looks like
    there: the end point's resistance held, its reactance scaled as a
    capacitor's (``1/f``) where the table ends capacitive and as an
    inductor's (``f``) where it ends inductive. A capacitor file that starts
    at 100 kHz then keeps rising as ``1/ωC`` below it, and one that stops at
    1 GHz keeps its ESL above, instead of both going flat - which read the
    impedance low (optimistic) outside the measured range."""
    f = np.asarray(freqs_hz, dtype=np.float64)
    z = np.asarray(z_table, dtype=np.complex128)
    order = np.argsort(f)
    f, z = f[order], z[order]
    fq = np.maximum(np.asarray(omega, dtype=np.float64) / (2.0 * math.pi),
                    1e-6)
    lf = np.log10(np.maximum(f, 1e-6))
    lq = np.log10(fq)
    mag = 10 ** np.interp(lq, lf, np.log10(np.maximum(np.abs(z), 1e-15)))
    ph = np.interp(lq, lf, np.unwrap(np.angle(z)))
    out = mag * np.exp(1j * ph)
    for sel, f_end, z_end in ((fq < f[0], f[0], z[0]),
                              (fq > f[-1], f[-1], z[-1])):
        if not np.any(sel):
            continue
        ratio = fq[sel] / f_end
        x = z_end.imag * (ratio if z_end.imag >= 0 else 1.0 / ratio)
        out[sel] = z_end.real + 1j * x
    return out


@dataclass(frozen=True)
class Branch:
    """A shunt element at one port, or (``port2`` set) a series element
    between two ports."""
    name: str
    port: int
    kind: str                     # "cap", "vrm", "virtual", "series"
    capacitance_f: float = 0.0
    esr_ohm: float = 0.0
    l_h: float = 0.0              # everything in series: ESL + mounting
    vrm: Any = None               # VrmModel for kind "vrm"
    count: int = 1                # identical parts in parallel
    df: float = 0.0               # dielectric dissipation factor
    table_f: tuple = ()           # imported impedance (replaces C/ESR/ESL)
    table_z: tuple = ()
    port2: int = -1               # series element: the other port
    series: Any = None            # SeriesModel for kind "series"

    def impedance(self, omega: np.ndarray) -> np.ndarray | None:
        w = np.asarray(omega, dtype=np.float64)
        if self.kind == "vrm":
            z = self.vrm.impedance(w) if self.vrm is not None else None
            if z is None:
                return None
            return z + 1j * w * self.l_h
        if self.kind == "series":
            return None if self.series is None else self.series.impedance(w)
        if len(self.table_f) >= 2:
            z = table_impedance(self.table_f, self.table_z, w) \
                + 1j * w * self.l_h
            return z / max(self.count, 1)
        if self.capacitance_f <= 0:
            return None
        esr = self.esr_ohm
        if self.df > 0:
            # Dielectric loss: a real part DF/(ωC), large at low frequency.
            esr = esr + self.df / (w * self.capacitance_f)
        z = (esr + 1j * (w * self.l_h - 1.0 / (w * self.capacitance_f)))
        return z / max(self.count, 1)


def port_branch_impedance(branches: list[Branch], n_ports: int,
                          omega: np.ndarray) -> dict[int, np.ndarray]:
    """Per loaded port, the parallel combination of its shunt branches."""
    y: dict[int, np.ndarray] = {}
    for b in branches:
        if b.port2 >= 0:
            continue
        z = b.impedance(omega)
        if z is None:
            continue
        y[b.port] = y.get(b.port, 0) + 1.0 / z
    return {p: 1.0 / yy for p, yy in y.items()}


def _link_impedances(branches: list[Branch], omega: np.ndarray
                    ) -> dict[tuple[int, int], np.ndarray]:
    """Combine parallel links so a cluster of vias costs one unknown."""
    links = {}
    for b in branches:
        if b.port2 < 0 or b.port == b.port2:
            continue
        zb = b.impedance(omega)
        if zb is None:
            continue
        key = (min(b.port, b.port2), max(b.port, b.port2))
        if key in links:
            old = links[key]
            with np.errstate(divide="ignore", invalid="ignore"):
                zb = np.where((old == 0) | (zb == 0), 0., old * zb / (old + zb))
        links[key] = zb
    return links


def _admittance_matrix(shunts, links, sel) -> np.ndarray:
    """(F, n, n) admittance stamped by every branch: shunt branches on the
    diagonal, series elements as the usual two-terminal stamp."""
    nf, n_ports = shunts[sel].shape
    yb = np.zeros((nf, n_ports, n_ports), dtype=np.complex128)
    idx = np.arange(n_ports)
    yb[:, idx, idx] = shunts[sel]
    for (a, c), z in links.items():
        y = 1.0 / z[sel]
        yb[:, a, a] += y
        yb[:, c, c] += y
        yb[:, a, c] -= y
        yb[:, c, a] -= y
    return yb


def _admittance_vector(branches: list[Branch], n_ports: int,
                       omega: np.ndarray) -> np.ndarray:
    """(F, n) branch admittance at each port (0 where nothing is attached)."""
    yb = np.zeros((np.size(omega), n_ports), dtype=np.complex128)
    for p, zz in port_branch_impedance(branches, n_ports, omega).items():
        yb[:, p] = 1.0 / zz
    return yb


@dataclass
class SeriesModel:
    """AC model of a part in series in a rail (ferrite bead, sense
    resistor, inductor). ``kind``:

    * ``"rl"`` - R + jωL (a resistor or an inductor);
    * ``"bead"`` - the usual ferrite model, Rdc in series with
      (L ∥ R_ac ∥ C_par);
    * ``"table"`` - an imported impedance (Touchstone or CSV).
    """
    designator: str = ""
    kind: str = "rl"
    r_ohm: float = 0.0
    l_h: float = 1e-9
    r_ac_ohm: float = 100.0
    c_par_f: float = 1e-12
    table_f: list = field(default_factory=list)
    table_re: list = field(default_factory=list)
    table_im: list = field(default_factory=list)
    table_name: str = ""
    user: bool = False

    def impedance(self, omega: np.ndarray) -> np.ndarray:
        w = np.asarray(omega, dtype=np.float64)
        if self.kind == "table" and self.table_f and len(self.table_f) >= 2:
            z = (np.asarray(self.table_re) + 1j * np.asarray(self.table_im))
            return table_impedance(self.table_f, z, w)
        if self.kind == "bead":
            y = (1.0 / (1j * w * max(self.l_h, 1e-15))
                 + 1.0 / max(self.r_ac_ohm, 1e-9)
                 + 1j * w * self.c_par_f)
            return self.r_ohm + 1.0 / y
        return self.r_ohm + 1j * w * self.l_h

    def describe(self) -> str:
        if self.kind == "table":
            return f"imported {self.table_name or 'impedance'}"
        if self.kind == "bead":
            return (f"bead: Rdc {self.r_ohm * 1e3:.3g} mΩ, L "
                    f"{self.l_h * 1e9:.3g} nH, Rac {self.r_ac_ohm:.3g} Ω, "
                    f"C {self.c_par_f * 1e12:.3g} pF")
        return f"R {self.r_ohm * 1e3:.3g} mΩ + L {self.l_h * 1e9:.3g} nH"

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in (
            "designator", "kind", "r_ohm", "l_h", "r_ac_ohm", "c_par_f",
            "table_f", "table_re", "table_im", "table_name", "user")}

    @classmethod
    def from_dict(cls, d: dict) -> SeriesModel:
        m = cls()
        for k, v in (d or {}).items():
            if hasattr(m, k):
                setattr(m, k, v)
        if m.kind not in ("rl", "bead", "table"):
            m.kind = "rl"
        return m


def _strong_links(z, links):
    """Frequencies where a link's admittance would swamp the identity in
    I + ZY. The ratio compares its impedance with the impedance on either
    side. At 1e7 even roundoff can already cost seven decimal digits."""
    strong = np.zeros(len(z), dtype=bool)
    for (a, b), zb in links.items():
        end = np.maximum(abs(z[:, a, a]), abs(z[:, b, b]))
        strong |= end >= 1e7 * abs(zb)
    return strong


def _linked_currents(z, shunts, links, pp, sel):
    """Solve for net plane currents I and link currents J without dividing
    by tiny link impedances. B is the incidence of the links, Y the shunt
    admittance diagonal, D the link impedances and E the port excitations.

        (1 + Y Z) I + B J = E
           B.T Z I - D J = 0

    Only ill-conditioned parts of a sweep need the extra unknowns.
    """
    z = z[sel]
    n = z.shape[1]
    m = n + len(links)
    eye = np.eye(m, dtype=complex)
    a = np.zeros((len(z), m, m), dtype=complex)
    a[:, :n, :n] = eye[:n, :n] + shunts[sel, :, None] * z
    for k, ((left, right), zb) in enumerate(links.items(), n):
        a[:, left, k] = 1.
        a[:, right, k] = -1.
        a[:, k, :n] = z[:, left, :] - z[:, right, :]
        a[:, k, k] = -zb[sel]
    return np.linalg.solve(a, eye[:, pp])[:, :n, :]


def reduce_to_probes(z: np.ndarray, branches: list[Branch],
                     probe_ports: list[int], omega: np.ndarray,
                     chunk: int = 32, *, observe=None) -> np.ndarray:
    """(F, P, P) impedance at the probe ports with every branch attached.

    The branches load the network as shunt admittances ``Y_b``:
    ``V = Z (I_ext − Y_b V)``, so ``Z_loaded = (1 + Z·Y_b)⁻¹ Z``, of which
    only the probe columns are solved for. A branch sitting on a probe port
    is handled by the same expression. Optional observe(slice, volts)
    consumes all node voltages for these excitations, in bounded chunks."""
    f_n, n, _ = z.shape
    pp = np.asarray(probe_ports, dtype=np.int64)
    out = np.empty((f_n, pp.size, pp.size), dtype=np.complex128)
    eye = np.eye(n, dtype=np.complex128)
    links = _link_impedances(branches, omega)
    yb = _admittance_vector(branches, n, omega)
    strong = _strong_links(z, links)
    # Split at changes in conditioning so the solution is independent of
    # chunk size. Shrink batches with extra unknowns to bound peak memory.
    cuts = [0, *(np.flatnonzero(strong[:-1] != strong[1:]) + 1), f_n]
    for start, stop in zip(cuts, cuts[1:]):
        if stop == start:
            continue
        step = chunk
        if strong[start]:
            step = max(1, chunk * n**2 // (n + len(links))**2)
        for s in range(start, stop, step):
            e = min(s + step, stop)
            sel = slice(s, e)
            if strong[start]:
                x = z[sel] @ _linked_currents(z, yb, links, pp, sel)
            else:
                if links:
                    a = eye + z[sel] @ _admittance_matrix(yb, links, sel)
                else:
                    a = eye + z[sel] * yb[sel, None, :]
                x = np.linalg.solve(a, z[sel][:, :, pp])
            out[sel] = x[:, pp, :]
            if observe is not None:
                observe(sel, x)
    return out


def reduce_fixed(z: np.ndarray, fixed: list[Branch], keep: list[int],
                 omega: np.ndarray, chunk: int = 16) -> np.ndarray:
    """(F, m, m) port matrix at the ``keep`` ports with the ``fixed``
    branches (via links, series parts) already attached. Everything that
    varies - capacitors, the regulator, tolerance samples - then works on
    this small matrix: attaching a shunt branch to a kept port of the
    reduced network is the same as attaching it to the full one."""
    kk = np.asarray(keep, dtype=np.int64)
    if not fixed:
        return z[:, kk][:, :, kk].copy()
    return reduce_to_probes(z, fixed, keep, omega, chunk)


def probe_currents(z_one: np.ndarray, branches: list[Branch],
                   probe_ports: list[int] | np.ndarray, omega_one: float) -> np.ndarray:
    """Net bare-plane currents for one ampere at each probe in turn."""
    w = np.asarray([omega_one])
    pp = np.asarray(probe_ports, dtype=np.int64)
    n = z_one.shape[0]
    yb = _admittance_vector(branches, n, w)
    links = _link_impedances(branches, w)
    if _strong_links(z_one[None], links)[0]:
        return _linked_currents(z_one[None], yb, links, pp, slice(None))[0]
    y = _admittance_matrix(yb, links, slice(None))[0]
    eye = np.eye(n)
    return np.linalg.solve(eye + y @ z_one, eye[:, pp])


def branch_currents(z_one: np.ndarray, branches: list[Branch],
                    probe_port: int, omega_one: float,
                    i_probe: complex = 1.0) -> np.ndarray:
    """Net port current vector (A) at one frequency for ``i_probe`` injected
    at ``probe_port``: the injection minus what flows into every branch.
    Feeds :meth:`CavityModel.node_voltages` for maps."""
    return i_probe * probe_currents(z_one, branches, [probe_port], omega_one)[:, 0]


def series_package(z: np.ndarray, omega: np.ndarray, l_h: float,
                   c_f: float) -> np.ndarray:
    """Add an IC package (series L, then on-package / die C to the return)
    in front of a probe's impedance."""
    out = np.asarray(z, dtype=np.complex128)
    if l_h > 0:
        out = out + 1j * omega * l_h
    if c_f > 0:
        out = 1.0 / (1.0 / out + 1j * omega * c_f)
    return out


@dataclass(frozen=True)
class Peak:
    freq_hz: float
    z_ohm: float
    q: float | None
    exceeds_target: bool = False
    over_robust: bool = False          # above 1.57x the target


def find_peaks(freqs_hz: np.ndarray, z: np.ndarray,
               mask_values: np.ndarray | None = None) -> list[Peak]:
    """Anti-resonance peaks of |Z|, each with an estimated Q from the
    half-power (−3 dB) width on the log-frequency grid."""
    f = np.asarray(freqs_hz, dtype=np.float64)
    mag = np.abs(np.asarray(z))
    if mag.size < 3:
        return []
    idx = np.flatnonzero((mag[1:-1] > mag[:-2]) & (mag[1:-1] > mag[2:])) + 1
    out: list[Peak] = []
    for i in idx:
        half = mag[i] / math.sqrt(2.0)
        lo = i
        while lo > 0 and mag[lo] > half:
            lo -= 1
        hi = i
        while hi < mag.size - 1 and mag[hi] > half:
            hi += 1
        q = None
        if mag[lo] <= half and mag[hi] <= half and f[hi] > f[lo]:
            # Interpolate each half-power crossing between its two samples
            # (log-frequency), or the grid step biases Q low.
            def _cross(a: int, b: int) -> float:
                la, lb = math.log10(f[a]), math.log10(f[b])
                ma, mb = mag[a], mag[b]
                t = 0.0 if mb == ma else (half - ma) / (mb - ma)
                return 10 ** (la + t * (lb - la))
            f_lo = _cross(lo, lo + 1)
            f_hi = _cross(hi - 1, hi)
            if f_hi > f_lo:
                q = float(f[i] / (f_hi - f_lo))
        lim = None if mask_values is None else float(mask_values[i])
        exceeds = lim is not None and math.isfinite(lim) and mag[i] > lim
        robust = (lim is not None and math.isfinite(lim)
                  and mag[i] > 1.57 * lim)
        out.append(Peak(float(f[i]), float(mag[i]), q, exceeds, robust))
    return out
