"""FastAPI trace browser, playback API, and server-rendered timeline.

Traces are stored as `.dtt.gz` files in `DTT_TRACE_DIR` (default `traces/`).
The index is rebuilt by scanning that directory, so the store survives process
restarts without a separate database. Uploads are validated end-to-end with
`TraceReader` before the bytes are written; a rejected upload never lands on
disk. The timeline at `/` is rendered on the server, with a small inline script
for the scrubber and inspector, so the release has no Node build step.
"""
from __future__ import annotations

import html
import importlib
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from dtt import __version__, configure_logging
from dtt.errors import CorruptTrace, TraceNotFound
from dtt.recorder.trace import TraceReader, trace_id
from dtt.replayer.diff import diff_traces
from dtt.replayer.engine import replay_and_compare

LOGGER = logging.getLogger("dtt.server")
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
DEFAULT_TRACE_DIR = "traces"
KIND_CLASSES = {
    "time": "kind-time",
    "datetime": "kind-datetime",
    "random": "kind-random",
    "uuid": "kind-uuid",
    "urandom": "kind-urandom",
    "secrets": "kind-urandom",
    "env": "kind-env",
    "http": "kind-http",
    "socket": "kind-socket",
}


FORBIDDEN_REPLAY_MODULES = frozenset(
    {"builtins", "os", "sys", "subprocess", "shutil", "importlib", "socket", "ctypes", "pickle"}
)

EMPTY_STAGE_HTML = (
    '<div class="empty"><strong>Select a trace to inspect its timeline.</strong></div>'
)


def utcnow_iso() -> str:
    """Current UTC timestamp; also the callable exercised by API replay tests."""
    return datetime.now(UTC).isoformat()


