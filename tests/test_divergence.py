"""Divergence, structural diff, and replay report failure paths."""
from __future__ import annotations

import os
import random
import time

import pytest

from dtt.errors import DeterminismDivergenceError
from dtt.recorder.hooks import Recorder
from dtt.recorder.trace import TraceWriter
from dtt.replayer.diff import diff_traces
from dtt.replayer.engine import replay, replay_and_compare


def one_random():
    return random.random()


def two_random():
    return random.random(), random.random()


def test_extra_call_after_trace_end_is_divergence(tmp_path):
    path = tmp_path / "one.dtt.gz"
    with Recorder(path, entry=one_random):
        one_random()

    with pytest.raises(DeterminismDivergenceError) as captured:
        replay(path, two_random)
    error = captured.value
    assert error.seq == 2
    assert "end of trace" in error.expected
    assert "random.random" in error.actual
    assert error.call_stack


def branch_recorded():
    roll = random.random()
    if roll < 0.5:
        return "low", random.getrandbits(8)
    return "high", time.time()


def branch_changed():
    roll = random.random()
    if roll < 0.99:
        return "low", random.getrandbits(8)
    return "high", time.time()


def test_changed_branch_diverges_at_the_branch_call(tmp_path):
    random.seed(2)
    path = tmp_path / "branch.dtt.gz"
    with Recorder(path, entry=branch_recorded):
        recorded = branch_recorded()
    assert recorded[0] == "high"

    with pytest.raises(DeterminismDivergenceError) as captured:
        replay(path, branch_changed)
    error = captured.value
    assert error.seq == 2
    assert "time.time" in error.expected
    assert "getrandbits" in error.actual


def env_recorded():
    return os.getenv("DTT_DIVERGENCE_KEY")


def env_changed():
    return os.getenv("DTT_DIVERGENCE_OTHER_KEY")


def test_argument_mismatch_reports_seq_and_call_site(monkeypatch, tmp_path):
    monkeypatch.setenv("DTT_DIVERGENCE_KEY", "value")
    monkeypatch.delenv("DTT_DIVERGENCE_OTHER_KEY", raising=False)
    path = tmp_path / "env.dtt.gz"
    with Recorder(path, entry=env_recorded):
        assert env_recorded() == "value"

    with pytest.raises(DeterminismDivergenceError) as captured:
        replay(path, env_changed)
    error = captured.value
    assert error.seq == 1
    assert "getenv" in error.expected and "getenv" in error.actual
    assert "args=" in error.expected and "args=" in error.actual
    assert any("test_divergence.py" in frame for frame in error.call_stack)


def _write(path, records):
    writer = TraceWriter(path, entry={"module": "tests.workload", "qualname": "fn"})
    for kind, name, args, result in records:
        writer.append(kind, name, args, result)
    writer.close()


def test_structural_diff_classifies_every_change(tmp_path):
    left = tmp_path / "left.dtt.gz"
    right = tmp_path / "right.dtt.gz"
    _write(
        left,
        [
            ("time", "time.time", [], 1.0),
            ("random", "random.random", [], 0.5),
            ("uuid", "uuid.uuid4", [], "u-1"),
            ("socket", "socket.gethostbyname", ["host"], "10.0.0.1"),
        ],
    )
    _write(
        right,
        [
            ("time", "time.time", [], 2.0),
            ("env", "getenv", ["KEY"], "value"),
            ("uuid", "uuid.uuid4", [], "u-1"),
            ("http", "httpx.Client.send", [{"url": "x"}], {"status": 200}),
        ],
    )
    result = diff_traces(left, right)
    assert result.identical is False
    assert result.first_divergence == 1
    assert result.left_count == 4 and result.right_count == 4
    assert [(item["seq"], item["classification"]) for item in result.differences] == [
        (1, "value_changed"),
        (2, "kind_changed"),
        (4, "kind_changed"),
    ]
    same = diff_traces(left, left)
    assert same.identical is True
    assert same.first_divergence is None


def test_replay_report_exposes_divergence_and_missing_records(tmp_path):
    path = tmp_path / "report.dtt.gz"
    with Recorder(path, entry=one_random):
        one_random()

    report = replay_and_compare(path, two_random)
    assert report.identical is False
    assert report.return_value is None
    assert report.divergence is not None
    assert report.divergence["seq"] == 2
    assert report.differences[0]["classification"] == "divergence"
    assert report.duration_ms >= 0.0
    assert report.to_dict()["divergence"]["seq"] == 2
