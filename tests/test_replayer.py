"""Replayer tests: deterministic values, reports, and trace integrity."""
from __future__ import annotations

import asyncio
import gzip
import io
import random
import time

import pytest

from dtt.errors import CorruptTrace, TraceClosedError
from dtt.recorder.hooks import Recorder
from dtt.recorder.trace import TraceReader, TraceWriter
from dtt.replayer.engine import replay, replay_and_compare, replay_async


def clock_workload():
    return [time.time_ns(), time.monotonic(), time.perf_counter()]


def random_workload():
    return [
        random.random(),
        random.randint(1, 10**6),
        random.uniform(-1.0, 1.0),
        random.getrandbits(32),
        random.sample(range(20), 4),
    ]


def test_replay_returns_recorded_values_regardless_of_seed(record_trace):
    clock_path, recorded_clock = record_trace(clock_workload, "clock.dtt.gz")
    random_path, recorded_random = record_trace(random_workload, "random.dtt.gz")

    random.seed(1)
    first = replay(clock_path, clock_workload)
    random.seed(2)
    second = replay(clock_path, clock_workload)
    assert first == second == recorded_clock

    random.seed(3)
    assert replay(random_path, random_workload) == recorded_random
    random.seed(4)
    assert replay(random_path, random_workload) == recorded_random
    assert len(TraceReader(random_path).records) == 5


def test_replay_and_compare_reports_identical_execution(record_trace):
    path, recorded = record_trace(random_workload, "compare.dtt.gz")
    report = replay_and_compare(path, random_workload)

    assert report.identical is True
    assert report.differences == []
    assert report.return_value == recorded
    assert report.duration_ms >= 0.0
    assert report.consumed == report.total_records == 5
    assert report.divergence is None
    assert report.to_dict()["identical"] is True


def test_truncated_gzip_raises_corrupt_trace(record_trace, tmp_path):
    path, _ = record_trace(clock_workload, "truncated-source.dtt.gz")
    truncated = tmp_path / "truncated.dtt.gz"
    truncated.write_bytes(path.read_bytes()[: path.stat().st_size // 2])

    with pytest.raises(CorruptTrace, match="gzip"):
        TraceReader(truncated)


def test_tampered_record_line_raises_corrupt_trace(record_trace, tmp_path):
    path, _ = record_trace(clock_workload, "tampered-source.dtt.gz")
    with gzip.GzipFile(fileobj=io.BytesIO(path.read_bytes())) as handle:
        payload = handle.read()
    assert b'"kind":"time"' in payload
    tampered = payload.replace(b'"kind":"time"', b'"kind":"TIME"', 1)
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as handle:
        handle.write(tampered)
    target = tmp_path / "tampered.dtt.gz"
    target.write_bytes(buffer.getvalue())

    with pytest.raises(CorruptTrace, match="digest"):
        TraceReader(target)


def _rewrite(path, transform):
    with gzip.GzipFile(fileobj=io.BytesIO(path.read_bytes())) as handle:
        lines = handle.read().decode("utf-8").splitlines()
    lines = transform(lines)
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as handle:
        handle.write(("\n".join(lines) + "\n").encode("utf-8"))
    path.write_bytes(buffer.getvalue())


def test_reordered_or_missing_records_raise_corrupt_trace(tmp_path):
    source = tmp_path / "source.dtt.gz"
    writer = TraceWriter(source, entry={"module": "tests.workload", "qualname": "fn"})
    writer.append("time", "time.time", [], 1.0)
    writer.append("random", "random.random", [], 0.5)
    writer.append("uuid", "uuid.uuid4", [], "u-1")
    writer.close()
    with pytest.raises(TraceClosedError):
        writer.append("time", "time.time", [], 2.0)

    reordered = tmp_path / "reordered.dtt.gz"
    reordered.write_bytes(source.read_bytes())
    _rewrite(reordered, lambda lines: [lines[0], lines[2], lines[1], lines[3], lines[4]])
    with pytest.raises(CorruptTrace):
        TraceReader(reordered)

    missing = tmp_path / "missing.dtt.gz"
    missing.write_bytes(source.read_bytes())
    _rewrite(missing, lambda lines: lines[:1] + lines[2:])
    with pytest.raises(CorruptTrace):
        TraceReader(missing)


async def async_workload():
    await asyncio.sleep(0)
    return [random.random(), time.time()]


def test_async_replay_uses_the_same_hook_table(tmp_path):
    path = tmp_path / "async.dtt.gz"
    with Recorder(path, entry=async_workload):
        recorded = asyncio.run(async_workload())

    assert asyncio.run(replay_async(path, async_workload)) == recorded
    with pytest.raises(TypeError, match="replay_async"):
        asyncio.run(replay_async(path, random_workload))
    with pytest.raises(TypeError, match="replay_async"):
        replay(path, async_workload)