class TraceStore:
    """Durable trace directory with id validation and replay annotations."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def path(self, tid: str) -> Path:
        if not ID_PATTERN.match(tid):
            raise TraceNotFound(f"invalid trace id: {tid!r}")
        return self.root / f"{tid}.dtt.gz"

    def _summary(self, reader: TraceReader, tid: str) -> dict[str, Any]:
        return {
            "id": tid,
            "entry": reader.entry,
            "created_at": reader.created_at,
            "records": len(reader.records),
            "size_bytes": reader.size_bytes,
            "digest": reader.digest,
        }

    def list(self) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        summaries: list[dict[str, Any]] = []
        for path in sorted(self.root.glob("*.dtt.gz")):
            tid = trace_id(path)
            try:
                reader = TraceReader(path)
            except CorruptTrace as exc:
                LOGGER.warning("skipping unreadable trace %s: %s", path.name, exc)
                continue
            summaries.append(self._summary(reader, tid))
        return summaries

    def load(self, tid: str) -> TraceReader:
        path = self.path(tid)
        if not path.is_file():
            raise TraceNotFound(f"trace {tid!r} does not exist")
        return TraceReader(path)

    def save(self, filename: str, data: bytes, reader: TraceReader) -> dict[str, Any]:
        name = Path(filename).name
        if not name.endswith(".dtt.gz"):
            raise ValueError("trace files must end with .dtt.gz")
        tid = trace_id(name)
        if not ID_PATTERN.match(tid):
            raise ValueError("trace id may only contain letters, digits, dots, dashes and underscores")
        target = self.path(tid)
        if target.exists():
            raise FileExistsError(tid)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.upload")
        temporary.write_bytes(data)
        temporary.replace(target)
        LOGGER.info("trace.uploaded id=%s records=%d bytes=%d", tid, len(reader.records), len(data))
        return self._summary(reader, tid)

    def record_replay(self, tid: str, report: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {"at": utcnow_iso(), "report": report}
        target = self.root / f"{tid}.replay.json"
        temporary = target.with_name(f".{target.name}.tmp")
        temporary.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        temporary.replace(target)

    def last_replay(self, tid: str) -> dict[str, Any] | None:
        path = self.root / f"{tid}.replay.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            LOGGER.warning("ignoring unreadable replay annotation %s: %s", path.name, exc)
            return None


class ReplayRequest(BaseModel):
    """Optional override for the entry function used by `POST /api/replay/{id}`."""

    module: str | None = None
    qualname: str | None = None
    args: list[Any] = Field(default_factory=list)


def _load(store: TraceStore, tid: str) -> TraceReader:
    try:
        return store.load(tid)
    except TraceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CorruptTrace as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


REPLAY_ROOT = Path(os.environ.get("DTT_REPLAY_ROOT", ".")).resolve()


def _within_replay_root(module: Any) -> bool:
    """A replayable entry must live in a source file under the configured root.

    A denylist of dangerous module names always misses one (posix, nt, _posixsubprocess, runpy,
    code, pty ...), so the rule is structural: the module must have a file, and that file must be
    inside the replay root. Builtins and installed packages therefore cannot be replayed at all.
    """
    origin = getattr(module, "__file__", None)
    if not origin:
        return False
    try:
        return Path(origin).resolve().is_relative_to(REPLAY_ROOT)
    except (OSError, ValueError):
        return False


def _resolve(module_name: str | None, qualname: str | None) -> Any:
    if not module_name or not qualname:
        raise HTTPException(
            status_code=422, detail="trace entry is not importable; provide module and qualname"
        )
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"cannot import {module_name!r}: {exc}") from exc
    if module_name.split(".")[0] in FORBIDDEN_REPLAY_MODULES or not _within_replay_root(module):
        raise HTTPException(
            status_code=422,
            detail="entry module is builtin, an installed package, or outside the replay root",
        )
    target: Any = module
    for part in qualname.split("."):
        target = getattr(target, part, None)
        if target is None:
            raise HTTPException(status_code=422, detail=f"{module_name!r} has no attribute {qualname!r}")
    if not callable(target):
        raise HTTPException(status_code=422, detail=f"{module_name}:{qualname} is not callable")
    return target


def _summary(store: TraceStore, tid: str, reader: TraceReader) -> dict[str, Any]:
    first_ts = float(reader.records[0]["ts"]) if reader.records else None
    last_ts = float(reader.records[-1]["ts"]) if reader.records else None
    duration_ms = round((last_ts - first_ts) * 1000.0, 3) if first_ts is not None and last_ts is not None else 0.0
    annotation = store.last_replay(tid)
    report = (annotation or {}).get("report")
    divergence = None
    if report and not report.get("identical", True):
        divergence = {
            "identical": False,
            "error": report.get("error"),
            "divergence": report.get("divergence"),
            "first_difference_seq": (report.get("differences") or [{}])[0].get("seq"),
        }
    return {
        "id": tid,
        "entry": reader.entry,
        "created_at": reader.created_at,
        "records": len(reader.records),
        "size_bytes": reader.size_bytes,
        "digest": reader.digest,
        "kinds": reader.footer.get("kinds", {}),
        "duration_ms": duration_ms,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "divergence": divergence,
        "last_replay": (annotation or {}).get("at"),
    }


def _render_page(store: TraceStore, requested: str | None) -> str:
    traces = store.list()
    selected_id: str | None = None
    records: list[dict[str, Any]] = []
    selected: dict[str, Any] | None = None
    error = ""
    if requested:
        try:
            reader = store.load(requested)
            selected_id = requested
            records = reader.records
            selected = next((item for item in traces if item["id"] == requested), None)
            if selected is None:
                selected = {
                    "id": requested,
                    "entry": reader.entry,
                    "records": len(reader.records),
                    "created_at": reader.created_at,
                    "size_bytes": reader.size_bytes,
                }
        except (TraceNotFound, CorruptTrace) as exc:
            error = str(exc)
    elif traces:
        selected_id = traces[0]["id"]
        selected = traces[0]
        try:
            records = store.load(selected_id).records
        except (TraceNotFound, CorruptTrace) as exc:
            error = str(exc)
    rail = "".join(
        (
            f'<li><a class="trace{" active" if item["id"] == selected_id else ""}" '
            f'href="/?trace={quote(item["id"])}">'
            f'<span class="trace-id">{html.escape(item["id"])}</span>'
            f'<span class="trace-meta">{item["records"]} calls · {item["size_bytes"]} B</span></a></li>'
        )
        for item in traces
    )
    bands = "".join(
        (
            f'<button class="band {KIND_CLASSES.get(record["kind"], "kind-other")}" data-index="{index}" '
            f'aria-label="call {record["seq"]}: {html.escape(str(record["name"]))}" '
            f'title="#{record["seq"]} {html.escape(str(record["kind"]))} · {html.escape(str(record["name"]))}">'
            f'<span>{record["seq"]}</span></button>'
        )
        for index, record in enumerate(records[:400])
    )
    payload = json.dumps(records[:400], ensure_ascii=False).replace("</", "<\\/")
    entry = ""
    if selected:
        entry = f'{selected["entry"].get("module", "")}:{selected["entry"].get("qualname", "")}'
    stage = ""
    if selected_id:
        stage = f"""
        <div class="meta">
          <code>{html.escape(entry)}</code>
          <span>{len(records)} recorded calls</span>
          <span>{html.escape(str(selected.get("created_at", "")))}</span>
          <span>{selected.get("size_bytes", 0)} bytes</span>
        </div>
        <div class="timeline" role="listbox" aria-label="Recorded calls" data-trace-id="{html.escape(selected_id)}">
          {bands}
        </div>
        <div class="controls">
          <button id="prev" type="button">◀ previous</button>
          <span id="position">0 / {len(records)}</span>
          <button id="next" type="button">next ▶</button>
          <button id="copy" type="button">copy JSON</button>
        </div>
        <pre id="inspector" tabindex="0">No record selected.</pre>"""
    empty = "" if traces else """
      <div class="empty"><strong>No traces recorded yet.</strong>
      <p>Record one with <code>dtt record --target package.module:function --out traces/demo.dtt.gz</code>
      or upload a <code>.dtt.gz</code> file through <code>POST /api/traces</code>.</p></div>"""
    banner = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>dtt · trace timeline</title>
<style>
:root {{ color-scheme: dark; --bg:#0d1117; --panel:#161b22; --line:#30363d; --ink:#e6edf3; --muted:#8b949e; --accent:#58a6ff; }}
* {{ box-sizing: border-box; }}
body {{ margin:0; background:var(--bg); color:var(--ink); font:14px/1.5 ui-sans-serif, system-ui, sans-serif; }}
header {{ padding:20px 24px; border-bottom:1px solid var(--line); display:flex; justify-content:space-between; gap:16px; flex-wrap:wrap; }}
h1 {{ margin:0; font-size:18px; letter-spacing:.02em; }}
header p {{ margin:4px 0 0; color:var(--muted); }}
.layout {{ display:grid; grid-template-columns:260px minmax(0,1fr); min-height:calc(100vh - 78px); }}
aside {{ border-right:1px solid var(--line); background:var(--panel); padding:16px; overflow:auto; }}
aside h2 {{ font-size:11px; text-transform:uppercase; letter-spacing:.12em; color:var(--muted); margin:0 0 10px; }}
ul {{ list-style:none; margin:0; padding:0; display:grid; gap:8px; }}
.trace {{ display:block; padding:10px; border:1px solid var(--line); border-radius:8px; color:var(--ink); text-decoration:none; }}
.trace.active, .trace:hover {{ border-color:var(--accent); background:#1f6feb22; }}
.trace-id {{ display:block; font-weight:600; overflow-wrap:anywhere; }}
.trace-meta {{ display:block; color:var(--muted); font-size:12px; }}
.stage {{ padding:20px 24px; min-width:0; }}
.meta {{ display:flex; gap:16px; flex-wrap:wrap; color:var(--muted); margin-bottom:14px; }}
.meta code {{ color:var(--ink); }}
.timeline {{ display:flex; gap:2px; min-height:64px; padding:10px; border:1px solid var(--line); border-radius:10px; background:#010409; overflow-x:auto; }}
.band {{ flex:1 0 22px; min-width:22px; height:44px; border:1px solid #0000; border-radius:4px; color:#04121f; font-weight:700; cursor:pointer; padding:0; }}
.band span {{ font-size:10px; opacity:.85; }}
.band.selected {{ outline:2px solid var(--accent); outline-offset:1px; }}
.kind-time {{ background:#79c0ff; }} .kind-datetime {{ background:#56d4dd; }} .kind-random {{ background:#d2a8ff; }}
.kind-uuid {{ background:#ffa657; }} .kind-urandom {{ background:#f2cc60; }} .kind-env {{ background:#7ee787; }}
.kind-http {{ background:#ff7b72; }} .kind-socket {{ background:#a5d6ff; }} .kind-other {{ background:#8b949e; }}
.controls {{ display:flex; align-items:center; gap:10px; margin:14px 0; flex-wrap:wrap; }}
.controls button {{ background:var(--panel); color:var(--ink); border:1px solid var(--line); border-radius:6px; padding:6px 10px; cursor:pointer; }}
.controls button:hover {{ border-color:var(--accent); }}
#position {{ color:var(--muted); min-width:80px; }}
#inspector {{ background:#010409; border:1px solid var(--line); border-radius:10px; padding:14px; min-height:260px; max-height:52vh; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere; font:12px/1.55 ui-monospace, SFMono-Regular, Menlo, monospace; }}
.empty {{ border:1px dashed var(--line); border-radius:10px; padding:20px; color:var(--muted); }}
.error {{ color:#ff7b72; margin:0 0 14px; }}
footer {{ padding:12px 24px; border-top:1px solid var(--line); color:var(--muted); font-size:12px; }}
@media (max-width: 760px) {{ .layout {{ grid-template-columns:1fr; }} aside {{ border-right:0; border-bottom:1px solid var(--line); }} }}
</style>
</head>
<body>
<header>
  <div><h1>Trace timeline</h1><p>Recorded inputs served back in call order. Use ← and → to scrub.</p></div>
  <div class="meta"><span>{len(traces)} trace(s)</span><span>dtt {__version__}</span></div>
</header>
<main class="layout">
  <aside><h2>Traces</h2><ul>{rail}</ul>{empty}</aside>
  <section class="stage">
    {banner}
    {stage if selected_id else EMPTY_STAGE_HTML}
  </section>
</main>
<footer>Server-rendered timeline · JSON API under <code>/api</code> · no client build step</footer>
<script type="application/json" id="record-data">{payload}</script>
<script>
(() => {{
  const records = JSON.parse(document.getElementById("record-data").textContent || "[]");
  const inspector = document.getElementById("inspector");
  const position = document.getElementById("position");
  const bands = Array.from(document.querySelectorAll(".band"));
  const prev = document.getElementById("prev");
  const next = document.getElementById("next");
  const copy = document.getElementById("copy");
  if (!inspector) return;
  let index = records.length ? 0 : -1;
  function show(nextIndex) {{
    if (!records.length) return;
    index = (nextIndex + records.length) % records.length;
    const record = records[index];
    inspector.textContent = JSON.stringify(record, null, 2);
    if (position) position.textContent = (index + 1) + " / " + records.length;
    bands.forEach((band, i) => {{
      band.classList.toggle("selected", i === index);
      band.setAttribute("aria-selected", i === index ? "true" : "false");
    }});
  }}
  bands.forEach((band) => band.addEventListener("click", () => show(Number(band.dataset.index))));
  if (prev) prev.addEventListener("click", () => show(index - 1));
  if (next) next.addEventListener("click", () => show(index + 1));
  if (copy) copy.addEventListener("click", async () => {{
    try {{ await navigator.clipboard.writeText(inspector.textContent); copy.textContent = "copied"; }}
    catch (error) {{ inspector.focus(); copy.textContent = "select and copy"; }}
    setTimeout(() => {{ copy.textContent = "copy JSON"; }}, 1200);
  }});
  document.addEventListener("keydown", (event) => {{
    if (event.key === "ArrowRight") {{ event.preventDefault(); show(index + 1); }}
    if (event.key === "ArrowLeft") {{ event.preventDefault(); show(index - 1); }}
    if (event.key === "Home") {{ event.preventDefault(); show(0); }}
    if (event.key === "End") {{ event.preventDefault(); show(records.length - 1); }}
  }});
  show(0);
}})();
</script>
</body>
</html>"""


