"""Incremental regional simulation, with a heap and bounded telemetry.

Regions are aggregate compute pools, not individually scheduled servers. RTT is
split equally between dispatch and response. By default routing reads current
load. With load_report_interval > 0 it reads a copy refreshed every interval
seconds (delayed load reports); admission at the target always uses real state.
"""

from collections import deque
from dataclasses import dataclass, field
from heapq import heapify, heappop, heappush
from math import exp, floor, isfinite, ceil
from random import Random
from time import perf_counter

from lbsim.regional_clients import RegionalClients
from lbsim.regions import Region, validate_topology
from lbsim.policies import RoutingContext, create_policy, supports_policy


@dataclass
class Pool:
    region: Region
    online: bool = True
    # Draining: no new routing, but in-transit, queued and running work finishes.
    draining: bool = False
    running: int = 0
    flying: int = 0
    waiting: deque = field(default_factory=deque)
    completed: int = 0
    rejected: int = 0
    load: list = field(default_factory=lambda: [0.0, 0.0, 0.0])
    load_time: float = 0.0
    responses: deque = field(default_factory=lambda: deque(maxlen=2000))

    def integrate_load(self, now):
        demand = self.running + len(self.waiting)
        elapsed = now - self.load_time
        for i, seconds in enumerate((60, 300, 900)):
            self.load[i] = demand + (self.load[i] - demand) * exp(-elapsed / seconds)
        self.load_time = now


