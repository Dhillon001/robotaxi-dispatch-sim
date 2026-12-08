import csv

from fastapi.testclient import TestClient
from app.main import app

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
