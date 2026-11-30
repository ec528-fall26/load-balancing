import unittest
from math import exp

from lbsim.regional_engine import LiveSimulation
from lbsim.regions import Region, PRESETS


class LiveTests(unittest.TestCase):
    def test_one_shot_excludes_cutoff_arrival_and_drains_network_and_queue(self):
        sim = LiveSimulation([Region('east', 1, 1, 1, 10)], [[200]],
                             arrival_rate=4, service_min=1, service_max=1)
        sim.run_once(1)
        self.assertEqual((sim.offered, sim.completed, sim.rejected), (4, 4, 0))
        self.assertFalse(sim.events)
        self.assertEqual(sim.returning, 0)
        self.assertGreater(sim.now, 4)
        self.check_conservation(sim)
        sim.advance(sim.now + 10)
        self.assertEqual(sim.offered, 4)

    def test_outage_rejects_unfinished_work_and_routes_only_to_healthy_regions(self):
        for policy in ('round_robin', 'nearest', 'least_loaded', 'nearest_under_load'):
            with self.subTest(policy=policy):
                regions = [Region(name, 1, 1, 1, 10) for name in ('east', 'west')]
                sim = LiveSimulation(regions, [[200, 400], [400, 200]],
                                     arrival_rate=20, service_min=1, service_max=1,
                                     policy=policy)
                sim.advance(0.35)
                east, west = sim.pools
                if policy == "nearest":
                    self.assertTrue(east.running and east.waiting and east.flying)
                lost = east.running + len(east.waiting) + east.flying
                sim.set_region_online(0, False)
                sim.set_region_online(0, False)
                self.assertEqual((east.rejected, sim.rejected), (lost, lost))
                self.assertEqual((east.running, len(east.waiting), east.flying), (0, 0, 0))
                sim.advance(0.55)
                self.assertEqual(east.rejected, lost)
                self.assertGreater(west.flying + west.running, 0)
                self.check_conservation(sim)

                sim.set_region_online(1, False)
                rejected, offered = sim.rejected, sim.offered
                sim.advance(0.75)
                self.assertGreater(sim.offered, offered)
                self.assertEqual(sim.rejected - rejected, sim.offered - offered)
                sim.set_region_online(0, True)
                sim.advance(1.05)
                self.assertGreater(east.running, 0)
                self.check_conservation(sim)

    def test_client_cohorts_fail_over_and_gradually_return_home(self):
        regions, matrix = PRESETS['US · balanced']
        sim = LiveSimulation(regions, matrix, arrival_rate=40, policy='nearest',
                             client_weights=[70, 20, 10], client_migration=True)
        sim.advance(2)
        before = sim.clients.report(40)
        self.assertEqual([row['configured_rps'] for row in before], [28, 8, 4])
        for i, row in enumerate(before):
            self.assertEqual(sum(row['routed_per_second']), row['routed_per_second'][i])

        sim.set_region_online(0, False)
        sim.advance(6)
        east = sim.clients.report(40)[0]
        self.assertEqual((east['shifted_fraction'], east['destination']), (0.6, 1))
        self.assertEqual(east['routed_per_second'][0], 0)
        self.assertGreater(east['routed_per_second'][1], 0)

        sim.set_region_online(0, True)
        sim.advance(15)
        self.assertEqual(sim.clients.report(40)[0]['shifted_fraction'], 0.6)
        sim.advance(19)
        east = sim.clients.report(40)[0]
        self.assertIsNone(east['destination'])
        self.assertGreater(east['routed_per_second'][0], 0)
        self.assertEqual(east['routed_per_second'][1:], [0, 0])
        self.assertEqual([event['shifted_fraction'] for event in sim.clients.changes],
                         [0.2, 0.4, 0.6, 0.4, 0.2, 0])
        self.check_conservation(sim)

    def test_client_failover_keeps_origin_round_trip_time(self):
        regions = [Region(name) for name in ('east', 'west')]
        sim = LiveSimulation(regions, [[5, 200], [300, 10]], arrival_rate=1,
                             service_min=1, service_max=1, client_weights=[1, 0])
        sim.set_region_online(0, False)
        sim.advance(0)
        sim.set_rate(0)
        sim.advance(1.19)
        self.assertEqual(sim.completed, 0)
        sim.advance(1.21)
        self.assertEqual(sim.completed, 1)
        self.assertAlmostEqual(sim.responses[0], 1.2)
        self.assertFalse(sim.clients.changes)
        self.check_conservation(sim)

    def test_sustained_load_shifts_clients_with_home_still_online(self):
        regions = [Region('east', 1, 1), Region('west', 10, 4)]
        sim = LiveSimulation(regions, [[0, 20], [20, 0]], arrival_rate=10,
                             service_min=30, service_max=30,
                             client_weights=[1, 0], client_migration=True)
        sim.advance(2)
        self.assertFalse(sim.clients.changes)
        sim.advance(3)
        self.assertTrue(sim.pools[0].online)
        self.assertEqual(sim.clients.changes[-1]['reason'], 'overload')
        self.assertEqual(sim.clients.report(10)[0]['destination'], 1)
        self.check_conservation(sim)

    def check_conservation(self, sim):
        active = sim.returning + sum(p.running + len(p.waiting) + p.flying for p in sim.pools)
        self.assertEqual(sim.offered, sim.completed + sim.rejected + active)
        for pool in sim.pools:
            self.assertLessEqual(pool.running, pool.region.slots)
            self.assertLessEqual(len(pool.waiting), pool.region.queue_limit)

    def test_large_arrival_windows_exclude_the_cutoff_without_accumulated_drift(self):
        for rate in (1000, 10000):
            with self.subTest(rate=rate):
                sim = LiveSimulation([Region('east', 100, 4)], [[2]],
                                     arrival_rate=rate)
                sim.run_once(100000 / rate)
                self.assertEqual(sim.offered, 100000)
                self.assertEqual(sim.offered, sim.completed + sim.rejected)
                self.check_conservation(sim)

    def test_network_both_directions_and_compute_speed(self):
        sim = LiveSimulation([Region('east', 1, 1, 2)], [[200]],
                             arrival_rate=1, service_min=2, service_max=2)
        sim.advance(0)
        self.assertEqual(sim.pools[0].flying, 1)
        sim.set_rate(0)
        sim.advance(0.1)
        self.assertEqual(sim.pools[0].running, 1)
        sim.advance(1.1)
        self.assertEqual(sim.returning, 1)
        self.assertEqual(sim.completed, 0)
        sim.advance(1.21)
        self.assertEqual(sim.completed, 1)
        self.assertAlmostEqual(sim.responses[0], 1.2)
        self.check_conservation(sim)

    def test_completion_precedes_tied_dispatch(self):
        sim = LiveSimulation([Region('east', 1, 1, 1, 0)], [[0]],
                             arrival_rate=1, service_min=1, service_max=1)
        sim.advance(2)
        self.assertEqual((sim.offered, sim.completed, sim.rejected), (3, 2, 0))
        self.check_conservation(sim)

    def test_queues_reject_and_drain_after_traffic_stops(self):
        sim = LiveSimulation([Region('east', 1, 1, 1, 1)], [[20]],
                             arrival_rate=100, service_min=1, service_max=1)
        sim.advance(0.1)
        self.assertGreater(sim.rejected, 0)
        self.check_conservation(sim)
        sim.set_rate(0)
        sim.advance(5)
        self.assertEqual(sim.offered, sim.completed + sim.rejected)
        self.assertFalse(sim.events)

    def test_chunking_preserves_seeded_results_and_budget_does_not_drop_work(self):
        regions, matrix = PRESETS['US · balanced']
        full = LiveSimulation(regions, matrix, arrival_rate=1000)
        chunked = LiveSimulation(regions, matrix, arrival_rate=1000)
        self.assertFalse(chunked.advance(5, max_events=10))
        self.assertLess(chunked.now, 5)
        while not chunked.advance(5, max_events=200):
            self.check_conservation(chunked)
        full.advance(5)
        self.assertEqual(full.offered, chunked.offered)
        self.assertEqual(full.completed, chunked.completed)
        self.assertEqual(list(full.responses), list(chunked.responses))
        self.assertEqual(full.report(), chunked.report())
        self.check_conservation(full)

    def test_rate_changes_are_relative_to_current_clock(self):
        sim = LiveSimulation([Region('east')], [[0]], arrival_rate=100)
        sim.advance(1)
        count = sim.offered
        sim.set_rate(1)
        sim.advance(1.99)
        self.assertEqual(sim.offered, count)
        sim.advance(2)
        self.assertEqual(sim.offered, count + 1)
        sim.set_rate(0)
        sim.advance(10)
        self.assertEqual(sim.offered, count + 1)
        idle = LiveSimulation([Region('empty')], [[0]], arrival_rate=0)
        idle.advance(10)
        self.assertEqual(idle.offered, 0)

    def test_load_average_and_bounded_retention(self):
        sim = LiveSimulation([Region('east', 1, 1)], [[0]], arrival_rate=1,
                             service_min=100, service_max=100)
        sim.advance(0)
        sim.set_rate(0)
        sim.advance(60)
        sim.report()
        self.assertAlmostEqual(sim.pools[0].load[0], 1 - exp(-1))
        for _ in range(300):
            sim.now += 0.1
            sim.sample()
        self.assertEqual(len(sim.history), 240)
        sim = LiveSimulation([Region('fast', 10, 4, 100)], [[0]], arrival_rate=1000,
                             service_min=.1, service_max=.1)
        sim.advance(5)
        self.assertEqual(len(sim.responses), 2000)
        self.assertEqual(len(sim.pools[0].responses), 2000)
        self.check_conservation(sim)

    def test_nearest_under_load_stays_local_then_spills_over(self):
        regions, matrix = PRESETS['US · balanced']

        def run(policy, rate):
            sim = LiveSimulation(regions, matrix, arrival_rate=rate, policy=policy, seed=42)
            sim.run_once(20)
            self.check_conservation(sim)
            return sim

        # Light traffic fits in the nearest region: identical to nearest.
        light, nearest_light = run('nearest_under_load', 40), run('nearest', 40)
        self.assertEqual([p.completed for p in light.pools], [p.completed for p in nearest_light.pools])
        self.assertEqual(light.response_sum, nearest_light.response_sum)
        self.assertEqual(light.rejected, 0)
        # Heavier traffic: nearest overloads its region; this policy spills over.
        nearest, spill, loaded = (run(p, 130) for p in ('nearest', 'nearest_under_load', 'least_loaded'))
        self.assertGreater(nearest.rejected, 0)
        self.assertEqual(spill.rejected, 0)
        # It keeps more work local and sends less to the far region than least_loaded.
        self.assertGreater(spill.pools[0].completed, loaded.pools[0].completed)
        self.assertLess(spill.pools[2].completed, loaded.pools[2].completed)
        self.assertLess(spill.response_sum / spill.completed, loaded.response_sum / loaded.completed)

    def test_nearest_policy_and_invalid_topology(self):
        sim = LiveSimulation([Region('east'), Region('west')], [[2, 80], [80, 2]],
                             source=1, policy='nearest')
        sim.advance(0.1)
        self.assertEqual(sim.pools[0].running, 0)
        self.assertGreater(sim.pools[1].running, 0)
        with self.assertRaises(ValueError):
            LiveSimulation([Region('duplicate'), Region('duplicate')], [[0, 1], [1, 0]])
        with self.assertRaises(ValueError):
            LiveSimulation([Region('east')], [[-1]])
        with self.assertRaises(ValueError):
            Region('bad', slots_per_server=0)


    def test_load_report_interval_zero_matches_live_load(self):
        regions, matrix = PRESETS['US · balanced']
        for policy in ('round_robin', 'least_loaded', 'nearest', 'nearest_under_load'):
            with self.subTest(policy=policy):
                live = LiveSimulation(regions, matrix, arrival_rate=150, policy=policy, seed=42)
                zero = LiveSimulation(regions, matrix, arrival_rate=150, policy=policy, seed=42,
                                      load_report_interval=0)
                live.run_once(5)
                zero.run_once(5)
                self.assertEqual(zero.report(), live.report())
                self.assertEqual(zero.response_sum, live.response_sum)
                self.assertEqual(zero.load_reports, 0)

    def test_delayed_load_reports_route_on_an_old_snapshot(self):
        # Two equal regions; region a is nearer. Four 1 s requests arrive in the first second.
        def run(interval):
            sim = LiveSimulation([Region('a', 1, 4, 1, 10), Region('b', 1, 4, 1, 10)],
                                 [[2, 12], [12, 2]], arrival_rate=4, service_min=1,
                                 service_max=1, policy='least_loaded', seed=1,
                                 load_report_interval=interval)
            sim.run_once(1)
            self.check_conservation(sim)
            return sim
        live, stale = run(0), run(1)
        # Live load sees each request land, so traffic alternates.
        self.assertEqual([p.completed for p in live.pools], [2, 2])
        # The t=0 report says both regions are empty, so all four pick the nearer one.
        self.assertEqual([p.completed for p in stale.pools], [4, 0])
        self.assertEqual(stale.rejected, 0)
        self.assertEqual(stale.load_reports, 2)

    def test_stale_load_reports_hurt_load_aware_policies_not_round_robin(self):
        regions, matrix = PRESETS['US · balanced']

        def run(policy, interval):
            sim = LiveSimulation(regions, matrix, arrival_rate=196, policy=policy, seed=42,
                                 load_report_interval=interval)
            sim.run_once(20)
            self.check_conservation(sim)
            return sim
        for policy in ('least_loaded', 'nearest_under_load'):
            with self.subTest(policy=policy):
                current, stale = run(policy, 0), run(policy, 2)
                self.assertEqual(current.rejected, 0)
                self.assertGreater(stale.rejected, 0.2 * stale.offered)
                self.assertGreater(stale.response_sum / stale.completed,
                                   current.response_sum / current.completed)
        # Round robin ignores load, so stale reports cannot change its decisions.
        current, stale = run('round_robin', 0), run('round_robin', 2)
        self.assertEqual(stale.report(), current.report())
        self.assertEqual(stale.response_sum, current.response_sum)

    def test_delayed_reports_do_not_depend_on_live_tick_size(self):
        regions, matrix = PRESETS['US · balanced']
        for weights, migration in ((None, False), ([70, 20, 10], True)):
            results = []
            for step, budget in ((0.05, 3), (0.5, 20000), (5, 7)):
                sim = LiveSimulation(regions, matrix, arrival_rate=196, policy='least_loaded', seed=11,
                                     client_weights=weights, client_migration=migration,
                                     load_report_interval=0.3)
                now = 0.0
                while now < 15:
                    now = min(15, round(now + step, 10))
                    while not sim.advance(now, max_events=budget):
                        pass
                results.append((sim.offered, sim.completed, sim.rejected, sim.response_sum,
                                sim.report(), sim.load_reports))
            with self.subTest(clients=weights is not None):
                self.assertEqual(results[0], results[1])
                self.assertEqual(results[0], results[2])

    def test_load_report_interval_validation(self):
        regions, matrix = PRESETS['US · balanced']
        for bad in (-1, 60.5, float('nan'), float('inf'), True, '1', None):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, 'Load report interval'):
                    LiveSimulation(regions, matrix, load_report_interval=bad)

    def test_drain_finishes_accepted_work_while_crash_rejects_it(self):
        # Demo 3 failover scenario: us-east-1 goes down at 10 s with 15 requests running.
        regions, matrix = PRESETS['US · balanced']

        def make():
            return LiveSimulation(regions, matrix, arrival_rate=55, service_min=0.1, service_max=1.0,
                                  seed=42, policy='nearest', client_weights=[70, 20, 10],
                                  client_migration=True)

        def accepted(pool):
            return pool.completed + pool.rejected + pool.running + len(pool.waiting) + pool.flying

        crash, drain = make(), make()
        for sim in (crash, drain):
            sim.advance(10)
        self.assertEqual(crash.pools[0].running, 15)
        crash.set_region_online(0, False)
        before, done, total = drain.rejected, drain.pools[0].completed, accepted(drain.pools[0])
        drain.drain_region(0)
        self.assertEqual(crash.rejected, 15)
        self.assertEqual(drain.rejected, before)
        for sim in (crash, drain):
            for step in range(1, 101):
                sim.advance(10 + step / 10)
                self.check_conservation(sim)
        east = drain.pools[0]
        # Every accepted request finished and no new request was routed to the region.
        self.assertEqual(east.completed - done, 15)
        self.assertEqual(accepted(east), total)
        self.assertEqual((east.running, len(east.waiting), east.flying), (0, 0, 0))
        self.assertTrue(east.online and east.draining)
        self.assertEqual(drain.rejected, 0)
        # Restore ends the drain and the region serves new traffic again.
        drain.set_region_online(0, True)
        self.assertFalse(east.draining)
        drain.advance(25)
        self.check_conservation(drain)
        self.assertGreater(accepted(east), total)

    def test_drain_admits_requests_already_in_transit(self):
        # One-second trip each way: requests are still travelling when the drain starts.
        sim = LiveSimulation([Region('far', 1, 10, 1, 10), Region('near', 1, 10, 1, 10)],
                             [[2000, 2000], [2000, 2000]], arrival_rate=4, service_min=0.5,
                             service_max=0.5, policy='round_robin', seed=1)
        sim.advance(0.6)
        travelling = sim.pools[0].flying
        self.assertGreater(travelling, 0)
        sim.drain_region(0)
        sim.set_rate(0)
        sim.advance(10)
        self.check_conservation(sim)
        self.assertEqual(sim.rejected, 0)
        self.assertEqual(sim.pools[0].completed, travelling)

    def test_drain_controls_and_crash_while_draining(self):
        regions, matrix = PRESETS['US · balanced']
        sim = LiveSimulation(regions, matrix, arrival_rate=150, seed=3)
        sim.advance(2)
        for bad in (-1, 3, True, '0'):
            with self.assertRaisesRegex(ValueError, 'Choose a region'):
                sim.drain_region(bad)
        sim.drain_region(1)
        sim.drain_region(1)  # idempotent
        self.assertEqual(sim.online_regions, (0, 2))
        left = sim.pools[1].running + len(sim.pools[1].waiting) + sim.pools[1].flying
        before = sim.rejected
        sim.set_region_online(1, False)  # crash during a drain rejects what is left
        self.assertEqual(sim.rejected - before, left)
        self.assertFalse(sim.pools[1].draining)
        with self.assertRaisesRegex(ValueError, 'Restore the region'):
            sim.drain_region(1)
        sim.set_region_online(1, True)
        self.assertEqual(sim.online_regions, (0, 1, 2))
        # With every region draining, new arrivals are rejected but accepted work finishes.
        for index in range(3):
            sim.drain_region(index)
        in_progress = sum(p.running + len(p.waiting) + p.flying for p in sim.pools)
        offered, rejected = sim.offered, sim.rejected
        sim.advance(4)
        self.check_conservation(sim)
        self.assertEqual(sim.rejected - rejected, sim.offered - offered)
        self.assertEqual(sum(p.running + len(p.waiting) + p.flying for p in sim.pools), 0)
        self.assertGreater(in_progress, 0)

if __name__ == '__main__':
    unittest.main()
