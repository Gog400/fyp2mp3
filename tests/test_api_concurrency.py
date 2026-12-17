"""Concurrency verification: the service layer under parallel HTTP requests.

The service layer opens a short-lived SQLite connection per call (WAL +
busy_timeout + FK). These tests hammer reads + writes concurrently through
the FastAPI TestClient (which runs handlers in worker threads via anyio) to
prove no connection is shared across requests and no ``database is locked``
errors surface.
"""
import threading

import pytest
from fastapi.testclient import TestClient

from fyp2mp3 import db as DB, registry as R
from fyp2mp3.api.app import create_app

from steps import case


@pytest.fixture()
def api(tmp_path):
    cfg = {"db_path": str(tmp_path / "conc.db"),
           "output_dir": str(tmp_path / "music")}
    DB.ensure_db(cfg)
    with DB.open_db(cfg) as conn:
        for i in range(20):
            R.upsert_track(conn, f"conctest{i:03}", title=f"Track {i}",
                           artist="Tester")
    return TestClient(create_app(cfg))


@case("api.concurrency.mixed-reads-writes",
      "parallel reads + writes via TestClient: no locked errors, all 200s",
      "api", "concurrency")
def test_concurrent_mixed(api):
    errors: list[str] = []
    results: list[int] = []
    lock = threading.Lock()

    def reader():
        for _ in range(15):
            try:
                r1 = api.get("/api/tracks")
                r2 = api.get("/api/graph/g6")
                r3 = api.get("/api/events")
                with lock:
                    results.extend([r1.status_code, r2.status_code,
                                    r3.status_code])
            except Exception as exc:  # noqa: BLE001 - surfaced below
                with lock:
                    errors.append(f"reader: {exc!r}")

    def writer():
        for i in range(15):
            try:
                r = api.post(f"/api/tracks/conctest{i:03}/state",
                             json={"state": "blacklisted"})
                with lock:
                    results.append(r.status_code)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(f"writer: {exc!r}")

    threads = [threading.Thread(target=reader) for _ in range(4)] + \
              [threading.Thread(target=writer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors, f"concurrent requests raised: {errors[:5]}"
    assert results and all(code == 200 for code in results), \
        f"non-200 statuses: {sorted(set(results))}"
    # every write actually landed
    body = api.get("/api/tracks", params={"state": "blacklisted"}).json()
    assert body["count"] == 15


@case("api.concurrency.graph-mutations",
      "parallel graph new + discard across distinct sessions stay isolated",
      "api", "concurrency")
def test_concurrent_graph_sessions(api):
    errors: list[str] = []

    def build(name):
        for i in range(5):
            try:
                r = api.post("/api/graph/new",
                             json={"seeds": [f"conctest{i:03}"],
                                   "session": name, "force": True})
                assert r.status_code == 200, r.text
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name}: {exc!r}")

    threads = [threading.Thread(target=build, args=(f"s{n}",)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors, errors[:5]
    rows = api.get("/api/graph/sessions").json()["sessions"]
    names = {r["name"] for r in rows}
    assert {"s0", "s1", "s2", "s3"} <= names
    # each session ended with exactly its own seed node
    for n in range(4):
        body = api.get("/api/graph/g6", params={"session": f"s{n}"}).json()
        assert len(body["nodes"]) == 1