def create_app(trace_dir: str | Path | None = None) -> FastAPI:
    """Build the FastAPI application rooted at a trace directory."""
    configure_logging()
    store = TraceStore(trace_dir or os.environ.get("DTT_TRACE_DIR", DEFAULT_TRACE_DIR))
    application = FastAPI(title="Deterministic Time-Travel Debugger", version=__version__)
    application.state.store = store

    @application.get("/", response_class=HTMLResponse)
    def timeline(trace: str | None = Query(default=None)) -> HTMLResponse:
        return HTMLResponse(_render_page(store, trace))

    @application.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "time": utcnow_iso(), "traces": len(store.list())}

    @application.get("/api/traces")
    def list_traces() -> dict[str, Any]:
        traces = store.list()
        return {"traces": traces, "count": len(traces)}

    @application.post("/api/traces", status_code=201)
    async def upload_trace(file: UploadFile = File(...)) -> JSONResponse:
        filename = Path(file.filename or "").name
        if not filename.endswith(".dtt.gz"):
            raise HTTPException(status_code=400, detail="expected a .dtt.gz trace file")
        data = bytearray()
        while True:
            chunk = await file.read(64 * 1024)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="trace exceeds the 8 MiB upload limit")
        try:
            reader = TraceReader.from_bytes(bytes(data), source=filename)
            summary = store.save(filename, bytes(data), reader)
        except CorruptTrace as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=f"trace {exc.args[0]!r} already exists") from exc
        return JSONResponse(status_code=201, content={"trace": summary})

    @application.get("/api/traces/{tid}/records")
    def trace_records(
        tid: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
        kind: str | None = Query(default=None),
    ) -> dict[str, Any]:
        reader = _load(store, tid)
        filtered = [record for record in reader.records if kind is None or record["kind"] == kind]
        page = filtered[offset : offset + limit]
        return {
            "trace_id": tid,
            "total": len(filtered),
            "offset": offset,
            "limit": limit,
            "kind": kind,
            "records": page,
        }

    @application.get("/api/traces/{tid}/summary")
    def trace_summary(tid: str) -> dict[str, Any]:
        return _summary(store, tid, _load(store, tid))

    @application.post("/api/replay/{tid}")
    def replay_trace(tid: str, request: ReplayRequest | None = None) -> dict[str, Any]:
        reader = _load(store, tid)
        payload = request or ReplayRequest()
        entry = reader.entry
        module = entry.get("module") or ""
        qualname = entry.get("qualname") or ""
        # The trace header is the only source of truth for what may be replayed. Accepting a
        # module from the request body turned this endpoint into a remote code execution surface
        # (builtins:eval was reachable).
        if module.split(".")[0] in FORBIDDEN_REPLAY_MODULES:
            raise HTTPException(status_code=422, detail="entry module is not replayable")
        target = _resolve(module, qualname)
        report = replay_and_compare(store.path(tid), target, *payload.args)
        document = report.to_dict()
        store.record_replay(tid, document)
        LOGGER.info("trace.replayed id=%s identical=%s consumed=%d", tid, report.identical, report.consumed)
        return document

    @application.get("/api/diff")
    def compare(a: str = Query(...), b: str = Query(...)) -> dict[str, Any]:
        if not store.path(a).is_file() or not store.path(b).is_file():
            raise HTTPException(status_code=404, detail="both traces must exist")
        try:
            return diff_traces(store.path(a), store.path(b)).to_dict()
        except CorruptTrace as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return application


app = create_app()
