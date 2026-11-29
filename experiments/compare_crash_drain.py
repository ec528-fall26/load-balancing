"""A-21: crash vs graceful drain of us-east-1 in the Demo 3 failover scenario.

Same setup as reproduce_regional_outage.py: US · balanced, clients 70/20/10,
55 requests/s, seed 42, nearest routing with client migration. At 10 s
us-east-1 is either taken offline (crash) or drained; at 20 s it is restored.
"""

import json

from lbsim.regional_engine import LiveSimulation
from lbsim.regions import PRESETS


def in_progress(pool):
    return pool.running + len(pool.waiting) + pool.flying


def run(mode):
    regions, rtt = PRESETS["US · balanced"]
    sim = LiveSimulation(
        regions, rtt, arrival_rate=55, service_min=0.1, service_max=1.0,
        seed=42, policy="nearest", client_weights=[70, 20, 10],
        client_migration=True,
    )
    sim.advance(10)
    east = sim.pools[0]
    at_switch = dict(running=east.running, queued=len(east.waiting), in_transit=east.flying)
    rejected_before, completed_before = sim.rejected, east.completed
    accepted_before = east.completed + east.rejected + in_progress(east)
    if mode == "crash":
        sim.set_region_online(0, False)
    else:
        sim.drain_region(0)
    lost_at_switch = sim.rejected - rejected_before
    empty_at = None
    for tick in range(1, 101):
        sim.advance(10 + tick / 10)
        if empty_at is None and in_progress(east) == 0:
            empty_at = round(sim.now, 1)
    new_requests = east.completed + east.rejected + in_progress(east) - accepted_before
    finished = east.completed - completed_before
    rejected_during = sim.rejected - rejected_before
    sim.set_region_online(0, True)
    sim.advance(35)
    return dict(
        us_east_1_at_switch=at_switch,
        lost_at_switch=lost_at_switch,
        us_east_1_finished_after_switch=finished,
        new_requests_routed_to_us_east_1=new_requests,
        us_east_1_empty_at_seconds=empty_at,
        rejected_10_to_20_seconds=rejected_during,
        rejected_total_at_35_seconds=sim.rejected,
        offered_at_35_seconds=sim.offered,
    )


def main():
    print(json.dumps({mode: run(mode) for mode in ("crash", "drain")}, indent=2))


if __name__ == "__main__":
    main()
