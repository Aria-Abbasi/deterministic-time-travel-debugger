"""Replay runtime: feed recorded inputs back and detect divergence.

The replay provider pops records in sequence. Each request is checked against
the next record's kind, name, and argument digest before its stored result is
returned. A mismatch, or an input request after the trace ends, raises
`DeterminismDivergenceError` carrying the call index and a captured call site.

Hooks are process-global, so every replay path holds `_REPLAY_LOCK` for the
whole execution. `time.sleep` is patched to a no-op during replay: sleeping
cannot advance a clock that is being served from the trace, so doing it would
only add wall-clock latency.
"""
from __future__ import annotations

import inspect
import logging
import threading
import time
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dtt.errors import DeterminismDivergenceError
from dtt.recorder.hooks import HookInstaller, caller_in_scope, is_scope_exempt, set_scope
from dtt.recorder.trace import TraceReader, args_digest, decode_value, encode_value
from dtt.replayer.diff import TraceDiff, diff_records

LOGGER = logging.getLogger("dtt.replay")
_REPLAY_LOCK = threading.RLock()
_PERF_COUNTER = time.perf_counter
_CALL_SITE_DEPTH = 6


def _call_site() -> list[str]:
    """Short stack of user frames captured where replay was asked for an input."""
    frames: list[str] = []
    for frame in traceback.extract_stack():
        path = Path(frame.filename)
        if "dtt" in path.parts and path.suffix == ".py":
            continue
        frames.append(f"{path.name}:{frame.lineno} in {frame.name}")
    return frames[-_CALL_SITE_DEPTH:]


class ReplayProvider:
    """Provider that answers nondeterministic calls from recorded values."""

    def __init__(self, records: Iterable[dict[str, Any]]) -> None:
        self._records = list(records)
        self._index = 0
        self.observed: list[dict[str, Any]] = []

    @property
    def consumed(self) -> int:
        return self._index

    @property
    def remaining(self) -> int:
        return len(self._records) - self._index

    def call(self, kind: str, name: str, args: Any, run: Callable[[], Any]) -> Any:
        if not is_scope_exempt(kind) and not caller_in_scope():
            return run()
        return self._consume(kind, name, args)

    async def call_async(self, kind: str, name: str, args: Any, run: Callable[[], Any]) -> Any:
        if not is_scope_exempt(kind) and not caller_in_scope():
            return await run()
        return self._consume(kind, name, args)

    def _consume(self, kind: str, name: str, args: Any) -> Any:
        if self._index >= len(self._records):
            raise DeterminismDivergenceError(
                seq=len(self._records) + 1,
                expected="end of trace",
                actual=f"{kind}.{name}",
                call_stack=_call_site(),
            )
        record = self._records[self._index]
        expected = f"{record['kind']}.{record['name']}"
        actual = f"{kind}.{name}"
        if record["kind"] != kind or record["name"] != name:
            raise DeterminismDivergenceError(
                seq=int(record["seq"]), expected=expected, actual=actual, call_stack=_call_site()
            )
        actual_digest = args_digest(args)
        if record["args_digest"] != actual_digest:
            raise DeterminismDivergenceError(
                seq=int(record["seq"]),
                expected=f"{expected} args={record['args_digest'][:12]}",
                actual=f"{actual} args={actual_digest[:12]}",
                call_stack=_call_site(),
            )
        self._index += 1
        self.observed.append(record)
        return decode_value(record["result"])


def _install(reader: TraceReader) -> tuple[ReplayProvider, HookInstaller]:
    entry = reader.header.get("entry") or {}
    module = entry.get("module") if isinstance(entry, dict) else None
    set_scope({module} if module else None)
    provider = ReplayProvider(reader.records)
    installer = HookInstaller(provider, noop_sleep=True)
    installer.install()
    return provider, installer


