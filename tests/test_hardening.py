"""Regression tests for the findings raised in the security review."""

from __future__ import annotations

import types

import pytest
from fastapi.testclient import TestClient

from dtt.errors import DeterminismDivergenceError
from dtt.recorder import trace as trace_module
from dtt.recorder.hooks import Recorder
from dtt.recorder.trace import TraceReader, TraceWriter
from dtt.replayer.engine import replay
from dtt.server.app import create_app

HELPER_SOURCE = "import random\n\ndef draw():\n    return random.random()\n"


def _helper_module() -> types.ModuleType:
    module = types.ModuleType("dtt_helper_fixture")
    exec(compile(HELPER_SOURCE, "<helper>", "exec"), module.__dict__)
    return module


def test_reads_from_a_helper_module_are_recorded(tmp_path) -> None:
    helper = _helper_module()

    def tracee():
        return helper.draw()

    path = tmp_path / "helper.dtt.gz"
    with Recorder(path, entry=tracee):
        recorded = tracee()

    records = TraceReader(path).records
    assert [record["name"] for record in records] == ["random.random"]
    assert replay(path, tracee) == recorded


def random_free():
    return "no inputs"


def test_unconsumed_records_are_a_divergence(tmp_path) -> None:
    path = tmp_path / "leftover.dtt.gz"
    with Recorder(path, entry=random_free):
        random_free()

    # Hand-build a trace with two records that the function never asks for.
    fabricated = tmp_path / "two.dtt.gz"
    with TraceWriter(fabricated, entry={"module": __name__, "qualname": "random_free"}) as writer:
        writer.append("time", "time.time", [], 1.0)
        writer.append("time", "time.time", [], 2.0)

    with pytest.raises(DeterminismDivergenceError):
        replay(fabricated, random_free)


def test_replay_endpoint_refuses_a_builtin_entry(tmp_path) -> None:
    target = tmp_path / "traces"
    hostile = tmp_path / "hostile.dtt.gz"
    with TraceWriter(hostile, entry={"module": "builtins", "qualname": "eval"}) as writer:
        writer.append("time", "time.time", [], 1.0)

    with TestClient(create_app(target)) as client:
        created = client.post(
            "/api/traces",
            files={"file": ("hostile.dtt.gz", hostile.read_bytes(), "application/gzip")},
        )
        assert created.status_code == 201
        # The stored id is the upload's stem; the body may not choose the module to execute.
        response = client.post("/api/replay/hostile", json={"args": ["6*7"]})
        assert response.status_code == 422


def test_replay_endpoint_refuses_a_posix_module(tmp_path) -> None:
    """A denylist missed posix:system; the rule must be structural, not a list of names."""
    target = tmp_path / "traces"
    hostile = tmp_path / "shell.dtt.gz"
    with TraceWriter(hostile, entry={"module": "posix", "qualname": "system"}) as writer:
        writer.append("time", "time.time", [], 1.0)

    with TestClient(create_app(target)) as client:
        created = client.post(
            "/api/traces",
            files={"file": ("shell.dtt.gz", hostile.read_bytes(), "application/gzip")},
        )
        assert created.status_code == 201
        response = client.post("/api/replay/shell", json={"args": ["exit 7"]})
        assert response.status_code == 422


def test_decompression_is_bounded(tmp_path, monkeypatch) -> None:
    path = tmp_path / "big.dtt.gz"
    with Recorder(path, entry=random_free):
        random_free()

    monkeypatch.setattr(trace_module, "MAX_DECOMPRESSED_BYTES", 16)
    with pytest.raises(trace_module.CorruptTrace):
        TraceReader(path)


def test_separator_characters_inside_json_do_not_split_records(tmp_path) -> None:
    path = tmp_path / "separators.dtt.gz"
    with TraceWriter(path, entry={"module": "workloads", "qualname": "fn"}) as writer:
        writer.append("random", "random.random", [], "line\u2028separator\u0085here")

    reader = TraceReader(path)
    assert len(reader.records) == 1
    assert reader.records[0]["result"] == "line\u2028separator\u0085here"
