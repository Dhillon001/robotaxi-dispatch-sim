import csv

from fastapi.testclient import TestClient
from app.main import app, state

c = TestClient(app)


def test_flow():
    assert c.post("/api/reset?city=grid&dispatch=batch&maintenance=predictive&n_vehicles=8").json()["ok"]
    s = c.post("/api/step?seconds=120").json()
    assert len(s["vehicles"]) == 8 and "metrics" in s
    assert c.get("/api/graph").json()["features"]
    assert c.get("/").status_code == 200


def test_cities_and_bad_city():
    cfg = c.get("/api/config").json()
    assert any(x["key"] == "grid" for x in cfg["cities"]) and len(cfg["cities"]) > 3
    assert c.post("/api/reset?city=nope").status_code == 404
    r = c.post("/api/reset?city=grid").json()
    assert r["city"]["nodes"] > 50


def test_history_returns_one_sample_per_simulated_minute():
    c.post("/api/reset?city=grid&n_vehicles=8")
    assert c.get("/api/history").json() == {"series": []}
    c.post("/api/step?seconds=180")
    series = c.get("/api/history").json()["series"]
    assert [p["t"] for p in series] == [60, 120, 180]
    assert {"avg_wait_s", "riders_waiting", "active_cars", "avg_battery", "charging"} <= set(series[0])


def test_export_csv_has_series_and_final_metrics():
    c.post("/api/reset?city=grid&n_vehicles=8")
    c.post("/api/step?seconds=180")
    r = c.get("/api/export.csv")
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    series, final = r.text.replace("\r\n", "\n").split("\n\n")
    rows = list(csv.DictReader(series.splitlines()))
    history = c.get("/api/history").json()["series"]
    assert [{k: float(v) for k, v in row.items()} for row in rows] == history
    metrics = dict(list(csv.reader(final.splitlines()))[1:])
    assert float(metrics["t_s"]) == 180 and "served" in metrics


def test_race_with_identical_settings_gives_identical_results():
    r = c.post("/api/race/start?city=grid&n_vehicles=8&dispatch_a=batch&dispatch_b=batch"
               "&maintenance_a=predictive&maintenance_b=predictive&seed=7").json()
    assert r["a"] == r["b"]
    a, b = state["sim"], state["sim_b"]
    assert a is not b
    a.run(1800)
    b.run(1800)
    assert a.metrics() == b.metrics() and a.snapshot() == b.snapshot()


def test_race_strategies_get_separate_sims_with_the_same_demand():
    r = c.post("/api/race/start?city=grid&n_vehicles=8&dispatch_a=nearest&dispatch_b=batch"
               "&maintenance_b=predictive&demand_per_min=2&seed=3").json()
    assert (r["a"]["dispatch"], r["b"]["dispatch"]) == ("nearest", "batch")
    a, b = state["sim"], state["sim_b"]
    riders = ({}, {})
    for sim, seen in zip((a, b), riders):
        for _ in range(1800):  # one simulated hour, noting every rider as they appear
            sim.step()
            waiting = sim.pending + [v.request for v in sim.vehicles if v.request]
            seen.update({q.id: (q.t, q.origin, q.dest) for q in waiting})
    shared = riders[0].keys() & riders[1].keys()  # an instant pickup and dropoff could hide one
    assert a.next_req == b.next_req > 50 and len(shared) > 50
    assert all(riders[0][i] == riders[1][i] for i in shared)
    assert a.metrics() != b.metrics()


def test_race_rejects_bad_input_and_reset_ends_it():
    c.post("/api/race/start?city=grid&n_vehicles=8")
    running = state["sim"], state["sim_b"]
    assert c.post("/api/race/start?city=grid&dispatch_b=nope").status_code == 422
    assert c.post("/api/race/start?city=nope").status_code == 404
    assert (state["sim"], state["sim_b"]) == running  # a rejected request changes nothing
    c.post("/api/reset?city=grid&n_vehicles=8")
    assert state["sim_b"] is None


def test_race_step_advances_both_sims_and_reports_a_scoreboard():
    c.post("/api/race/start?city=grid&n_vehicles=8&dispatch_a=nearest&dispatch_b=batch&demand_per_min=3&seed=2")
    for _ in range(4):
        r = c.post("/api/race/step?seconds=300").json()
    assert r["a"]["t"] == r["b"]["t"] == 1200
    assert state["sim"].t == state["sim_b"].t == 1200
    board = r["scoreboard"]
    for k, snap in (("a", r["a"]), ("b", r["b"])):
        assert set(board[k]) == {"avg_wait_s", "served", "abandoned", "failures"}
        assert board[k]["served"] == snap["metrics"]["served"]
    expected = "a" if board["a"]["avg_wait_s"] < board["b"]["avg_wait_s"] else "b"
    assert board["leader"] in (expected, "tie")
    assert c.post("/api/race/step?seconds=99999").json()["b"]["t"] == 1500  # capped at 300 s per call


def test_race_step_needs_a_race():
    c.post("/api/reset?city=grid&n_vehicles=8")
    assert c.post("/api/race/step").status_code == 409


