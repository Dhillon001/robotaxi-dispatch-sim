import pytest

from sim.engine import Sim, Config, compare


def test_runs_and_serves():
    m = Sim(Config(seed=3)).run(1800).metrics()
    assert m["served"] > 0
    assert 0 <= m["utilization"] <= 1


def test_deterministic():
    a = Sim(Config(seed=5)).run(900).metrics()
    b = Sim(Config(seed=5)).run(900).metrics()
    assert a == b


def test_failures_requeue_riders():
    s = Sim(Config(seed=2, weibull_scale_km=3.0)).run(1800)
    assert s.metrics()["failures"] > 0


def test_all_policies_run():
    for d in ("nearest", "batch", "predictive"):
        for mt in ("reactive", "predictive"):
            Sim(Config(dispatch=d, maintenance=mt, n_vehicles=10)).run(600)


def test_battery_drains_and_cars_charge():
    s = Sim(Config(seed=4, n_vehicles=12, start_soc_min=20.0, battery_range_km=40.0)).run(3 * 3600)
    m = s.metrics()
    assert m["charge_sessions"] > 0
    assert m["plugs_total"] > 0 and m["avg_soc"] > 0
    assert all(0 <= v.soc <= 100 for v in s.vehicles)


def test_low_battery_car_heads_to_charger():
    s = Sim(Config(seed=1, n_vehicles=6, demand_per_min=0.1))
    v = s.vehicles[0]
    v.soc = 10.0
    s.run(30)
    assert v.state in ("to_charger", "charging")
    s.run(1800)
    assert v.soc > 10.0


def test_snapshot_has_stations_and_soc():
    snap = Sim(Config(n_vehicles=10)).snapshot()
    assert snap["stations"] and "soc" in snap["vehicles"][0]
    assert snap["metrics"]["plugs_total"] >= 2


def test_snapshot_reports_route_eta_and_distance():
    s = Sim(Config(seed=2, n_vehicles=10, demand_per_min=3.0)).run(600)
    moving = [v for v in s.snapshot()["vehicles"] if v["route"]]
    assert moving
    assert all(v["eta_s"] > 0 and v["dist_m"] > 0 for v in moving)


def test_recent_demand_is_tracked_per_neighborhood():
    s = Sim(Config(seed=2, n_vehicles=10)).run(600)
    assert len(set(s.zone_of.values())) > 3
    assert sum(s.zone_demand.values()) > 0
    # roughly: decayed count never exceeds raw number of requests so far
    assert sum(s.zone_demand.values()) <= s.next_req


def test_zone_coverage_counts_free_cars_and_gaps_balance():
    s = Sim(Config(seed=3, n_vehicles=12)).run(300)
    cover = s.zone_coverage()
    free = [v for v in s.vehicles if v.state in ("idle", "reposition") and v.request is None]
    assert sum(cover.values()) == len(free)
    # gaps are fair share minus actual, so they sum to ~0
    assert abs(sum(s.zone_gaps().values())) < 1e-6


def _count_reposition_steps(cfg, seconds=3600):
    s = Sim(cfg)
    seen, peak = 0, 0
    while s.t < seconds:
        s.step()
        n = sum(1 for v in s.vehicles if v.state == "reposition")
        seen += n > 0
        peak = max(peak, n)
    return s, seen, peak


def test_predictive_dispatch_really_repositions_cars():
    s, seen, _ = _count_reposition_steps(Config(dispatch="predictive", seed=1, demand_per_min=1.5))
    assert seen > 0
    # batch never repositions
    _, seen_batch, _ = _count_reposition_steps(Config(dispatch="batch", seed=1, demand_per_min=1.5))
    assert seen_batch == 0


def test_reposition_respects_fleet_cap():
    cfg = Config(dispatch="predictive", seed=2, demand_per_min=1.5, reposition_max_frac=0.1)
    _, _, peak = _count_reposition_steps(cfg)
    assert peak <= max(1, int(0.1 * cfg.n_vehicles))


def test_predictive_results_differ_from_batch_and_are_deterministic():
    run = lambda d: Sim(Config(dispatch=d, seed=4, demand_per_min=1.5)).run(3600).metrics()
    assert run("predictive") == run("predictive")
    assert run("predictive") != run("batch")


