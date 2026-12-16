"""Discrete-time robotaxi fleet simulator with reliability coupling.

Dispatch strategies : nearest | batch | predictive
Maintenance policies: reactive | predictive
"""
from __future__ import annotations

import math
import random
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import networkx as nx
import numpy as np
from scipy.optimize import linear_sum_assignment

from .city import City, get_city

DISPATCH = ("nearest", "batch", "predictive")
MAINT = ("reactive", "predictive")

IDLE, TO_PICKUP, RIDING, REPOSITION, SERVICE, DOWN, TO_CHARGER, CHARGING = (
    "idle", "to_pickup", "riding", "reposition", "service", "down", "to_charger", "charging",
)
MAX_WAIT_S = 600.0
BATCH_EVERY_S = 10.0
PLANNED_SERVICE_S = 300.0
ZONE_M = 450.0              # side of a square "neighborhood" used by predictive repositioning
DEMAND_HALF_LIFE_S = 1200.0 # recent demand fades to half after 20 simulated minutes
GAP_MIN = 1.0               # a neighborhood counts as short/spare only beyond this many cars
DEMAND_WINDOW_S = 900.0     # per-node demand (for the heatmap) covers the last 15 simulated minutes
DEMAND_MAX_POINTS = 200     # a snapshot lists at most this many demand points, busiest first
SURGE_RADIUS_M = 250.0      # surge riders ask from the intersections this close to the event


@dataclass
class Config:
    n_vehicles: int = 30
    demand_per_min: float = 3.4
    dispatch: str = "nearest"
    maintenance: str = "reactive"
    seed: int = 1
    dt: float = 2.0
    # reliability: failure when km-since-service passes a Weibull draw
    weibull_shape: float = 2.2
    weibull_scale_km: float = 90.0
    repair_mean_s: float = 900.0
    health_noise: float = 0.08
    service_threshold: float = 0.6
    start_hour: float = 7.0
    # give riders their own random stream, so demand does not depend on the policies
    separate_demand: bool = False
    # predictive repositioning limits
    reposition_max_frac: float = 0.1   # at most this share of the fleet repositioning at once
    reposition_max_s: float = 240.0    # never send a car farther than this many seconds away
    # battery / charging
    battery_range_km: float = 90.0   # full-charge range
    charge_below: float = 30.0       # idle cars below this % go charge
    charge_to: float = 90.0          # unplug at this %
    charge_minutes: float = 45.0     # 0 -> 100% at a DC fast charger
    start_soc_min: float = 28.0      # starting battery is random in [this, 100]
    n_stations: int = 0              # 0 = auto
    plugs_per_station: int = 0       # 0 = auto
    station_nodes: tuple = ()        # road nodes that already have a charger (() = place all automatically)


@dataclass
class Vehicle:
    id: int
    node: tuple
    state: str = IDLE
    route: list = field(default_factory=list)  # remaining nodes to visit
    leg_left: float = 0.0  # seconds left on current edge
    leg_total: float = 0.0
    prev: Optional[tuple] = None
    request: Optional["Request"] = None
    km: float = 0.0  # since last service
    fail_at_km: float = 0.0
    timer: float = 0.0  # for SERVICE / DOWN
    odometer_m: float = 0.0
    revenue_m: float = 0.0
    busy_s: float = 0.0
    failures: int = 0
    planned_services: int = 0
    heading: float = 0.0  # degrees, 0 = north, clockwise
    soc: float = 100.0    # battery %
    station: Optional[int] = None
    plugged: bool = False
    charges: int = 0


@dataclass
class Station:
    id: int
    name: str
    node: tuple
    plugs: int
    occupied: list = field(default_factory=list)  # vehicle ids on a plug
    queue: list = field(default_factory=list)     # vehicle ids waiting


@dataclass
class Request:
    id: int
    t: float
    origin: tuple
    dest: tuple
    picked_at: Optional[float] = None
    done_at: Optional[float] = None
    vehicle: Optional[int] = None
    requeued: int = 0
    surge: Optional[int] = None  # id of the surge that created this request