def test_add_and_remove_a_station():
    c.post("/api/reset?city=grid&n_vehicles=8")
    before = c.get("/api/state").json()["stations"]
    sim = state["sim"]
    node = next(n for n in sim.nodes if n not in {st.node for st in sim.stations})
    q = f"/api/stations?lat={sim.g.nodes[node]['lat']}&lon={sim.g.nodes[node]['lon']}"
    st = c.post(q).json()
    assert st["id"] not in [x["id"] for x in before] and st["in_use"] == 0
    assert c.get("/api/state").json()["stations"] == before + [st]
    assert c.post(q).status_code == 409  # already a charger on that corner
    assert c.delete(f"/api/stations/{st['id']}").json() == {"ok": True, "removed": st["id"]}
    assert c.get("/api/state").json()["stations"] == before


def test_station_endpoints_reject_bad_requests():
    c.post("/api/reset?city=grid&n_vehicles=8")
    assert c.post("/api/stations").status_code == 422
    assert c.post("/api/stations?lat=200&lon=0").status_code == 422
    assert c.delete("/api/stations/999").status_code == 404
    ids = [x["id"] for x in c.get("/api/state").json()["stations"]]
    codes = [c.delete(f"/api/stations/{i}").status_code for i in ids]
    assert codes == [200] * (len(ids) - 1) + [409]  # the last charger stays
    c.post("/api/race/start?city=grid&n_vehicles=8")
    assert c.post("/api/stations?lat=37.77&lon=-122.42").status_code == 409
    assert c.delete("/api/stations/0").status_code == 409
    c.post("/api/reset?city=grid&n_vehicles=8")


def test_whatif_compares_current_chargers_with_one_more():
    c.post("/api/reset?city=grid&n_vehicles=8&dispatch=batch")
    sim = state["sim"]
    r = c.get("/api/whatif?hours=0.5").json()
    assert r["chargers"] == len(sim.stations) and r["base"]["dispatch"] == r["plus"]["dispatch"] == "batch"
    assert sim.t == 0 and len(sim.stations) == r["chargers"]  # the live sim is left alone
    c.delete(f"/api/stations/{sim.stations[0].id}")
    assert c.get("/api/whatif?hours=0.5").json()["chargers"] == r["chargers"] - 1
    assert c.get("/api/whatif?hours=0").status_code == 422


def test_whatif_reports_the_change_in_wait_and_battery():
    c.post("/api/reset?city=grid&n_vehicles=20&demand_per_min=3")
    for i in [x["id"] for x in c.get("/api/state").json()["stations"]][1:]:
        c.delete(f"/api/stations/{i}")  # one crowded charger, so a second must matter
    r = c.get("/api/whatif?hours=3").json()
    base, plus, change = r["base"], r["plus"], r["change"]
    assert r["chargers"] == 1
    assert change == {k: round(plus[k] - base[k], 1) for k in ("avg_wait_s", "mean_soc", "abandoned")}
    # wait may go either way: it only counts riders who were picked up, and more of them now are
    assert change["mean_soc"] > 0 and change["abandoned"] < 0
    assert 0 < base["mean_soc"] <= 100 and base["mean_soc"] != base["avg_soc"]  # averaged over the run


def test_snapshot_includes_recent_demand():
    c.post("/api/reset?city=grid&n_vehicles=8&demand_per_min=6")
    assert c.get("/api/state").json()["demand"] == []
    rows = c.post("/api/step?seconds=300").json()["demand"]
    assert rows and c.get("/api/state").json()["demand"] == rows
    nodes = [f["geometry"]["coordinates"] for f in c.get("/api/graph").json()["features"]]
    lons, lats = zip(*(p for line in nodes for p in line))
    assert all(min(lons) - 1e-5 <= lon <= max(lons) + 1e-5 and min(lats) - 1e-5 <= lat <= max(lats) + 1e-5
               and w > 0 for lon, lat, w in rows)
    c.post("/api/reset?city=grid&n_vehicles=8")
    assert c.get("/api/state").json()["demand"] == []  # a reset clears it


def test_surge_brings_riders_to_the_chosen_spot():
    c.post("/api/reset?city=grid&n_vehicles=5&demand_per_min=0.0001")
    r = c.post("/api/surge?lat=37.7749&lon=-122.4194&size=20&minutes=5").json()
    assert r["size"] == 20 and r["ends_in_s"] == 300
    assert abs(r["lat"] - 37.7749) < 0.005 and abs(r["lon"] + 122.4194) < 0.005
    pending = c.post("/api/step?seconds=240").json()["pending"]  # 5 cars can't keep up
    assert len(pending) > 20
    assert all(abs(p["lat"] - r["lat"]) < 0.003 and abs(p["lon"] - r["lon"]) < 0.004 for p in pending)


def test_surge_rejects_bad_requests():
    c.post("/api/reset?city=grid")
    for q in ("lat=37.7749", "lat=99&lon=0", "lat=37.77&lon=-122.41&size=0",
              "lat=37.77&lon=-122.41&size=31", "lat=37.77&lon=-122.41&minutes=61"):
        assert c.post("/api/surge?" + q).status_code == 422, q
    c.post("/api/race/start?city=grid")
    assert c.post("/api/surge?lat=37.7749&lon=-122.4194").status_code == 409
    c.post("/api/reset?city=grid")
