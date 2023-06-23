"""Durable trace format: gzip-compressed JSON Lines with a verifiable digest.

Layout::

    {"type": "header", "format": "dtt/1", "entry": {...}, ...}
    {"seq": 1, "kind": "time", "name": "time.time", "args": [], ...}
    ...
    {"type": "footer", "records": 1, "kinds": {...}, "digest": "..."}

The gzip member is created with `mtime=0` and no embedded filename so equal
record streams compress to equal bytes. `TraceReader` rejects a stream whose
sequence numbers are not contiguous, whose record count is wrong, or whose
blake2b digest does not match the footer.
"""
from __future__ import annotations

import base64
import datetime as _datetime
import gzip
import hashlib
import io
import json
import math
import os
import platform
import time as _time
import uuid as _uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from dtt.errors import CorruptTrace, TraceClosedError

# Captured before the recorder swaps datetime.datetime for a recording subclass: the hook layer
# rebinds the attribute on the datetime module, so resolving it lazily inside encode_value would
# type check against the subclass and silently tag real datetimes as opaque strings.
_DATETIME_CLASS = _datetime.datetime

FORMAT = "dtt/1"
MAX_DECOMPRESSED_BYTES = int(os.environ.get("DTT_MAX_TRACE_BYTES", str(64 * 1024 * 1024)))
TAG = "__dtt__"
ORIGINAL_TIME = _time.time


