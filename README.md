# deterministic-time-travel-debugger

A record-and-replay sandbox for Python. It captures every non-deterministic input a function
consumes — wall clock, monotonic clock, RNG draws, UUIDs, OS entropy, environment reads, DNS
lookups and outbound HTTP responses — into a compressed, sequence-numbered trace. Replaying the
function feeds those exact values back in order. If the code takes a different branch, replay stops
at the call index where the two runs diverge instead of failing somewhere downstream.

Heisenbugs reproduce. Flaky tests replay. A production incident can be re-executed on a laptop
without touching the outside world.

## Why this exists

A test that fails one run in fifty is usually not wrong: it is reading something the test harness
did not control. The usual workarounds — freezing the clock globally, seeding one RNG, mocking one
HTTP client — each fix a single source and leave the rest live. This tool intercepts the boundary
once and records the whole input surface, so the second run has nothing left to vary.

```mermaid
flowchart LR
    subgraph Record
        FN[target function] -->|time, random, uuid, entropy, env, http| HK[HookInstaller]
        HK --> W[TraceWriter]
        W -->|gzip JSONL + blake2b digest| TR[(trace.dtt.gz)]
    end
    subgraph Replay
        TR --> RD[TraceReader]
        RD --> RP[ReplayProvider]
        RP -->|value at seq n| FN2[target function]
        FN2 -->|branch mismatch| DV[DeterminismDivergenceError]
        FN2 -->|identical stream| OK[ReplayReport]
    end
```

## Design

### Trace format

A trace is a gzip member containing JSON Lines with `mtime=0` and no embedded filename, so two
recordings of the same input stream produce structurally identical record streams (the header
timestamp differs):

| Line | Content |
|---|---|
| header | `{"type":"header","format":"dtt/1","entry":{"module","qualname"},"python","platform","env"}` |
| record | `{"seq":n,"kind":"time","name":"time.time","args":[...],"args_digest":"...","result":{...}}` |
| footer | `{"type":"footer","records":N,"kinds":{...},"digest":"blake2b-256"}` |

Values are tagged so they round-trip exactly: `bytes` (base64), `uuid`, `datetime` (ISO-8601),
`tuple`, `set`, non-finite `float`, and a `repr` fallback that keeps the inspector usable for a
type the codec does not know. `TraceReader` rejects a stream whose sequence numbers are not
contiguous, whose record count disagrees with the footer, or whose digest does not match.

### Capture scope

Hooks are process-global while a trace is active, so capture is restricted to the module that owns
the entry function. Without that restriction the trace would also contain the clock reads performed
by asyncio's event loop, by `uuid.uuid4` while it seeds itself from `os.urandom`, and by pytest —
and those reads do not happen the same number of times on the second pass. HTTP is exempt from the
scope rule because the wrapper sits on `httpx.Client.send`, whose caller is always the HTTP library.

Nested reads inside a wrapped source are suppressed too: `datetime.today()` reads `time.time()` in
C before it can answer, and replay answers from the trace without performing that read. Recording it
would desynchronise the two passes at the next call.

### Divergence

Replay pops records in order and checks three things before returning a value: the kind, the name,
and a digest of the arguments (canonical JSON, key order independent). A mismatch, an argument
digest mismatch, or an input request after the trace ends raises `DeterminismDivergenceError`
carrying `seq`, `expected`, `actual` and a short stack captured at the call site. Replay never
silently substitutes a real clock value for a missing record.

## Quickstart

```bash
git clone https://github.com/Aria-Abbasi/deterministic-time-travel-debugger
cd deterministic-time-travel-debugger
make install          # .venv + editable install

# record
.venv/bin/python dtt/cli.py record --target mymodule:workflow --out traces/run1.dtt.gz

# replay and inspect
.venv/bin/python dtt/cli.py replay traces/run1.dtt.gz --target mymodule:workflow
.venv/bin/python dtt/cli.py diff traces/run1.dtt.gz traces/run2.dtt.gz

# browser
make run              # http://127.0.0.1:8040
```

In code:

```python
from dtt.recorder.hooks import Recorder
from dtt.replayer.engine import replay

with Recorder("traces/run1.dtt.gz", entry=workflow):
    first = workflow()

assert replay("traces/run1.dtt.gz", workflow) == first
```

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `DTT_TRACE_DIR` | `traces` | Directory the viewer reads and writes |
| `DTT_MAX_TRACE_BYTES` | `67108864` | Ceiling on a decompressed trace |
| `DTT_HOST` | `127.0.0.1` | Bind address for the viewer |
| `DTT_PORT` | `8040` | Viewer port |
| `DTT_ENV_ALLOWLIST` | empty | Extra environment keys copied into the header |
| `DTT_HTTP_BODY_LIMIT` | `65536` | Recorded HTTP body ceiling per response |
| `DTT_LOG_LEVEL` | `INFO` | Log level |

## Security and privacy

- Credential headers (`authorization`, `cookie`, `set-cookie`, `proxy-authorization`) are dropped
  before a response is written; only an allowlisted header set is stored.
- Request query strings are recorded as a parameter map, not as a raw URL, so a token in the query
  string is visible only if it was already passed as a parameter.
- The environment is never dumped wholesale: only keys named in `DTT_ENV_ALLOWLIST` are copied.
- Traces can contain sensitive payloads. Treat a trace directory as you would treat a packet
  capture, and keep the viewer bound to loopback.
- Replay performs no network I/O: an `httpx` call is answered from the trace, and the transport is
  never reached (the tests assert this with a transport that raises).

## Performance

| Operation | Cost |
|---|---|
| Hook install/uninstall | one dictionary swap per source, ~40 µs |
| Recording overhead | dominated by the wrapped call itself; the digest of the arguments is the only added work |
| Trace size | a 500-record trace of small values compresses to a few kilobytes |
| Replay | one dictionary lookup plus a digest per call |

Replay holds a process-wide lock because the hooks are global. That is the price of intercepting
unmodified code; a per-thread tracer would need import-hook machinery that this tool deliberately
avoids.

## Repository layout

```
dtt/
  errors.py          typed errors (CorruptTrace, DeterminismDivergenceError, ...)
  recorder/hooks.py  patch registry for clocks, RNG, UUID, entropy, env, HTTP, DNS
  recorder/trace.py  gzip JSONL writer/reader with digest verification and value tagging
  replayer/engine.py replay provider, divergence detection, replay_and_compare
  replayer/diff.py   structural diff of two traces, first-divergence index
  server/app.py      FastAPI viewer (server-rendered timeline + JSON API)
  cli.py             record / replay / inspect / diff
tests/               29 tests across recorder, replayer, HTTP, divergence and server
```

## Tests

```bash
make test
```

The suite covers: recording and replay of clocks, RNG, UUIDs, entropy and environment reads;
deterministic replay across three consecutive runs; HTTP replay through `MockTransport` with the
transport asserted unreachable; divergence on an extra call and on a changed branch; trace
corruption (truncated gzip, reordered records, digest mismatch); server upload, pagination, replay
and diff; and hook restoration after a recording that raises.

## License

MIT © Aria Abbasi
