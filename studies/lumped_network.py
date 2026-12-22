"""FYPA's lumped impedance against an independent circuit program.

The lumped level puts every capacitor, the regulator and the plane
capacitance in parallel. The intended outside reference was the Altera
(formerly Intel) PDN Tool, a spreadsheet. **Its own output is not used
here**: using it accepts its licence, which is the user's decision, so it was
not opened (docs/validation.md). What its public user guide shows
is the circuit it solves (Figure 1-1): the regulator as R + L; each
capacitor as R + L + C with a mounting inductance in series; the plane pair
as R + C; all in parallel; and one R + L from there to the device.

This study builds that circuit in scikit-rf, an established open-source
microwave network library, by cascading its own resistor, inductor and
capacitor elements as scattering parameters, and compares the impedance with
FYPA's. It checks the network arithmetic, not the values: both are given the
same made-up parts.

* **lumped**: that circuit, through the function behind the Impedance tab
  (:func:`fypa.acpdn.rail.analyse`, level Lumped).
* **ladder**: capacitors, the regulator and a ferrite bead at four nodes in
  a row, for the N-port reduction the quasi-static and plane levels use
  (:func:`fypa.acpdn.network.reduce_to_probes`).

scikit-rf is not needed to run the tests. Its answers are stored in
``studies/lumped_reference.json``:

    python studies/lumped_network.py               # FYPA against the stored answers
    python studies/lumped_network.py --run-skrf    # solve again and store
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402

REFERENCE = Path(__file__).with_name("lumped_reference.json")
FREQS_HZ = np.logspace(3, 9, 241)

# (name, count, C in F, ESR in ohm, ESL in H, mounting in H). Made-up parts.
CAPS = (
    ("bulk", 2, 330e-6, 9e-3, 1.8e-9, 1.2e-9),
    ("c1210", 3, 47e-6, 3.1e-3, 0.95e-9, 0.8e-9),
    ("c0805", 6, 10e-6, 4.4e-3, 0.62e-9, 0.7e-9),
    ("c0402", 14, 1e-6, 9.5e-3, 0.37e-9, 0.55e-9),
    ("c0201", 20, 100e-9, 26e-3, 0.28e-9, 0.45e-9),
    ("cog", 5, 1e-9, 140e-3, 0.41e-9, 0.6e-9),
)
VRM_R, VRM_L = 1.3e-3, 14e-9
PLANE_C = 6.2e-9
DEVICE_L = 0.045e-9
PACKAGE_L, PACKAGE_C = 0.02e-9, 30e-9
# The ladder: node capacitance, then R and L to the next node.
NODE_C = 1.5e-9
LINKS = ((0.35e-3, 0.11e-9), (0.5e-3, 0.23e-9))
BEAD = {"r": 12e-3, "l": 0.4e-6, "rac": 90.0, "c": 1.1e-12}
LADDER_CAPS = (("c0201", "c0402"), ("c0805", "cog"), ("bulk",))


# ---------------------------------------------------------------- scikit-rf

def skrf_impedances() -> dict[str, np.ndarray]:
    """Input impedances from scikit-rf's own elements, cascaded."""
    import skrf  # ty: ignore[unresolved-import]
    from skrf.media import DefinedGammaZ0  # ty: ignore[unresolved-import]
    med = DefinedGammaZ0(skrf.Frequency.from_f(FREQS_HZ, unit="hz"), z0=0.1)

    def chain(*parts):
        out = parts[0]
        for p in parts[1:]:
            out = out ** p
        return out

    def cap(name: str):
        _, count, c, esr, esl, mount = next(p for p in CAPS if p[0] == name)
        branch = chain(med.resistor(esr), med.inductor(esl),
                       med.inductor(mount), med.capacitor(c), med.short())
        return count, branch

    def attach(load, branch, count: int = 1):
        for _ in range(count):
            load = med.shunt(branch) ** load
        return load

    vrm = chain(med.resistor(VRM_R), med.inductor(VRM_L), med.short())

    def z(net) -> np.ndarray:
        return net.z[:, 0, 0]

    # --- lumped
    node = vrm
    for name, *_ in CAPS:
        count, branch = cap(name)
        node = attach(node, branch, count)
    node = med.shunt_capacitor(PLANE_C) ** node
    seen = chain(med.shunt_capacitor(PACKAGE_C), med.inductor(PACKAGE_L),
                 med.inductor(DEVICE_L), node)

    # --- ladder, from the far end: regulator, bead, then three plane nodes
    load = attach(med.shunt_capacitor(NODE_C) ** med.open(), vrm)
    # The bead's three parallel branches, as a two-port in series.
    y = (1 / (2j * np.pi * FREQS_HZ * BEAD["l"]) + 1 / BEAD["rac"]
         + 2j * np.pi * FREQS_HZ * BEAD["c"])
    zs = BEAD["r"] + 1 / y
    s = np.empty((FREQS_HZ.size, 2, 2), dtype=complex)
    s[:, 0, 0] = s[:, 1, 1] = zs / (zs + 2 * 0.1)
    s[:, 0, 1] = s[:, 1, 0] = 2 * 0.1 / (zs + 2 * 0.1)
    load = skrf.Network(f=FREQS_HZ, f_unit="hz", s=s, z0=0.1) ** load
    for k in (2, 1, 0):
        for name in LADDER_CAPS[k]:
            count, branch = cap(name)
            load = attach(load, branch, count)
        load = med.shunt_capacitor(NODE_C) ** load
        if k:
            r, ind = LINKS[k - 1]
            load = chain(med.resistor(r), med.inductor(ind), load)
    return {"lumped": z(node), "lumped_with_package": z(seen),
            "ladder": z(load)}


