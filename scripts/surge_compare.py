"""Headless runs of each dispatch strategy through an event surge (the numbers in the README).

Grid city, 30 cars, reactive maintenance, clock starting at 21:00. At 22:00 an event adds
6 requests/min for 15 minutes, either mid-town or near the north-east corner.

    python3 scripts/surge_compare.py            # seeds 1-10
    python3 scripts/surge_compare.py 11 20      # seeds 11-20
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sim.engine import DISPATCH, Config, Sim  # noqa: E402

VENUES = {"mid-town": 0.5, "edge": 0.9}  # position along the map's south-west to north-east diagonal
START, END = 3600, 3 * 3600              # the event starts after 1 h; run long enough for every rider to finish


def run(dispatch: str, seed: int, venue: float | None) -> tuple[list, list]:
    """Riders who asked during the event or the 15 minutes after it: (event riders, everyone else)."""
    sim = Sim(Config(dispatch=dispatch, seed=seed, separate_demand=True, start_hour=21.0))
    riders = {}
    while sim.t < END:
        if sim.t == START and venue is not None:
            lats, lons = ([sim.g.nodes[n][k] for n in sim.nodes] for k in ("lat", "lon"))
            sim.add_surge(min(lats) + venue * (max(lats) - min(lats)),
                          min(lons) + venue * (max(lons) - min(lons)), size=6, minutes=15)
        sim.step()
        riders.update({r.id: r for r in sim.pending + sim.done + [v.request for v in sim.vehicles if v.request]})
    window = [r for r in riders.values() if START <= r.t < START + 1800]
    return [r for r in window if r.surge is not None], [r for r in window if r.surge is None]


def summary(groups: list) -> str:
    """Average wait of those picked up, and how many gave up, averaged over the seeds."""
    if not groups[0]:
        return f"{'-':>8} {'-':>8}"
    wait = np.mean([np.mean([r.picked_at - r.t for r in g if r.picked_at is not None]) for g in groups])
    gave_up = np.mean([sum(r.picked_at is None for r in g) for g in groups])
    return f"{wait:7.0f}s {gave_up:8.1f}"


if __name__ == "__main__":
    first, last = (int(a) for a in sys.argv[1:3]) if len(sys.argv) > 2 else (1, 10)
    print(f"seeds {first}-{last}       | event riders      | other riders")
    print("venue     dispatch   |     wait  gave up |     wait  gave up")
    for name, venue in [("no event", None), *VENUES.items()]:
        for d in DISPATCH:
            event, other = zip(*(run(d, s, venue) for s in range(first, last + 1)))
            print(f"{name:9} {d:10} | {summary(event)} | {summary(other)}")
