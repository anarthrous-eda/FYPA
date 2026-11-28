"""AC power-delivery-network analysis.

Where :mod:`fypa.caploop` extracts each decoupling capacitor's mounted loop
inductance, this package turns a rail's copper, capacitors and regulator into
impedance against frequency at named observation points (probes), with three
levels of model:

* **lumped** - every element in parallel (:mod:`fypa.caploop.impedance`),
  instant, no position dependence;
* **quasi-static** - the plane pair's static inductance matrix between every
  port, so the answer depends on where each part sits, valid below the first
  plane resonance;
* **plane solve** - the plane pair as a lossy 2-D cavity solved by modal
  expansion (:mod:`fypa.acpdn.cavity`), which adds plane resonances, losses
  and spatial maps.

Modules:

* :mod:`fypa.acpdn.library` - capacitor types, package detection and the
  cited default parasitics;
* :mod:`fypa.acpdn.vrm` - regulator output-impedance models;
* :mod:`fypa.acpdn.targets` - target-impedance masks and the calculator;
* :mod:`fypa.acpdn.setup` - the persisted AC setup (probes, VRM, groups,
  cases, virtual capacitors);
* :mod:`fypa.acpdn.cavity` - the plane-pair N-port solver;
* :mod:`fypa.acpdn.network` - attaching branches to an N-port and reading
  probe impedances;
* :mod:`fypa.acpdn.rail` - one rail's full AC analysis, Qt-free;
* :mod:`fypa.acpdn.exports` - CSV, Touchstone and BOM-change output;
* :mod:`fypa.acpdn.timedomain` - noise estimates from Z(f).

Nothing here imports Qt.
"""