@dataclass
class Surge:
    """Extra ride requests around one place for a limited time (a concert lets out)."""
    id: int
    node: tuple
    size: float          # extra requests per minute
    ends_at: float       # simulated seconds
    origins: list        # intersections the riders ask from


class Sim:
    def __init__(self, cfg: Config | None = None, city: City | None = None):
        self.cfg = cfg or Config()
        assert self.cfg.dispatch in DISPATCH and self.cfg.maintenance in MAINT
        self.rng = random.Random(self.cfg.seed)
        self.np = np.random.default_rng(self.cfg.seed)
        self.demand_rng, self.demand_np = self.rng, self.np
        if self.cfg.separate_demand:
            self.demand_rng = random.Random(f"demand-{self.cfg.seed}")
            self.demand_np = np.random.default_rng([self.cfg.seed, 1])
        self.city = city or get_city("grid")
        self.g = self.city.g
        self.nodes = self.city.nodes
        self.w = self.city.w
        self._w_list = [self.w[n] for n in self.nodes]
        self.depot = self.city.depot
        # surges draw from their own stream, so the regular riders stay the same with or without one
        self.surge_rng = random.Random(f"surge-{self.cfg.seed}")
        self.surge_np = np.random.default_rng([self.cfg.seed, 2])
        self.surges: list[Surge] = []
        self.next_surge = 0
        self.zone_of = self._build_zones()
        self.zone_demand: dict[int, float] = {z: 0.0 for z in set(self.zone_of.values())}
        self.t = 0.0
        self.next_req = 0
        self.pending: list[Request] = []
        self._recent_requests: deque = deque()  # (request time, origin node), oldest first
        self.done: list[Request] = []
        self.abandoned = 0
        self.charge_sessions = 0
        self.vehicles = [self._new_vehicle(i) for i in range(self.cfg.n_vehicles)]
        self.stations = self._place_stations()
        self._last_batch = -1e9
        self.events: list[str] = []
        self.series: list[dict] = []          # one metrics sample per simulated minute (for charts)
        self._minute_waits: list[float] = []  # pickup waits seen since the last sample

    # ---------------- helpers ----------------
    def _new_vehicle(self, i: int) -> Vehicle:
        v = Vehicle(id=i, node=self.rng.choice(self.nodes))
        v.fail_at_km = self._draw_failure_km()
        v.soc = self.rng.uniform(self.cfg.start_soc_min, 100.0)
        return v

    # ---------------- neighborhoods ----------------
    def _build_zones(self) -> dict:
        """Chop the map into ~450 m square neighborhoods; returns node -> zone id."""
        lat0 = min(self.g.nodes[n]["lat"] for n in self.nodes)
        lon0 = min(self.g.nodes[n]["lon"] for n in self.nodes)
        m_lat = 111_320.0
        m_lon = m_lat * math.cos(math.radians(lat0))
        cells: dict = {}
        zone_of = {}
        for n in self.nodes:
            a = self.g.nodes[n]
            key = (int((a["lat"] - lat0) * m_lat // ZONE_M), int((a["lon"] - lon0) * m_lon // ZONE_M))
            zone_of[n] = cells.setdefault(key, len(cells))
        return zone_of

    def _decay_zone_demand(self) -> None:
        f = 0.5 ** (self.cfg.dt / DEMAND_HALF_LIFE_S)
        for z in self.zone_demand:
            self.zone_demand[z] *= f

    def zone_coverage(self) -> dict:
        """Free cars per neighborhood, counted where they will be (their route's end)."""
        cover = {z: 0 for z in self.zone_demand}
        for v in self.vehicles:
            if v.state in (IDLE, REPOSITION) and v.request is None:
                cover[self.zone_of[v.route[-1] if v.route else v.node]] += 1
        return cover

    def zone_gaps(self) -> dict:
        """Fair share of free cars minus cars actually there; > 0 means under-covered."""
        cover = self.zone_coverage()
        total = sum(self.zone_demand.values())
        free = sum(cover.values())
        if total <= 0 or free == 0:
            return {z: 0.0 for z in cover}
        return {z: self.zone_demand[z] / total * free - cover[z] for z in cover}

    # ---------------- charging ----------------
    def _place_stations(self) -> list:
        cfg = self.cfg
        n = cfg.n_stations or len(cfg.station_nodes) or max(2, math.ceil(cfg.n_vehicles / 8))
        plugs = cfg.plugs_per_station or math.ceil(0.25 * cfg.n_vehicles / n) + 1
        maxw = max(self.w.values())
        chosen = list(cfg.station_nodes) or [self.depot]
        while len(chosen) < n:  # spread out, biased toward where demand is
            chosen.append(max(self.nodes, key=lambda k: min(self.city.straight_m(k, c) for c in chosen) * (0.4 + self.w[k] / maxw)))
        return [Station(i, f"Charger {chr(65 + i % 26)}", node, plugs) for i, node in enumerate(chosen)]

    def nearest_node(self, lat: float, lon: float):
        k = math.cos(math.radians(lat))  # a degree of longitude is shorter than one of latitude
        return min(self.nodes, key=lambda n: (self.g.nodes[n]["lat"] - lat) ** 2
                   + ((self.g.nodes[n]["lon"] - lon) * k) ** 2)

    def add_station(self, lat: float, lon: float) -> Station:
        """Put a new charger on the road node closest to (lat, lon)."""
        node = self.nearest_node(lat, lon)
        if any(st.node == node for st in self.stations):
            raise ValueError("There is already a charger at that intersection")
        sid = max(st.id for st in self.stations) + 1
        st = Station(sid, f"Charger {chr(65 + sid % 26)}", node, self.stations[0].plugs)
        self.stations.append(st)
        self.events.append(f"t={int(self.t)} {st.name} opened")
        return st

    def add_surge(self, lat: float, lon: float, size: float = 6.0, minutes: float = 15.0) -> Surge:
        """Add `size` extra requests per minute around (lat, lon) for the next `minutes`."""
        if not (size > 0 and minutes > 0):
            raise ValueError("Surge size and duration must be positive")
        node = self.nearest_node(lat, lon)
        origins = [n for n in self.nodes if self.city.straight_m(node, n) <= SURGE_RADIUS_M]
        surge = Surge(self.next_surge, node, size, self.t + minutes * 60.0, origins)
        self.next_surge += 1
        self.surges.append(surge)
        self.events.append(f"t={int(self.t)} event {surge.id + 1} started: +{size:g} riders/min for {minutes:g} min")
        return surge

    def station(self, sid: int) -> Station:
        for st in self.stations:  # ids stay fixed when other chargers are removed
            if st.id == sid:
                return st
        raise KeyError(sid)

    def remove_station(self, sid: int) -> None:
        """Close a charger. Cars heading to it or waiting there move to another one."""
        st = self.station(sid)
        if len(self.stations) == 1:
            raise ValueError("The last charger cannot be removed")
        self.stations.remove(st)
        self.events.append(f"t={int(self.t)} {st.name} closed")
        for v in self.vehicles:
            if v.station != sid:
                continue
            v.plugged = False
            if v.state == CHARGING and v.soc >= self.cfg.charge_below:
                v.station, v.state = None, IDLE  # enough battery to go back to work
                continue
            self._send_to_charger(v)

    def _send_to_charger(self, v: Vehicle) -> None:
        st = self._pick_station(v)
        v.station = st.id
        v.state = TO_CHARGER
        if v.node == st.node and not v.route:
            self._arrive(v)
        else:
            self._assign_route(v, st.node)

    def _pick_station(self, v: Vehicle) -> Station:
        def score(st: Station) -> float:
            backlog = max(0, len(st.occupied) + len(st.queue) - st.plugs + 1)
            return self._eta(v, st.node) + backlog * 600.0
        return min(self.stations, key=score)

    def _charge_logic(self) -> None:
        for v in self.vehicles:
            if v.state in (IDLE, REPOSITION) and v.request is None and v.soc < self.cfg.charge_below:
                self._send_to_charger(v)

    def _arrive(self, v: Vehicle) -> None:
        st = self.station(v.station)
        v.heading = 0.0
        v.state = CHARGING
        if len(st.occupied) < st.plugs:
            st.occupied.append(v.id)
            v.plugged = True
            self.events.append(f"t={int(self.t)} car {v.id} plugged in at {st.name} ({round(v.soc)}%)")
        else:
            st.queue.append(v.id)
            v.plugged = False

    def _release(self, v: Vehicle) -> None:
        st = self.station(v.station)
        st.occupied.remove(v.id)
        v.plugged, v.station, v.state = False, None, IDLE
        v.charges += 1
        self.charge_sessions += 1
        self.events.append(f"t={int(self.t)} car {v.id} finished charging ({round(v.soc)}%)")
        while st.queue and len(st.occupied) < st.plugs:
            u = self.vehicles[st.queue.pop(0)]
            st.occupied.append(u.id)
            u.plugged = True
            self.events.append(f"t={int(self.t)} car {u.id} plugged in at {st.name} ({round(u.soc)}%)")

    def _draw_failure_km(self) -> float:
        return self.cfg.weibull_scale_km * self.np.weibull(self.cfg.weibull_shape)

    def tt(self, a, b) -> float:
        return self.city.tt(a, b)

    def path(self, a, b) -> list:
        return self.city.path(a, b)

    def route_stats(self, v: Vehicle) -> tuple[float, float]:
        """(seconds, metres) left on the car's current route."""
        if not v.route:
            return 0.0, 0.0
        frac = v.leg_left / v.leg_total if v.leg_total > 0 else 1.0
        t = self._edge_time(v.node, v.route[0]) * frac
        d = self._edge_len(v.node, v.route[0]) * frac
        for a, b in zip(v.route, v.route[1:]):
            t += self._edge_time(a, b)
            d += self._edge_len(a, b)
        return t, d

    def sensor_health(self, v: Vehicle) -> float:
        """Noisy 0..1+ health estimate. >1 means 'past typical failure point'."""
        est = v.km / max(self.cfg.weibull_scale_km, 1e-6)
        return est + self.np.normal(0, self.cfg.health_noise)

    def _assign_route(self, v: Vehicle, dest) -> None:
        if v.route and v.leg_total > 0:
            # mid-edge: finish the current edge, then route onward
            nxt = v.route[0]
            v.route = [nxt] + (self.path(nxt, dest)[1:] if nxt != dest else [])
            return
        v.route = list(self.path(v.node, dest)[1:])
        v.leg_left = 0.0
        v.leg_total = 0.0

    def _edge_time(self, a, b) -> float:
        return self.g.edges[a, b]["time"]

    def _edge_len(self, a, b) -> float:
        return self.g.edges[a, b]["length"]

    def position(self, v: Vehicle) -> tuple[float, float]:
        a = self.g.nodes[v.node]
        if v.state == CHARGING and v.station is not None:  # park neatly in a grid around the charger
            st = self.station(v.station)
            idx = st.occupied.index(v.id) if v.plugged else st.plugs + st.queue.index(v.id)
            return a["lat"] + (idx // 3) * 0.00005, a["lon"] + (idx % 3 - 1) * 0.00006
        if v.route and v.leg_total > 0:
            b = self.g.nodes[v.route[0]]
            f = 1.0 - v.leg_left / v.leg_total
            return a["lat"] + (b["lat"] - a["lat"]) * f, a["lon"] + (b["lon"] - a["lon"]) * f
        return a["lat"], a["lon"]

    # ---------------- demand ----------------
    def demand_multiplier(self) -> float:
        hr = (self.cfg.start_hour + self.t / 3600.0) % 24
        # morning and evening commute peaks
        return 0.6 + 0.8 * math.exp(-((hr - 8.5) ** 2) / 1.2) + 0.7 * math.exp(-((hr - 17.5) ** 2) / 1.5)

    def _spawn_requests(self) -> None:
        self._decay_zone_demand()
        while self._recent_requests and self.t - self._recent_requests[0][0] >= DEMAND_WINDOW_S:
            self._recent_requests.popleft()
        lam = self.cfg.demand_per_min / 60.0 * self.cfg.dt * self.demand_multiplier()
        n = self.demand_np.poisson(lam)
        for _ in range(n):
            o = self.demand_rng.choices(self.nodes, weights=self._w_list)[0]
            self._add_request(o, self.demand_rng)
        self._spawn_surge_requests()

    def _spawn_surge_requests(self) -> None:
        for s in [s for s in self.surges if self.t >= s.ends_at]:
            self.surges.remove(s)
            self.events.append(f"t={int(self.t)} event {s.id + 1} ended")
        for s in self.surges:
            for _ in range(self.surge_np.poisson(s.size / 60.0 * self.cfg.dt)):
                self._add_request(self.surge_rng.choice(s.origins), self.surge_rng, s.id)

    def _add_request(self, o, rng: random.Random, surge: Optional[int] = None) -> None:
        d = rng.choices(self.nodes, weights=self._w_list)[0]
        tries = 0
        while (d == o or self.city.straight_m(o, d) < 350) and tries < 20:
            d = rng.choices(self.nodes, weights=self._w_list)[0]
            tries += 1
        if d == o:
            return
        self.pending.append(Request(self.next_req, self.t, o, d, surge=surge))
        self.next_req += 1
        self.zone_demand[self.zone_of[o]] += 1.0
        self._recent_requests.append((self.t, o))

    def node_demand(self) -> dict:
        """Recent ride requests per origin node, older ones counting less.

        A new request weighs 1.0 and fades in a straight line to 0 once it is
        DEMAND_WINDOW_S old. Nodes with no recent request are left out.
        """
        weights: dict = {}
        for t, node in self._recent_requests:
            w = 1.0 - (self.t - t) / DEMAND_WINDOW_S
            if w > 0:
                weights[node] = weights.get(node, 0.0) + w
        return weights

    # ---------------- dispatch ----------------
    def _idle_vehicles(self):
        return [v for v in self.vehicles if v.state in (IDLE, REPOSITION) and v.request is None]

    def _send_to_pickup(self, v: Vehicle, r: Request) -> None:
        v.state = TO_PICKUP
        v.request = r
        r.vehicle = v.id
        if v.node == r.origin and not v.route:
            self._begin_ride(v)
        else:
            self._assign_route(v, r.origin)

    def _begin_ride(self, v: Vehicle) -> None:
        r = v.request
        r.picked_at = self.t
        self._minute_waits.append(self.t - r.t)
        v.state = RIDING
        self._assign_route(v, r.dest)

    def _dispatch_nearest(self) -> None:
        for r in list(self.pending):
            idle = self._idle_vehicles()
            if not idle:
                return
            v = min(idle, key=lambda x: self._eta(x, r.origin))
            self.pending.remove(r)
            self._send_to_pickup(v, r)

    def _dispatch_batch(self) -> None:
        if self.t - self._last_batch < BATCH_EVERY_S:
            return
        self._last_batch = self.t
        idle = self._idle_vehicles()
        if not idle or not self.pending:
            return
        reqs = self.pending[:]
        cost = np.zeros((len(reqs), len(idle)))
        for i, r in enumerate(reqs):
            for j, v in enumerate(idle):
                # cost: pickup ETA, minus bonus for older requests (fairness)
                cost[i, j] = self._eta(v, r.origin) - 0.5 * (self.t - r.t)
        ri, vj = linear_sum_assignment(cost)
        for i, j in zip(ri, vj):
            self.pending.remove(reqs[i])
            self._send_to_pickup(idle[j], reqs[i])

    def _eta(self, v: Vehicle, node) -> float:
        # idle/repositioning vehicles: finish current edge then route
        if v.route:
            nxt = v.route[0]
            return v.leg_left + self.tt(nxt, node)
        return self.tt(v.node, node)

    def _reposition(self) -> None:
        """Predictive: send idle cars to the busiest under-covered neighborhoods.

        Looks at recent demand per neighborhood versus how many free cars are
        there. The neighborhood with the most recent demand that is short of
        cars gets the nearest idle car from a neighborhood with spare cars.
        Limits: at most `reposition_max_frac` of the fleet repositioning at
        once, and no trip longer than `reposition_max_s`, to limit deadheading.
        """
        cfg = self.cfg
        room = max(1, int(cfg.reposition_max_frac * len(self.vehicles))) - sum(
            1 for v in self.vehicles if v.state == REPOSITION)
        tried: set = set()
        while room > 0:
            idle = [v for v in self.vehicles if v.state == IDLE and not v.route and v.request is None]
            gaps = self.zone_gaps()
            short = [z for z, g in gaps.items() if g > GAP_MIN and z not in tried]
            if not idle or not short:
                return
            target_zone = max(short, key=lambda z: self.zone_demand[z])
            tried.add(target_zone)
            target = max((n for n in self.nodes if self.zone_of[n] == target_zone), key=lambda n: self.w[n])
            spare = [v for v in idle if gaps[self.zone_of[v.node]] < -GAP_MIN
                     and self.tt(v.node, target) <= cfg.reposition_max_s]
            if not spare:
                continue
            v = min(spare, key=lambda x: self.tt(x.node, target))
            v.state = REPOSITION
            self._assign_route(v, target)
            room -= 1

    # ---------------- maintenance ----------------
    def _predictive_maintenance(self) -> None:
        for v in self.vehicles:
            if v.state == IDLE and not v.route and self.sensor_health(v) >= self.cfg.service_threshold:
                v.state = SERVICE
                v.timer = PLANNED_SERVICE_S
                v.planned_services += 1
                v.km = 0.0
                v.fail_at_km = self._draw_failure_km()

    def _fail(self, v: Vehicle, reason: str = "FAILED") -> None:
        v.failures += 1
        v.station = None
        v.state = DOWN
        v.timer = max(120.0, self.np.lognormal(math.log(self.cfg.repair_mean_s), 0.4))
        r = v.request
        if r is not None:
            # stranded rider: re-queue (keeps original request time -> wait grows)
            r.vehicle = None
            r.picked_at = None
            r.requeued += 1
            self.pending.append(r)
            v.request = None
        v.route = []
        v.leg_left = v.leg_total = 0
        self.events.append(f"t={int(self.t)} car {v.id} {reason}")

    # ---------------- stepping ----------------
    def _move(self, v: Vehicle, dt: float) -> None:
        budget = dt
        while budget > 0 and v.route:
            if v.leg_total == 0:
                nxt = v.route[0]
                v.leg_total = v.leg_left = self._edge_time(v.node, nxt)
            use = min(budget, v.leg_left)
            frac = use / v.leg_total if v.leg_total else 1.0
            dist = self._edge_len(v.node, v.route[0]) * frac
            v.odometer_m += dist
            v.km += dist / 1000.0
            v.soc -= dist / 1000.0 * 100.0 / self.cfg.battery_range_km
            if v.state == RIDING:
                v.revenue_m += dist
            v.leg_left -= use
            budget -= use
            if v.leg_left <= 1e-9:
                v.node = v.route.pop(0)
                v.leg_left = v.leg_total = 0.0
            if v.soc <= 0:
                v.soc = 0.0
                self._fail(v, "ran out of charge")
                return
            if v.km >= v.fail_at_km:
                self._fail(v)
                return

    def step(self) -> None:
        cfg = self.cfg
        self._spawn_requests()

        # abandon
        keep = []
        for r in self.pending:
            if self.t - r.t > MAX_WAIT_S:
                self.abandoned += 1
            else:
                keep.append(r)
        self.pending = keep

        self._charge_logic()
        if cfg.dispatch == "nearest":
            self._dispatch_nearest()
        else:
            self._dispatch_batch()
            if cfg.dispatch == "predictive" and int(self.t) % 30 == 0:
                self._reposition()
        if cfg.maintenance == "predictive" and int(self.t) % 20 == 0:
            self._predictive_maintenance()

        rate = 100.0 / (cfg.charge_minutes * 60.0)  # % per second on a plug
        for v in self.vehicles:
            if v.state in (SERVICE, DOWN):
                v.timer -= cfg.dt
                if v.timer <= 0:
                    if v.state == DOWN:
                        v.km = 0.0
                        v.fail_at_km = self._draw_failure_km()
                        v.soc = max(v.soc, 40.0)  # tow / roadside charge
                    v.state = IDLE
                continue
            if v.state == CHARGING:
                if v.plugged:
                    v.soc = min(100.0, v.soc + rate * cfg.dt)
                    if v.soc >= cfg.charge_to:
                        self._release(v)
                continue
            if v.state in (RIDING, TO_PICKUP):
                v.busy_s += cfg.dt
            if v.route:
                self._move(v, cfg.dt)
            if v.state == DOWN:
                continue
            if not v.route:
                if v.state == TO_PICKUP:
                    self._begin_ride(v)
                elif v.state == RIDING:
                    r = v.request
                    r.done_at = self.t
                    self.done.append(r)
                    v.request = None
                    v.state = IDLE
                elif v.state == REPOSITION:
                    v.state = IDLE
                elif v.state == TO_CHARGER:
                    self._arrive(v)
        self.t += cfg.dt
        if int(self.t) % 60 == 0:
            self._record_sample()

    def _record_sample(self) -> None:
        waits, self._minute_waits = self._minute_waits, []
        self.series.append({
            "t": self.t,
            "avg_wait_s": round(sum(waits) / len(waits), 1) if waits else 0.0,  # riders picked up this minute
            "riders_waiting": len(self.pending),
            "active_cars": sum(1 for v in self.vehicles if v.state not in (DOWN, SERVICE, CHARGING, TO_CHARGER)),
            "avg_battery": round(sum(v.soc for v in self.vehicles) / len(self.vehicles), 1),
            "charging": sum(1 for v in self.vehicles if v.state == CHARGING and v.plugged),
        })

    def run(self, seconds: float) -> "Sim":
        end = self.t + seconds
        while self.t < end:
            self.step()
        return self

    # ---------------- metrics ----------------
    def metrics(self) -> dict:
        waits = [r.picked_at - r.t for r in self.done if r.picked_at is not None]
        total_m = sum(v.odometer_m for v in self.vehicles)
        rev_m = sum(v.revenue_m for v in self.vehicles)
        elapsed = max(self.t, 1.0)
        arr = np.array(waits) if waits else np.array([0.0])
        total_req = len(self.done) + self.abandoned + len(self.pending)
        return {
            "t_s": self.t,
            "requests": total_req,
            "served": len(self.done),
            "abandoned": self.abandoned,
            "pending": len(self.pending),
            "service_rate": round(len(self.done) / max(total_req - len(self.pending), 1), 3),
            "avg_wait_s": round(float(arr.mean()), 1),
            "p90_wait_s": round(float(np.percentile(arr, 90)), 1),
            "utilization": round(sum(v.busy_s for v in self.vehicles) / (elapsed * len(self.vehicles)), 3),
            "deadhead_pct": round(100 * (1 - rev_m / total_m), 1) if total_m else 0.0,
            "failures": sum(v.failures for v in self.vehicles),
            "planned_services": sum(v.planned_services for v in self.vehicles),
            "stranded_riders": sum(r.requeued for r in self.done) + sum(r.requeued for r in self.pending),
            "fleet_available": sum(1 for v in self.vehicles if v.state not in (DOWN, SERVICE, CHARGING, TO_CHARGER)),
            "charging": sum(1 for v in self.vehicles if v.state == CHARGING and v.plugged),
            "queued": sum(1 for v in self.vehicles if v.state == CHARGING and not v.plugged),
            "to_charger": sum(1 for v in self.vehicles if v.state == TO_CHARGER),
            "plugs_total": sum(st.plugs for st in self.stations),
            "avg_soc": round(sum(v.soc for v in self.vehicles) / len(self.vehicles), 1),
            "min_soc": round(min(v.soc for v in self.vehicles), 1),
            "charge_sessions": self.charge_sessions,
        }

    def station_info(self, st: Station) -> dict:
        a = self.g.nodes[st.node]
        return {"id": st.id, "name": st.name, "lat": a["lat"], "lon": a["lon"],
                "plugs": st.plugs, "in_use": len(st.occupied), "queue": len(st.queue)}

    def surge_info(self, s: Surge) -> dict:
        a = self.g.nodes[s.node]
        return {"id": s.id, "lat": a["lat"], "lon": a["lon"], "size": s.size, "ends_in_s": round(s.ends_at - self.t)}

    def demand_points(self) -> list:
        """Recent demand as [lon, lat, weight] rows for the map, heaviest first."""
        busiest = sorted(self.node_demand().items(), key=lambda kv: kv[1], reverse=True)[:DEMAND_MAX_POINTS]
        return [[round(self.g.nodes[n]["lon"], 6), round(self.g.nodes[n]["lat"], 6), round(w, 3)]
                for n, w in busiest]

    def snapshot(self) -> dict:
        vs = []
        for v in self.vehicles:
            lat, lon = self.position(v)
            if v.route:
                a, b = self.g.nodes[v.node], self.g.nodes[v.route[0]]
                dx = (b["lon"] - a["lon"]) * math.cos(math.radians(a["lat"]))
                dy = b["lat"] - a["lat"]
                if abs(dx) + abs(dy) > 1e-12:
                    v.heading = math.degrees(math.atan2(dx, dy))
            route = []
            if v.route and v.state in (TO_PICKUP, RIDING, REPOSITION, TO_CHARGER):
                route = [[round(lon, 6), round(lat, 6)]] + [
                    [round(self.g.nodes[n]["lon"], 6), round(self.g.nodes[n]["lat"], 6)] for n in v.route[:30]]
            eta_s, dist_m = self.route_stats(v)
            vs.append({
                "id": v.id, "lat": lat, "lon": lon, "state": v.state, "heading": round(v.heading, 1), "route": route,
                "health": round(min(v.km / max(v.fail_at_km, 1e-6), 1.5), 2),
                "km": round(v.km, 1),
                "soc": round(v.soc), "plugged": v.plugged, "station": v.station,
                "eta_s": round(eta_s), "dist_m": round(dist_m),
            })
        reqs = [{
            "id": r.id, "lat": self.g.nodes[r.origin]["lat"], "lon": self.g.nodes[r.origin]["lon"],
            "wait": round(self.t - r.t),
        } for r in self.pending]
        sts = [self.station_info(st) for st in self.stations]
        return {"t": self.t, "vehicles": vs, "pending": reqs, "stations": sts, "metrics": self.metrics(),
                "events": self.events[-8:], "demand": self.demand_points(),
                "surges": [self.surge_info(s) for s in self.surges]}

    def graph_geojson(self) -> dict:
        return self.city.geojson()


def compare(hours: float = 2.0, seeds=(1, 2, 3), city: City | None = None, policies=None,
            **overrides) -> list[dict]:
    """Headless comparison, averaged over seeds. `policies`: (dispatch, maintenance) pairs, default all."""
    rows = []
    for d, m in policies or [(d, m) for d in DISPATCH for m in MAINT]:
        acc = []
        for s in seeds:
            cfg = Config(dispatch=d, maintenance=m, seed=s, **overrides)
            sim = Sim(cfg, city).run(hours * 3600)
            x = sim.metrics()
            # battery averaged over the whole run, not just where it happened to end
            x["mean_soc"] = float(np.mean([p["avg_battery"] for p in sim.series] or [x["avg_soc"]]))
            acc.append(x)
        keys = ["service_rate", "avg_wait_s", "p90_wait_s", "utilization", "deadhead_pct",
                "failures", "planned_services", "stranded_riders", "abandoned", "charge_sessions", "avg_soc", "mean_soc"]
        row = {"dispatch": d, "maintenance": m}
        for k in keys:
            row[k] = round(float(np.mean([a[k] for a in acc])), 3)
        rows.append(row)
    return rows