def allowlist_from_env() -> list[str]:
    """Read the comma-separated environment allowlist from `DTT_ENV_ALLOWLIST`."""
    raw = os.environ.get("DTT_ENV_ALLOWLIST", "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def digest_text(text: str) -> str:
    """Stable blake2b-256 digest of UTF-8 text."""
    return hashlib.blake2b(text.encode("utf-8"), digest_size=32).hexdigest()


def canonical_json(value: Any) -> str:
    """Canonical JSON used for digests and structural comparison."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def encode_value(value: Any) -> Any:
    """Convert Python values into JSON-safe tagged objects.

    Tags keep bytes, UUIDs, datetimes, tuples, sets, and non-finite floats
    round-trippable. Unknown objects fall back to their repr and are noted in
    the tag so the inspector never crashes on a surprising result.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return {TAG: "float", "value": repr(value)}
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {TAG: "bytes", "b64": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, _uuid.UUID):
        return {TAG: "uuid", "value": str(value)}
    # datetime is a subclass of date, and date is never swapped by the hook installer, so this
    # check survives the recorder rebinding datetime.datetime to its recording subclass.
    if isinstance(value, _datetime.date) and hasattr(value, "hour"):
        return {TAG: "datetime", "value": value.isoformat()}
    if isinstance(value, (list, tuple)):
        items = [encode_value(item) for item in value]
        return items if isinstance(value, list) else {TAG: "tuple", "items": items}
    if isinstance(value, Mapping):
        return {str(key): encode_value(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        items = sorted((encode_value(item) for item in value), key=canonical_json)
        return {TAG: "set", "items": items}
    return {TAG: "repr", "type": type(value).__name__, "value": repr(value)}


def decode_value(value: Any) -> Any:
    """Reverse :func:`encode_value` for values the recorder stored."""
    if isinstance(value, list):
        return [decode_value(item) for item in value]
    if isinstance(value, dict):
        tag = value.get(TAG)
        if tag == "bytes":
            return base64.b64decode(value["b64"])
        if tag == "uuid":
            return _uuid.UUID(value["value"])
        if tag == "datetime":
            return _DATETIME_CLASS.fromisoformat(value["value"])
        if tag == "tuple":
            return tuple(decode_value(item) for item in value["items"])
        if tag == "set":
            return set(decode_value(item) for item in value["items"])
        if tag == "float":
            return float(value["value"])
        if tag == "repr":
            return value.get("value")
        return {key: decode_value(item) for key, item in value.items()}
    return value


def args_digest(args: Iterable[Any]) -> str:
    """Digest of a call's arguments, independent of dict insertion order."""
    return digest_text(canonical_json(encode_value(list(args))))


def describe_entry(entry: Any) -> dict[str, str]:
    """Normalise a callable or mapping into the header's entry descriptor."""
    if isinstance(entry, Mapping):
        return {"module": str(entry.get("module", "")), "qualname": str(entry.get("qualname", ""))}
    return {
        "module": str(getattr(entry, "__module__", "") or ""),
        "qualname": str(getattr(entry, "__qualname__", None) or getattr(entry, "__name__", "") or ""),
    }


def record_key(record: Mapping[str, Any]) -> str:
    """Canonical string for diffing; timestamps are deliberately excluded."""
    return canonical_json({key: record.get(key) for key in ("seq", "kind", "name", "args_digest", "result")})


def trace_id(path: str | Path) -> str:
    """File-name based id used by the browser API."""
    name = Path(path).name
    for suffix in (".dtt.gz", ".dtt", ".gz", ".jsonl"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return Path(name).stem


class TraceWriter:
    """Append-only trace writer; records are flushed to a gzip member."""

    def __init__(self, path: str | Path, entry: Any, env_allowlist: Iterable[str] | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._raw = self.path.open("wb")
        self._gz = gzip.GzipFile(filename="", mode="wb", fileobj=self._raw, mtime=0)
        self._lines: list[str] = []
        self._records: list[dict[str, Any]] = []
        self._closed = False
        self._footer: dict[str, Any] | None = None
        self._started = ORIGINAL_TIME()
        allowlist = sorted(set(env_allowlist if env_allowlist is not None else allowlist_from_env()))
        self._header: dict[str, Any] = {
            "type": "header",
            "format": FORMAT,
            "created_at": _datetime.datetime.fromtimestamp(
                self._started, _datetime.UTC
            ).isoformat(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "entry": describe_entry(entry),
            "env_allowlist": allowlist,
            "env": {name: os.environ.get(name) for name in allowlist},
        }
        self._write_line(canonical_json(self._header))

    @property
    def header(self) -> dict[str, Any]:
        return self._header

    @property
    def records(self) -> list[dict[str, Any]]:
        return list(self._records)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def footer(self) -> dict[str, Any] | None:
        return self._footer

    def _write_line(self, line: str) -> None:
        self._gz.write(line.encode("utf-8") + b"\n")

    def append(
        self, kind: str, name: str, args: Iterable[Any], result: Any, ts: float | None = None
    ) -> dict[str, Any]:
        """Assign the next sequence number, persist the record, and return it."""
        if self._closed:
            raise TraceClosedError(f"trace {self.path} is already closed")
        encoded_args = encode_value(list(args))
        record: dict[str, Any] = {
            "seq": len(self._records) + 1,
            "kind": str(kind),
            "name": str(name),
            "args": encoded_args,
            "args_digest": digest_text(canonical_json(encoded_args)),
            "result": encode_value(result),
            "ts": float(ORIGINAL_TIME() if ts is None else ts),
        }
        line = canonical_json(record)
        self._write_line(line)
        self._lines.append(line)
        self._records.append(record)
        return record

    def close(self) -> dict[str, Any]:
        """Write the footer, flush the gzip member, and return the footer."""
        if self._closed and self._footer is not None:
            return self._footer
        counts = Counter(record["kind"] for record in self._records)
        self._footer = {
            "type": "footer",
            "format": FORMAT,
            "records": len(self._records),
            "kinds": dict(sorted(counts.items())),
            "digest": digest_text("\n".join(self._lines)),
            "duration_ms": round((ORIGINAL_TIME() - self._started) * 1000.0, 3),
        }
        self._write_line(canonical_json(self._footer))
        self._closed = True
        self._gz.close()
        self._raw.close()
        return self._footer

    def __enter__(self) -> TraceWriter:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.close()
        return False


class TraceReader:
    """Load and validate a trace, exposing its header, footer, and records."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            raise CorruptTrace(f"cannot read trace: {exc}", path=self.path) from exc
        self.size_bytes = len(raw)
        self._load(raw)

    @classmethod
    def from_bytes(cls, raw: bytes, source: str | Path = "<bytes>") -> TraceReader:
        """Validate an in-memory trace, used by the upload endpoint."""
        reader = cls.__new__(cls)
        reader.path = Path(source)
        reader.size_bytes = len(raw)
        reader._load(raw)
        return reader

    def _load(self, raw: bytes) -> None:
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as handle:
                payload = handle.read(MAX_DECOMPRESSED_BYTES + 1)
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            raise CorruptTrace(f"trace is not a readable gzip stream: {exc}", path=self.path) from exc
        if len(payload) > MAX_DECOMPRESSED_BYTES:
            raise CorruptTrace(
                f"trace expands past the {MAX_DECOMPRESSED_BYTES} byte limit", path=self.path
            )
        if not payload.endswith(b"\n"):
            raise CorruptTrace("trace is truncated: final newline is missing", path=self.path)
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CorruptTrace(f"trace is not valid UTF-8: {exc}", path=self.path) from exc
        lines = text.split("\n")
        if lines and lines[-1] == "":
            # The stream ends with a newline; drop exactly one trailing empty element without
            # treating U+0085/U+2028/U+2029 inside a JSON string as a line break.
            lines.pop()
        if len(lines) < 2:
            raise CorruptTrace("trace is missing its header or footer", path=self.path)
        header = self._parse(lines[0], 1)
        footer = self._parse(lines[-1], len(lines))
        if header.get("type") != "header" or header.get("format") != FORMAT:
            raise CorruptTrace(f"unsupported trace header (expected format {FORMAT})", path=self.path)
        if footer.get("type") != "footer":
            raise CorruptTrace("trace footer is missing", path=self.path)
        record_lines = lines[1:-1]
        records: list[dict[str, Any]] = []
        for number, line in enumerate(record_lines, start=2):
            record = self._parse(line, number)
            expected_seq = len(records) + 1
            if record.get("seq") != expected_seq:
                raise CorruptTrace(
                    f"record sequence broken at line {number}: expected seq {expected_seq}, "
                    f"found {record.get('seq')!r}",
                    path=self.path,
                )
            for key in ("kind", "name", "args_digest", "result", "ts"):
                if key not in record:
                    raise CorruptTrace(f"record at line {number} is missing {key!r}", path=self.path)
            records.append(record)
        if footer.get("records") != len(records):
            raise CorruptTrace(
                f"footer reports {footer.get('records')!r} records but {len(records)} were found",
                path=self.path,
            )
        expected_digest = digest_text("\n".join(record_lines))
        if footer.get("digest") != expected_digest:
            raise CorruptTrace("record digest does not match the footer", path=self.path)
        self.header = header
        self.footer = footer
        self.records = records
        self.digest = expected_digest

    def _parse(self, line: str, number: int) -> dict[str, Any]:
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CorruptTrace(f"invalid JSON at line {number}: {exc.msg}", path=self.path) from exc
        if not isinstance(value, dict):
            raise CorruptTrace(f"line {number} is not a JSON object", path=self.path)
        return value

    @property
    def entry(self) -> dict[str, str]:
        return dict(self.header.get("entry") or {})

    @property
    def created_at(self) -> str:
        return str(self.header.get("created_at", ""))