class LiveSimulation:
    def __init__(self, regions, latency_ms, *, arrival_rate=1000.0,
                 service_min=0.1, service_max=1.0, source=0,
                 policy='least_loaded', seed=42, client_latency_ms=None,
                 client_weights=None, client_migration=False, load_report_interval=0.0):
        validate_topology(regions, latency_ms)
        if (type(load_report_interval) not in (int, float) or not isfinite(load_report_interval)
                or not 0 <= load_report_interval <= 60):
            raise ValueError('Load report interval must be between 0 and 60 seconds.')
        if (type(source) is not int or not 0 <= source < len(regions)
                or not supports_policy(policy, 'regions')):
            raise ValueError('Choose a valid source region and routing policy.')
        if (not all(type(v) in (int, float) and isfinite(v) for v in (service_min, service_max))
                or not 0 < service_min <= service_max):
            raise ValueError('Service times must be positive and ordered.')
        self.regions = tuple(regions)
        self.latency_ms = tuple(tuple(row) for row in latency_ms)
        self.client_latency_ms = tuple(client_latency_ms if client_latency_ms is not None else self.latency_ms[source])
        if len(self.client_latency_ms) != len(regions) or any(type(v) not in (int, float) or not isfinite(v) or not 0 <= v <= 60000 for v in self.client_latency_ms):
            raise ValueError("Client RTT needs one finite nonnegative value per region (at most 60,000 ms).")
        self.pools = [Pool(r) for r in regions]
        # Delayed load reports: routing sees demand copied at multiples of the
        # interval. 0 keeps the original behaviour (routing reads live demand).
        self.load_report_interval = float(load_report_interval)
        self.reported_demand = [0] * len(self.pools)
        self.next_report = 0.0
        self.load_reports = 0
        self.online_regions = tuple(range(len(self.pools)))
        self.source, self.policy = source, policy
        if type(client_migration) is not bool or (client_migration and client_weights is None):
            raise ValueError('Client migration requires regional traffic weights.')
        if client_weights is not None and (
                not isinstance(client_weights, (list, tuple)) or len(client_weights) != len(regions)
                or any(type(v) not in (int, float) or not isfinite(v) or not 0 <= v <= 10000
                       for v in client_weights) or not any(client_weights)):
            raise ValueError('Set one traffic weight from 0 to 10,000 per region, with at least one positive weight.')
        self.client_migration = client_migration
        self.clients = (RegionalClients(client_weights, self.latency_ms, seed)
                        if client_weights is not None else None)
        self.routing = self._make_router(self.client_latency_ms, lambda: self.online_regions)
        self.client_routing = ([self._make_router(row, self._fallback_regions) for row in self.latency_ms]
                               if self.clients else [])
        self.service_min, self.service_max = service_min, service_max
        self.seed = seed
        self.rng = Random(seed)
        self.now = 0.0
        self.anchor, self.arrival_index = 0.0, 0
        self.next_arrival = 0.0 if arrival_rate else float('inf')
        self.arrival_end = float('inf')
        self.set_rate(arrival_rate)
        self.arrival_index = 0
        self.next_arrival = 0.0 if arrival_rate else float('inf')
        self.events = []
        self.serial = 0
        self.offered = self.completed = self.rejected = 0
        self.returning = 0
        self.response_sum = 0.0
        self.responses = deque(maxlen=2000)
        self.history = deque(maxlen=240)

    def _demand(self, index):
        pool = self.pools[index]
        return pool.running + len(pool.waiting) + pool.flying

    def _seen_demand(self, index):
        """Demand as the router knows it: live, or from the latest load report."""
        if not self.load_report_interval:
            return self._demand(index)
        return self.reported_demand[index]

    def _take_load_report(self, now):
        # Nothing changes between events, so the state before the first event at
        # or after a report time equals the state at that report time.
        self.reported_demand = [self._demand(i) for i in range(len(self.pools))]
        self.load_reports += 1
        self.next_report = (floor(now / self.load_report_interval) + 1) * self.load_report_interval

    def _fallback_regions(self):
        return tuple(i for i in self.online_regions if self._seen_demand(i) < self.regions[i].slots) or self.online_regions

    def _make_router(self, latency, eligible):
        return create_policy(self.policy, RoutingContext(
            len(self.pools), lambda i: self.pools[i].running, demand=self._seen_demand,
            capacity=lambda i: self.regions[i].slots, latency_ms=latency, eligible=eligible), 'regions')

    def _route(self):
        if not self.clients:
            region = self.routing.choose()
            return region, self.client_latency_ms[region]
        origin, region = self.clients.preferred_route()
        if region not in self.online_regions or self._seen_demand(region) >= self.regions[region].slots:
            region = self.client_routing[origin].choose()
        self.clients.routed[origin][region] += 1
        return region, self.latency_ms[origin][region]

    def set_rate(self, rate):
        if type(rate) not in (int, float) or not isfinite(rate) or not 0 <= rate <= 100000:
            raise ValueError('Traffic must be between 0 and 100,000 requests/s.')
        self.arrival_rate = float(rate)
        self.anchor, self.arrival_index = self.now, 1
        self.next_arrival = self.anchor + self.arrival_index / rate if rate else float('inf')

    def set_region_online(self, index, online):
        if type(index) is not int or not 0 <= index < len(self.pools):
            raise ValueError("Choose a region in this session.")
        pool = self.pools[index]
        if pool.online == online and not pool.draining:
            return
        pool.integrate_load(self.now)
        pool.online = online
        # Restore ends a drain; a crash supersedes it.
        pool.draining = False
        self._refresh_routable()
        if not online:
            rejected = pool.running + pool.flying + len(pool.waiting)
            pool.rejected += rejected
            self.rejected += rejected
            pool.running = pool.flying = 0
            pool.waiting.clear()
            # Responses already sent can still reach the client.
            self.events = [event for event in self.events
                           if event[4] != index or event[3] == 'response']
            heapify(self.events)
        self.sample()

    def _refresh_routable(self):
        # Routing (including client failover) only uses online regions that are not draining.
        self.online_regions = tuple(i for i, p in enumerate(self.pools) if p.online and not p.draining)

    def drain_region(self, index):
        """Stop routing new requests to a region; its accepted work still finishes.

        Requests already travelling to the region, queued there or running there
        complete normally (a graceful drain). Restore with set_region_online(index,
        True); taking it offline while draining rejects whatever is left (a crash).
        """
        if type(index) is not int or not 0 <= index < len(self.pools):
            raise ValueError("Choose a region in this session.")
        pool = self.pools[index]
        if not pool.online:
            raise ValueError("Restore the region before draining it.")
        if pool.draining:
            return
        pool.integrate_load(self.now)
        pool.draining = True
        self._refresh_routable()
        self.sample()

    def _push(self, now, kind, region, request):
        # Completions free slots before dispatch; serial makes all ties stable.
        priority = {'complete': 0, 'dispatch': 1, 'response': 2}[kind]
        self.serial += 1
        heappush(self.events, (now, priority, self.serial, kind, region, request))

    def _start(self, region, request):
        pool = self.pools[region]
        pool.running += 1
        self._push(self.now + request[1] / pool.region.compute, 'complete', region, request)

    def advance(self, target, *, max_events=20000, budget_seconds=None):
        """Advance toward target; return False when work remains for another tick."""
        if not isfinite(target) or target < self.now:
            raise ValueError('Simulation time must be finite and cannot move backwards.')
        if max_events <= 0:
            raise ValueError('Event budget must be positive.')
        deadline = perf_counter() + budget_seconds if budget_seconds is not None else None
        processed = 0
        while True:
            next_arrival = self.next_arrival if self.next_arrival < self.arrival_end else float('inf')
            next_event = self.events[0][0] if self.events else float('inf')
            next_sample = self.clients.next_sample if self.clients else float('inf')
            if min(next_arrival, next_event, next_sample) > target:
                break
            if processed >= max_events or (deadline is not None and processed % 128 == 0 and perf_counter() >= deadline):
                return False
            next_time = min(next_arrival, next_event, next_sample)
            if self.load_report_interval and next_time >= self.next_report:
                self._take_load_report(next_time)
            processed += 1
            if next_sample <= min(next_event, next_arrival):
                self.now = next_sample
                self.clients.sample(self.online_regions,
                                    [self._seen_demand(i) / p.region.slots for i, p in enumerate(self.pools)],
                                    self.client_migration)
            elif next_event <= next_arrival:
                self.now, _, _, kind, region, request = heappop(self.events)
                pool = self.pools[region]
                pool.integrate_load(self.now)
                if kind == 'dispatch':
                    pool.flying -= 1
                    if pool.running < pool.region.slots:
                        self._start(region, request)
                    elif len(pool.waiting) < pool.region.queue_limit:
                        pool.waiting.append(request)
                    else:
                        pool.rejected += 1
                        self.rejected += 1
                elif kind == 'complete':
                    pool.running -= 1
                    self.returning += 1
                    self._push(self.now + request[2] / 2000,
                               'response', region, request)
                    if pool.waiting:
                        self._start(region, pool.waiting.popleft())
                else:
                    self.returning -= 1
                    self.completed += 1
                    pool.completed += 1
                    response = self.now - request[0]
                    self.response_sum += response
                    self.responses.append(response)
                    pool.responses.append(response)
            else:
                self.now = self.next_arrival
                service = self.rng.uniform(self.service_min, self.service_max)
                self.offered += 1
                if self.online_regions:
                    region, rtt = self._route()
                    request = (self.now, service, rtt)
                    self.pools[region].flying += 1
                    self._push(self.now + rtt / 2000,
                               'dispatch', region, request)
                else:
                    self.rejected += 1
                # Integer-indexed arrivals avoid accumulated interval error
                # admitting a request just before an exclusive one-shot cutoff.
                self.arrival_index += 1
                self.next_arrival = self.anchor + self.arrival_index / self.arrival_rate
        self.now = target
        return True

    def run_once(self, duration):
        """Offer traffic in [0, duration), then drain travel, queues and compute."""
        if not isfinite(duration) or duration <= 0 or self.now != 0 or self.offered:
            raise ValueError('Start a one-shot run with a fresh engine and positive duration.')
        self.arrival_end = duration
        while self.now < duration or self.events:
            target = min(duration, self.now + 0.5) if self.now < duration else self.now + 0.5
            while not self.advance(target):
                pass
            self.sample()
        return self

    def report(self):
        rows = []
        for i, pool in enumerate(self.pools):
            pool.integrate_load(self.now)
            rows.append({'Region': pool.region.name, 'Slots': pool.region.slots,
                         'Free': pool.region.slots - pool.running, 'Running': pool.running,
                         'Queued': len(pool.waiting), 'In transit': pool.flying,
                         'CPU / slots (%)': round(100 * pool.running / pool.region.slots, 1),
                         'Compute (×)': pool.region.compute,
                         'Load 1m': round(pool.load[0], 2), 'Load 5m': round(pool.load[1], 2),
                         'Load 15m': round(pool.load[2], 2),
                         'Network RTT (ms)': self.client_latency_ms[i],
                         'Response p95 (ms)': round(self.p95(pool.responses) * 1000, 1) if pool.responses else None,
                         'Completed': pool.completed, 'Rejected': pool.rejected})
        return rows

    @staticmethod
    def p95(values):
        ordered = sorted(values)
        return ordered[ceil(len(ordered) * 0.95) - 1] if ordered else 0.0

    def sample(self):
        rows = self.report()
        if self.history and self.history[-1]['Time (s)'] == self.now:
            self.history.pop()
        self.history.append({'Time (s)': self.now,
                             'Running': sum(p.running for p in self.pools),
                             'Queued': sum(len(p.waiting) for p in self.pools),
                             'In transit': sum(p.flying for p in self.pools) + self.returning})
        return rows