# --------------------------------------------------------------------- FYPA

def fypa_lumped(package: bool) -> np.ndarray:
    """Through the whole of the Impedance tab's lumped analysis."""
    from fypa.acpdn.rail import CapInput, PortInput, RailInputs, analyse
    from fypa.acpdn.setup import Probe, RailAc
    from fypa.acpdn.vrm import VrmModel

    caps = [CapInput(designator=f"{name}{i}", capacitance_f=c, esl_h=esl,
                     esr_ohm=esr, l_lumped_h=mount)
            for name, count, c, esr, esl, mount in CAPS for i in range(count)]
    probe, port = Probe(name="U1", label="U1"), None
    if package:
        probe.package_l_h, probe.package_c_f = PACKAGE_L, PACKAGE_C
        port = PortInput("U1", ((0.0, 0.0),), l_via_h=DEVICE_L)
    rail = RailAc(rail="V", level="lumped")
    rail.vrm = VrmModel(kind="rl", r_ohm=VRM_R, l_h=VRM_L, assumed=False)
    rail.include_plane_c = True
    rail.sweep.f_min_hz, rail.sweep.f_max_hz = 1e3, 1e9
    rail.sweep.points_per_decade = 40
    result = analyse(RailInputs("V", 1.0, caps, [(probe, port)], None, None,
                                c_plane_f=PLANE_C), rail)
    np.testing.assert_allclose(result.freqs_hz, FREQS_HZ, rtol=1e-9)
    return result.curves[0].z


def fypa_caploop() -> np.ndarray:
    """The Capacitors tab's older lumped function."""
    from fypa.caploop.impedance import (
        CapBranch,
        RailTarget,
        VrmModel,
        rail_impedance,
    )
    return rail_impedance(
        "V", FREQS_HZ,
        [CapBranch(name, c, esr, esl, mount)
         for name, count, c, esr, esl, mount in CAPS for _ in range(count)],
        RailTarget("V", 1.0), VrmModel(VRM_R, VRM_L), PLANE_C).z_ohm


def fypa_ladder() -> np.ndarray:
    """The plane nodes as an N-port, everything else attached to it."""
    from fypa.acpdn.network import Branch, SeriesModel, reduce_to_probes
    from fypa.acpdn.vrm import VrmModel

    w = 2 * np.pi * FREQS_HZ
    y = np.zeros((w.size, 4, 4), dtype=complex)
    y[:, range(4), range(4)] = 1j * w[:, None] * NODE_C
    for k, (r, ind) in enumerate(LINKS):
        g = 1 / (r + 1j * w * ind)
        for a, b, sign in ((k, k, 1), (k + 1, k + 1, 1), (k, k + 1, -1),
                           (k + 1, k, -1)):
            y[:, a, b] += sign * g
    branches = [
        Branch(name, k, "cap", c, esr, esl + mount, count=count)
        for k, names in enumerate(LADDER_CAPS)
        for name, count, c, esr, esl, mount in CAPS if name in names]
    branches.append(Branch("bead", 2, "series", port2=3, series=SeriesModel(
        kind="bead", r_ohm=BEAD["r"], l_h=BEAD["l"], r_ac_ohm=BEAD["rac"],
        c_par_f=BEAD["c"])))
    branches.append(Branch("vrm", 3, "vrm", vrm=VrmModel(
        kind="rl", r_ohm=VRM_R, l_h=VRM_L)))
    return reduce_to_probes(np.linalg.inv(y), branches, [0], w)[:, 0, 0]


CASES = {
    "lumped": (lambda: fypa_lumped(False), "Lumped, at the planes"),
    "lumped_with_package": (lambda: fypa_lumped(True),
                            "Lumped, through the device's vias and package"),
    "ladder": (fypa_ladder, "Four nodes in a row, with a bead"),
}


def load_reference() -> dict:
    return json.loads(REFERENCE.read_text(encoding="utf-8"))


def reference_z(ref: dict, case: str) -> np.ndarray:
    z = np.asarray(ref["z_ohm"][case])
    return z[:, 0] + 1j * z[:, 1]


def main(argv: list[str]) -> int:
    if "--run-skrf" in argv:
        import skrf  # ty: ignore[unresolved-import]
        z = skrf_impedances()
        ref = {"program": f"scikit-rf {skrf.__version__}",
               "script": "studies/lumped_network.py --run-skrf",
               "circuit": "Figure 1-1 of Altera's PDN Tool User Guide "
                          "(ug_pdn.pdf, March 2009), with made-up parts. "
                          "Not output of the PDN Tool.",
               "freqs_hz": FREQS_HZ.tolist(),
               "z_ohm": {k: np.column_stack([v.real, v.imag]).tolist()
                         for k, v in z.items()}}
        REFERENCE.write_bytes(
            (json.dumps(ref, indent=1) + "\n").replace("\n", "\r\n")
            .encode("utf-8"))
    ref = load_reference()
    for case, (run, title) in CASES.items():
        z, want = run(), reference_z(ref, case)
        err = np.abs(z / want - 1)
        print(f"{title:46s} |Z| {abs(want).min() * 1e3:.3f} to "
              f"{abs(want).max() * 1e3:.1f} mOhm, worst difference "
              f"{err.max():.1e} at {FREQS_HZ[err.argmax()]:.2e} Hz")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
