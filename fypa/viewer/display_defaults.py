"""Display defaults the launcher's Settings tab shares with the viewer, apart
from :mod:`fypa.viewer.display` so that reading them loads no numpy or
matplotlib."""

# Per-via segment current that earns a warning highlight in the Vias tab.
# 1 A through a single 0.6 mm plated through-hole on 1 oz copper is roughly
# where IPC-2152 derating starts to bite (~30°C rise depending on plating
# thickness). Tune to taste.
_VIA_CURRENT_WARN_A: float = 1.0


# Percentile used to clip outliers in the default display range. P99 means
# the worst 1% of vertices are above the auto-clamp top. Most FEM spikes
# affect << 1% of vertices, so this gives a useful default scale on the
# rest of the board.
_DISPLAY_PERCENTILE_HIGH: float = 99.0

