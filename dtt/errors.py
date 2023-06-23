"""Typed errors raised by the recorder, replayer, and trace store."""
from __future__ import annotations

from pathlib import Path
from typing import Any


class DttError(Exception):
    """Base class for every error raised by this package."""


class RecorderError(DttError):
    """A nondeterministic source was already patched or hooks cannot install."""


class TraceClosedError(RecorderError):
    """A record was appended after the trace writer was closed."""


class CorruptTrace(DttError):
    """A trace failed structural, ordering, or digest validation."""

    def __init__(self, message: str, *, path: str | Path | None = None) -> None:
        self.path = str(path) if path is not None else None
        prefix = f"{self.path}: " if self.path else ""
        super().__init__(prefix + message)


class TraceNotFound(DttError):
    """The requested trace id does not exist in the trace store."""


class DeterminismDivergenceError(DttError):
    """The replayed execution asked for an input the trace does not provide."""

    def __init__(self, seq: int, expected: Any, actual: Any, call_stack: list[str] | None = None) -> None:
        self.seq = seq
        self.expected = expected
        self.actual = actual
        self.call_stack = list(call_stack or [])
        location = self.call_stack[0] if self.call_stack else "unknown call site"
        super().__init__(
            f"divergence at call #{seq} ({location}): expected {expected!r}, actual {actual!r}"
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly representation for the HTTP API."""
        return {
            "seq": self.seq,
            "expected": self.expected,
            "actual": self.actual,
            "call_stack": self.call_stack,
            "message": str(self),
        }