def replay(trace_path: Any, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Replay a synchronous callable against a trace and return its value."""
    reader = TraceReader(trace_path)
    with _REPLAY_LOCK:
        provider, installer = _install(reader)
        try:
            if inspect.iscoroutinefunction(fn):
                raise TypeError("replay() cannot drive a coroutine function; use replay_async()")
            value = fn(*args, **kwargs)
            if inspect.isawaitable(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise TypeError("replay() received an awaitable; use replay_async()")
        finally:
            installer.uninstall()
            set_scope(None)
        if provider.remaining:
            record = reader.records[len(reader.records) - provider.remaining]
            raise DeterminismDivergenceError(
                seq=int(record["seq"]),
                expected=f"{record['kind']}.{record['name']}",
                actual="end of execution",
                call_stack=_call_site(),
            )
        return value


async def replay_async(trace_path: Any, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Replay a coroutine function with the same synchronous hook table."""
    reader = TraceReader(trace_path)
    with _REPLAY_LOCK:
        _provider, installer = _install(reader)
        try:
            if not inspect.iscoroutinefunction(fn):
                raise TypeError("replay_async() requires a coroutine function")
            value = await fn(*args, **kwargs)
        finally:
            installer.uninstall()
            set_scope(None)
        if _provider.remaining:
            record = reader.records[len(reader.records) - _provider.remaining]
            raise DeterminismDivergenceError(
                seq=int(record["seq"]),
                expected=f"{record['kind']}.{record['name']}",
                actual="end of execution",
                call_stack=_call_site(),
            )
        return value


@dataclass
class ReplayReport:
    """Outcome of executing a function against a trace and diffing the streams."""

    identical: bool
    differences: list[dict[str, Any]] = field(default_factory=list)
    return_value: Any = None
    duration_ms: float = 0.0
    consumed: int = 0
    total_records: int = 0
    divergence: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "identical": self.identical,
            "differences": self.differences,
            "return_value": encode_value(self.return_value),
            "duration_ms": self.duration_ms,
            "consumed": self.consumed,
            "total_records": self.total_records,
            "divergence": self.divergence,
            "error": self.error,
        }


def replay_and_compare(trace_path: Any, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> ReplayReport:
    """Replay `fn`, diff what it consumed against the trace, and report."""
    reader = TraceReader(trace_path)
    started = _PERF_COUNTER()
    provider: ReplayProvider | None = None
    value: Any = None
    divergence: dict[str, Any] | None = None
    error: str | None = None
    with _REPLAY_LOCK:
        try:
            provider, installer = _install(reader)
        except Exception as exc:
            LOGGER.exception("could not install replay hooks")
            return ReplayReport(
                identical=False,
                differences=[],
                duration_ms=round((_PERF_COUNTER() - started) * 1000.0, 3),
                total_records=len(reader.records),
                error=f"{type(exc).__name__}: {exc}",
            )
        try:
            if inspect.iscoroutinefunction(fn):
                raise TypeError("replay_and_compare() requires a synchronous function")
            value = fn(*args, **kwargs)
            if inspect.isawaitable(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise TypeError("replay_and_compare() received an awaitable")
        except DeterminismDivergenceError as exc:
            divergence = exc.to_dict()
            value = None
            LOGGER.info("replay diverged at seq %d", exc.seq)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            value = None
            LOGGER.exception("replay raised an exception that is not a divergence")
        finally:
            installer.uninstall()
            set_scope(None)
    duration_ms = round((_PERF_COUNTER() - started) * 1000.0, 3)
    observed = provider.observed if provider is not None else []
    diff: TraceDiff = diff_records(reader.records, observed)
    differences = list(diff.differences)
    if divergence is not None:
        differences.insert(
            0,
            {
                "seq": divergence["seq"],
                "classification": "divergence",
                "left": None,
                "right": None,
                "detail": divergence,
            },
        )
    identical = not differences and error is None
    return ReplayReport(
        identical=identical,
        differences=differences,
        return_value=value,
        duration_ms=duration_ms,
        consumed=len(observed),
        total_records=len(reader.records),
        divergence=divergence,
        error=error,
    )