def test_metrics_series_has_one_sample_per_simulated_minute():
    s = Sim(Config(seed=1, n_vehicles=10)).run(600)
    assert len(s.series) == 10
    assert [p["t"] for p in s.series] == [60.0 * i for i in range(1, 11)]
    keys = {"t", "avg_wait_s", "riders_waiting", "active_cars", "avg_battery", "charging"}
    assert all(set(p) == keys for p in s.series)
    assert all(0 <= p["avg_battery"] <= 100 and 0 <= p["active_cars"] <= 10 for p in s.series)
    assert Sim(Config(seed=1, n_vehicles=10)).run(600).series == s.series


def test_add_station_snaps_to_the_nearest_road_node():
    s = Sim(Config(seed=1, n_vehicles=10))
    taken = {st.node for st in s.stations}
    node = next(n for n in s.nodes if n not in taken)
    lat, lon = s.g.nodes[node]["lat"], s.g.nodes[node]["lon"]
    before = len(s.stations)
    st = s.add_station(lat + 0.0001, lon - 0.0001)  # a slightly sloppy click
    assert st.node == node and len(s.stations) == before + 1
    assert st.plugs == s.stations[0].plugs and len({x.id for x in s.stations}) == len(s.stations)
    with pytest.raises(ValueError):
        s.add_station(lat, lon)


def test_remove_station_reroutes_cars_heading_there():
    s = Sim(Config(seed=1, n_vehicles=6, demand_per_min=0.1, start_soc_min=90.0))
    v = s.vehicles[0]
    v.soc = 20.0
    s.step()
    assert v.state == "to_charger"
    closed = v.station
    s.remove_station(closed)
    assert closed not in [st.id for st in s.stations]
    assert v.state in ("to_charger", "charging") and v.station != closed
    s.run(1800)
    assert v.soc > 20.0


def test_remove_station_frees_cars_parked_there():
    s = Sim(Config(seed=1, n_vehicles=6, demand_per_min=0.0, n_stations=2, plugs_per_station=1))
    old, other = s.stations
    low, waiting, topped = s.vehicles[:3]
    for v, soc in ((topped, 80.0), (low, 10.0), (waiting, 10.0)):
        v.node, v.soc, v.station, v.state = old.node, soc, old.id, "to_charger"
        s._arrive(v)
    s.remove_station(old.id)
    assert topped.state == "idle" and topped.station is None and not topped.plugged
    assert all(v.station == other.id and v.state in ("to_charger", "charging") for v in (low, waiting))
    s.run(3 * 3600)  # nobody is left pointing at the closed charger
    s.snapshot()
    assert low.soc > 10.0 and waiting.soc > 10.0


def test_station_ids_stay_unique_and_the_last_one_stays():
    s = Sim(Config(seed=1, n_vehicles=10))
    s.remove_station(s.stations[0].id)
    taken = {st.node for st in s.stations}
    node = next(n for n in s.nodes if n not in taken)
    new = s.add_station(s.g.nodes[node]["lat"], s.g.nodes[node]["lon"])
    assert len({st.id for st in s.stations}) == len(s.stations) and s.station(new.id) is new
    with pytest.raises(KeyError):
        s.remove_station(999)
    while len(s.stations) > 1:
        s.remove_station(s.stations[0].id)
    with pytest.raises(ValueError):
        s.remove_station(s.stations[0].id)


def test_cars_route_to_a_newly_added_station():
    s = Sim(Config(seed=1, n_vehicles=6, demand_per_min=0.0, start_soc_min=90.0))
    v = s.vehicles[0]
    used = {st.node for st in s.stations}
    node = max((n for n in s.nodes if n not in used),  # a corner far from every existing charger
               key=lambda n: min(s.city.straight_m(n, u) for u in used))
    new = s.add_station(s.g.nodes[node]["lat"], s.g.nodes[node]["lon"])
    v.node = next(iter(s.g.neighbors(node)))  # one block from the new charger
    v.soc = 20.0
    s.step()
    assert v.station == new.id and (v.route or [v.node])[-1] == node
    s.run(600)
    assert v.state == "charging" and v.plugged and v.node == node and v.id in new.occupied


