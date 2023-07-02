"""Server tests: SSR timeline, uploads, pagination, replay, and diff."""
from __future__ import annotations

import random

from fastapi.testclient import TestClient

from dtt.recorder.hooks import Recorder
from dtt.recorder.trace import TraceWriter
from dtt.server.app import create_app, utcnow_iso


def multi_workload():
    return [random.random() for _ in range(3)]


def build_trace(path):
    with Recorder(path, entry=multi_workload):
        value = multi_workload()
    return path.read_bytes(), value


def test_timeline_page_renders_empty_state_and_selected_trace(tmp_path):
    traces = tmp_path / "traces"
    with TestClient(create_app(traces)) as client:
        empty = client.get("/")
        assert empty.status_code == 200
        assert "text/html" in empty.headers["content-type"]
        assert "No traces recorded" in empty.text
        assert "Trace timeline" in empty.text

        data, _ = build_trace(tmp_path / "multi.dtt.gz")
        uploaded = client.post("/api/traces", files={"file": ("multi.dtt.gz", data, "application/gzip")})
        assert uploaded.status_code == 201

        page = client.get("/?trace=multi")
        assert page.status_code == 200
        assert 'data-trace-id="multi"' in page.text
        assert "kind-random" in page.text
        assert "copy JSON" in page.text
        assert client.get("/?trace=unknown").status_code == 200


def test_upload_list_summary_and_validation(tmp_path):
    data, _ = build_trace(tmp_path / "multi.dtt.gz")
    with TestClient(create_app(tmp_path / "traces")) as client:
        assert client.get("/api/traces").json() == {"traces": [], "count": 0}
        created = client.post("/api/traces", files={"file": ("multi.dtt.gz", data, "application/gzip")})
        assert created.status_code == 201
        summary = created.json()["trace"]
        assert summary["id"] == "multi"
        assert summary["records"] == 3

        listing = client.get("/api/traces").json()
        assert listing["count"] == 1
        assert listing["traces"][0]["entry"]["qualname"].endswith("multi_workload")

        detail = client.get("/api/traces/multi/summary").json()
        assert detail["records"] == 3
        assert detail["kinds"] == {"random": 3}
        assert detail["duration_ms"] >= 0.0
        assert detail["divergence"] is None

        duplicate = client.post("/api/traces", files={"file": ("multi.dtt.gz", data, "application/gzip")})
        assert duplicate.status_code == 409
        assert client.post("/api/traces", files={"file": ("bad.dtt.gz", b"nope", "application/gzip")}).status_code == 400
        assert client.post("/api/traces", files={"file": ("bad.txt", data, "application/gzip")}).status_code == 400
        assert client.get("/api/traces/missing/summary").status_code == 404
        assert client.get("/health").json()["status"] == "ok"


def test_records_pagination_and_kind_filter(tmp_path):
    data, _ = build_trace(tmp_path / "multi.dtt.gz")
    with TestClient(create_app(tmp_path / "traces")) as client:
        client.post("/api/traces", files={"file": ("multi.dtt.gz", data, "application/gzip")})
        page = client.get("/api/traces/multi/records", params={"offset": 1, "limit": 2}).json()
        assert page["total"] == 3
        assert [record["seq"] for record in page["records"]] == [2, 3]
        assert client.get("/api/traces/multi/records", params={"kind": "uuid"}).json()["total"] == 0
        assert client.get("/api/traces/multi/records", params={"limit": 1000}).status_code == 422
        assert client.get("/api/traces/nope/records").status_code == 404


def test_replay_endpoint_runs_trace_entry_and_annotates_summary(tmp_path):
    path = tmp_path / "clock.dtt.gz"
    with Recorder(path, entry=utcnow_iso):
        recorded = utcnow_iso()

    with TestClient(create_app(tmp_path / "traces")) as client:
        created = client.post("/api/traces", files={"file": ("clock.dtt.gz", path.read_bytes(), "application/gzip")})
        assert created.status_code == 201
        response = client.post("/api/replay/clock", json={})
        assert response.status_code == 200
        report = response.json()
        assert report["identical"] is True
        # Replay answers from the trace, so the value must be the recorded instant rather than
        # whatever the wall clock says now.
        assert report["return_value"] == recorded
        assert report["consumed"] == 1
        assert client.get("/api/traces/clock/summary").json()["divergence"] is None

        assert client.post("/api/replay/missing", json={}).status_code == 404

        orphan = tmp_path / "orphan.dtt.gz"
        with TraceWriter(orphan, entry={"module": "does.not.exist", "qualname": "fn"}) as writer:
            writer.append("time", "time.time", [], 1.0)
        client.post("/api/traces", files={"file": ("orphan.dtt.gz", orphan.read_bytes(), "application/gzip")})
        assert client.post("/api/replay/orphan", json={}).status_code == 422


def test_diff_endpoint_and_argument_validation(tmp_path):
    left = tmp_path / "left.dtt.gz"
    right = tmp_path / "right.dtt.gz"
    for path, result in ((left, 0.25), (right, 0.75)):
        with TraceWriter(path, entry={"module": "workloads", "qualname": "fn"}) as writer:
            writer.append("random", "random.random", [], result)

    with TestClient(create_app(tmp_path / "traces")) as client:
        for path in (left, right):
            uploaded = client.post(
                "/api/traces", files={"file": (path.name, path.read_bytes(), "application/gzip")}
            )
            assert uploaded.status_code == 201
        diff = client.get("/api/diff", params={"a": "left", "b": "right"}).json()
        assert diff["identical"] is False
        assert diff["first_divergence"] == 1
        assert diff["differences"][0]["classification"] == "value_changed"
        assert client.get("/api/diff", params={"a": "left", "b": "missing"}).status_code == 404
        assert client.get("/api/diff", params={"a": "left"}).status_code == 422
