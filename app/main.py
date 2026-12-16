from __future__ import annotations

import csv
import io
import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from sim.city import CITIES, get_city
from sim.engine import DISPATCH, MAINT, Config, Sim, compare

STATIC = Path(__file__).parent / "static"
DEFAULT_CITY = "san_francisco"
app = FastAPI(title="Robotaxi Dispatch Simulator")
state: dict = {"sim": Sim(Config()), "sim_b": None}  # sim_b is only set during a race
sim_lock = threading.Lock()  # requests run in parallel threads; chargers must not change mid-step


def load_city(city: str):
    try:
        return get_city(city)  # first use of a real city downloads OSM roads (cached afterwards)
    except KeyError:
        raise HTTPException(404, f"Unknown city '{city}'")
    except Exception as e:
        raise HTTPException(502, f"Could not load roads for '{city}': {e}. Real cities need internet on first load.")


@app.get("/api/config")
def get_config():
    return {"dispatch": DISPATCH, "maintenance": MAINT, "current": state["sim"].cfg.__dict__,
            "cities": [{"key": k, "label": v["label"]} for k, v in CITIES.items()],
            "default_city": DEFAULT_CITY}


@app.post("/api/reset")
def reset(dispatch: str = "nearest", maintenance: str = "reactive", n_vehicles: int = 30,
          demand_per_min: float = 3.4, seed: int = 1, city: str = DEFAULT_CITY):
    c = load_city(city)
    state["sim_b"] = None
    state["sim"] = Sim(Config(dispatch=dispatch, maintenance=maintenance, n_vehicles=n_vehicles,
                              demand_per_min=demand_per_min, seed=seed), c)
    return {"ok": True, "city": c.info()}


@app.post("/api/race/start")
def race_start(dispatch_a: str = "nearest", maintenance_a: str = "reactive",
               dispatch_b: str = "batch", maintenance_b: str = "reactive", n_vehicles: int = 30,
               demand_per_min: float = 3.4, seed: int = 1, city: str = DEFAULT_CITY):
    strategies = {"a": (dispatch_a, maintenance_a), "b": (dispatch_b, maintenance_b)}
    if any(d not in DISPATCH or m not in MAINT for d, m in strategies.values()):
        raise HTTPException(422, f"dispatch must be one of {DISPATCH}, maintenance one of {MAINT}")
    c = load_city(city)
    sims = {k: Sim(Config(dispatch=d, maintenance=m, n_vehicles=n_vehicles, demand_per_min=demand_per_min,
                          seed=seed, separate_demand=True), c) for k, (d, m) in strategies.items()}
    state["sim"], state["sim_b"] = sims["a"], sims["b"]  # slot A is the sim the other endpoints show
    return {"ok": True, "city": c.info(), "a": sims["a"].cfg.__dict__, "b": sims["b"].cfg.__dict__}


@app.post("/api/race/step")
def race_step(seconds: float = 10.0):
    a, b = state["sim"], state["sim_b"]
    if b is None:
        raise HTTPException(409, "No race is running. Start one with POST /api/race/start")
    seconds = min(seconds, 300)
    a.run(seconds)  # both sims advance by the same amount, so the race stays in lockstep
    b.run(seconds)
    ma, mb = a.metrics(), b.metrics()
    board = {k: {m: x[m] for m in ("avg_wait_s", "served", "abandoned", "failures")}
             for k, x in (("a", ma), ("b", mb))}
    wa, wb = ma["avg_wait_s"], mb["avg_wait_s"]
    board["leader"] = "tie" if wa == wb or not (ma["served"] and mb["served"]) else ("a" if wa < wb else "b")
    return {"a": a.snapshot(), "b": b.snapshot(), "scoreboard": board}  # leader = lower average wait


@app.get("/api/graph")
def graph():
    return state["sim"].graph_geojson()


@app.post("/api/step")
def step(seconds: float = 10.0):
    with sim_lock:
        state["sim"].run(min(seconds, 300))
        return state["sim"].snapshot()


@app.get("/api/state")
def get_state():
    with sim_lock:
        return state["sim"].snapshot()


def editable_sim() -> Sim:
    if state["sim_b"] is not None:
        raise HTTPException(409, "Chargers and events can't be changed during a race")
    return state["sim"]


@app.post("/api/stations")
def add_station(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    with sim_lock:
        sim = editable_sim()
        try:
            return sim.station_info(sim.add_station(lat, lon))
        except ValueError as e:
            raise HTTPException(409, str(e))


@app.delete("/api/stations/{station_id}")
def remove_station(station_id: int):
    with sim_lock:
        sim = editable_sim()
        try:
            sim.remove_station(station_id)
        except KeyError:
            raise HTTPException(404, f"No charger with id {station_id}")
        except ValueError as e:
            raise HTTPException(409, str(e))
        return {"ok": True, "removed": station_id}


@app.post("/api/surge")
def add_surge(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180),
              size: float = Query(6.0, gt=0, le=30), minutes: float = Query(15.0, gt=0, le=60)):
    """Trigger an event: `size` extra ride requests per minute around (lat, lon) for `minutes`."""
    with sim_lock:
        sim = editable_sim()
        surge = sim.add_surge(lat, lon, size, minutes)
        return sim.surge_info(surge)


@app.get("/api/history")
def history():
    return {"series": state["sim"].series}  # one sample per simulated minute


@app.get("/api/export.csv")
def export_csv():
    sim = state["sim"]
    out = io.StringIO()
    w = csv.writer(out)
    # two tables separated by a blank line: the per-minute series, then the final metrics
    w.writerow(["t", "avg_wait_s", "riders_waiting", "active_cars", "avg_battery", "charging"])
    w.writerows(p.values() for p in sim.series)
    w.writerow([])
    w.writerow(["metric", "value"])
    w.writerows(sim.metrics().items())
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="robotaxi_metrics.csv"'})


@app.get("/api/compare")
def run_compare(hours: float = 3.0, n_vehicles: int = 30, demand_per_min: float = 3.4):
    return compare(hours=min(hours, 8), seeds=(1, 2, 3), city=state["sim"].city,
                   n_vehicles=n_vehicles, demand_per_min=demand_per_min)


@app.get("/api/whatif")
def whatif(hours: float = Query(3.0, gt=0, le=8)):
    """Headless runs of the current setup with its N chargers, then with one more."""
    with sim_lock:
        sim = state["sim"]
        cfg, nodes, plugs = sim.cfg, tuple(st.node for st in sim.stations), sim.stations[0].plugs
    n = len(nodes)
    # same riders, same plugs per charger: the extra charger is the only difference
    shared = dict(hours=hours, seeds=(1, 2, 3, 4, 5), city=sim.city, policies=[(cfg.dispatch, cfg.maintenance)],
                  n_vehicles=cfg.n_vehicles, demand_per_min=cfg.demand_per_min, station_nodes=nodes,
                  plugs_per_station=plugs, separate_demand=True)
    base, plus = (compare(n_stations=k, **shared)[0] for k in (n, n + 1))
    change = {k: round(plus[k] - base[k], 1) for k in ("avg_wait_s", "mean_soc", "abandoned")}
    return {"chargers": n, "hours": hours, "base": base, "plus": plus, "change": change}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
