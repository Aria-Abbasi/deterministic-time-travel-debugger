"""Recorder tests: captured inputs, datetime aliases, env reads, and hook hygiene."""
from __future__ import annotations

import base64
import datetime
import os
import random
import time
import uuid
from datetime import datetime as WallClock

import pytest

from dtt.recorder.hooks import Recorder
from dtt.recorder.trace import TraceReader
from dtt.replayer.engine import replay


def mixed_workload():
    return {
        "random": random.random(),
        "uuid": str(uuid.uuid4()),
        "time": time.time(),
        "bytes": base64.b64encode(os.urandom(8)).decode("ascii"),
    }


def test_record_and_replay_all_nondeterministic_sources(tmp_path):
    path = tmp_path / "mixed.dtt.gz"
    with Recorder(path, entry=mixed_workload):
        recorded = mixed_workload()

    reader = TraceReader(path)
    assert [record["kind"] for record in reader.records] == ["random", "uuid", "time", "urandom"]
    assert reader.header["format"] == "dtt/1"
    assert reader.header["entry"]["qualname"].endswith("mixed_workload")
    assert all(record["args_digest"] for record in reader.records)

    for _ in range(3):
        assert replay(path, mixed_workload) == recorded
    assert TraceReader(path).digest == reader.digest


def _iso(value):
    """Format a replayed timestamp, which may arrive already rendered from the trace."""
    if hasattr(value, "isoformat"):
        return value.isoformat(timespec="microseconds")
    return str(value)


def datetime_workload():
    return [
        _iso(datetime.datetime.now()),
        _iso(WallClock.utcnow()),
        _iso(datetime.datetime.today()),
    ]


def test_datetime_replay_includes_module_level_alias(tmp_path):
    path = tmp_path / "datetime.dtt.gz"
    with Recorder(path, entry=datetime_workload):
        recorded = datetime_workload()

    reader = TraceReader(path)
    # datetime.today() is implemented in C and reads the clock through time.time(), so that read
    # is legitimately captured alongside the three datetime calls.
    kinds = [record["kind"] for record in reader.records]
    assert [kind for kind in kinds if kind == "datetime"] == ["datetime", "datetime", "datetime"]
    assert [
        record["name"] for record in reader.records if record["kind"] == "datetime"
    ] == ["datetime.now", "datetime.utcnow", "datetime.today"]
    assert replay(path, datetime_workload) == recorded
    assert replay(path, datetime_workload) == recorded


def env_workload():
    return [
        os.getenv("DTT_TEST_PRESENT"),
        os.getenv("DTT_TEST_ABSENT"),
        os.getenv("DTT_TEST_ABSENT", "fallback"),
        os.environ["DTT_TEST_PRESENT"],
    ]


def test_env_reads_are_recorded_with_none_values(monkeypatch, tmp_path):
    monkeypatch.setenv("DTT_TEST_PRESENT", "alpha")
    monkeypatch.delenv("DTT_TEST_ABSENT", raising=False)
    path = tmp_path / "env.dtt.gz"
    with Recorder(path, entry=env_workload, env_allowlist=["DTT_TEST_PRESENT"]):
        recorded = env_workload()

    assert recorded == ["alpha", None, "fallback", "alpha"]
    reader = TraceReader(path)
    assert [record["name"] for record in reader.records] == [
        "getenv",
        "getenv",
        "getenv",
        "environ.__getitem__",
    ]
    assert reader.header["env"] == {"DTT_TEST_PRESENT": "alpha"}
    assert replay(path, env_workload) == recorded


def instance_workload():
    rng = random.Random(4242)
    return [
        rng.random(),
        rng.randint(1, 1000),
        rng.choice(["a", "b", "c"]),
        rng.sample(range(10), 3),
        rng.getrandbits(16),
    ]


def test_random_instances_created_during_recording_are_captured(tmp_path):
    path = tmp_path / "instance.dtt.gz"
    with Recorder(path, entry=instance_workload):
        recorded = instance_workload()

    reader = TraceReader(path)
    # Seeding a fresh Random pulls entropy from os.urandom, which is recorded as its own call;
    # only the instance methods below are part of this assertion.
    instance_calls = [
        record["name"]
        for record in reader.records
        if record["name"].startswith("random.Random.")
    ]
    assert instance_calls == [
        "random.Random.random",
        "random.Random.randint",
        "random.Random.choice",
        "random.Random.sample",
        "random.Random.getrandbits",
    ]
    assert replay(path, instance_workload) == recorded


ORIGINAL_TIME = time.time
ORIGINAL_URANDOM = os.urandom
ORIGINAL_UUID4 = uuid.uuid4


def failing_workload():
    random.random()
    time.time()
    os.urandom(4)
    raise RuntimeError("boom during recording")


def test_hooks_are_restored_after_a_failed_recording(tmp_path):
    path = tmp_path / "failed.dtt.gz"
    with pytest.raises(RuntimeError, match="boom during recording"), Recorder(
        path, entry=failing_workload
    ):
        failing_workload()

    assert time.time is ORIGINAL_TIME
    assert os.urandom is ORIGINAL_URANDOM
    assert uuid.uuid4 is ORIGINAL_UUID4
    reader = TraceReader(path)
    assert len(reader.records) == 3
    assert reader.footer["records"] == 3