def test_existing_chargers_are_kept_when_one_more_is_placed():
    s = Sim(Config(seed=1, n_vehicles=10))
    nodes = tuple(s.nodes[i] for i in (5, 60))
    assert [st.node for st in Sim(Config(station_nodes=nodes)).stations] == list(nodes)
    more = [st.node for st in Sim(Config(station_nodes=nodes, n_stations=3)).stations]
    assert more[:2] == list(nodes) and more[2] not in nodes


def test_node_demand_counts_recent_requests_and_fades():
    s = Sim(Config(seed=1, demand_per_min=6.0)).run(600)
    weights = s.node_demand()
    asked = s.next_req  # everything so far is inside the 15-minute window
    assert weights and set(weights) <= set(s.nodes)
    assert 0 < sum(weights.values()) < asked
    s.cfg.demand_per_min = 0.0  # no more riders: the old ones fade out
    s.run(150)
    later = s.node_demand()
    assert set(later) <= set(weights) and all(later[n] < weights[n] for n in later)
    s.run(900)
    assert s.node_demand() == {} and not s._recent_requests


def test_node_demand_weight_is_linear_in_age():
    s = Sim(Config(demand_per_min=0.0))
    a, b = s.nodes[0], s.nodes[1]
    s._recent_requests.extend([(0.0, a), (450.0, a), (450.0, b)])
    s.t = 450.0
    assert s.node_demand() == {a: 1.5, b: 1.0}
    s.t = 900.0  # the first request is now 15 minutes old
    assert s.node_demand() == {a: 0.5, b: 0.5}


def test_snapshot_lists_demand_heaviest_first_and_capped(monkeypatch):
    monkeypatch.setattr("sim.engine.DEMAND_MAX_POINTS", 2)
    s = Sim(Config(demand_per_min=0.0))
    assert s.snapshot()["demand"] == []
    a, b, c = s.nodes[:3]
    s._recent_requests.extend([(0.0, a), (0.0, b), (0.0, c), (0.0, c), (0.0, b), (0.0, c)])
    want = [[round(s.g.nodes[n]["lon"], 6), round(s.g.nodes[n]["lat"], 6), w] for n, w in ((c, 3.0), (b, 2.0))]
    assert s.snapshot()["demand"] == want  # the quietest node is dropped


def _surge_at(sim, node, **kw):
    a = sim.g.nodes[node]
    return sim.add_surge(a["lat"], a["lon"], **kw)


def _riders_seen(sim, steps):
    """Every request that shows up while stepping, by id."""
    seen = {}
    for _ in range(steps):
        sim.step()
        busy = [v.request for v in sim.vehicles if v.request]
        seen.update({r.id: r for r in sim.pending + sim.done + busy})
    return seen.values()


def test_surge_adds_riders_around_one_place_then_stops():
    s = Sim(Config(seed=6, demand_per_min=0.0001))
    surge = _surge_at(s, s.depot, size=12, minutes=5)
    riders = [r for r in _riders_seen(s, 300) if r.surge == surge.id]  # 10 simulated minutes
    assert 30 < len(riders) < 100  # about 12 a minute for 5 minutes
    assert all(s.city.straight_m(surge.node, r.origin) <= 250 and r.t < 300 for r in riders)
    assert s.surges == []


def test_surge_leaves_the_regular_riders_unchanged():
    def regular(with_surge):
        s = Sim(Config(seed=6, separate_demand=True))
        if with_surge:
            _surge_at(s, s.depot, size=10, minutes=10)
        return sorted((r.t, r.origin, r.dest) for r in _riders_seen(s, 450) if r.surge is None)

    plain = regular(False)
    assert plain and regular(True) == plain


def test_surge_rejects_a_zero_size_or_duration():
    s = Sim(Config())
    for kw in ({"size": 0}, {"minutes": 0}):
        with pytest.raises(ValueError):
            s.add_surge(37.7749, -122.4194, **kw)


def test_surge_is_logged_and_listed_while_it_lasts():
    s = Sim(Config(seed=1, n_vehicles=5))
    _surge_at(s, s.depot, size=6, minutes=2)
    assert s.events[-1] == "t=0 event 1 started: +6 riders/min for 2 min"
    listed = s.run(60).snapshot()["surges"]
    assert [(e["id"], e["ends_in_s"]) for e in listed] == [(0, 60)]
    s.run(120)
    assert s.snapshot()["surges"] == []
    assert [e for e in s.events if "event 1 ended" in e] == ["t=120 event 1 ended"]
