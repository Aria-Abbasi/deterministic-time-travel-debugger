"""Command line interface: record, replay, inspect, diff, and serve."""
from __future__ import annotations

import importlib
import json
import logging
import os
from pathlib import Path
from typing import Any

import typer
import uvicorn

from dtt import __version__, configure_logging
from dtt.recorder.hooks import Recorder
from dtt.recorder.trace import TraceReader
from dtt.replayer.diff import diff_traces
from dtt.replayer.engine import replay

LOGGER = logging.getLogger("dtt.cli")
app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Record, replay, inspect, and diff deterministic execution traces.",
)


def _version(value: bool) -> None:
    if value:
        typer.echo(f"dtt {__version__}")
        raise typer.Exit()


def resolve_target(target: str) -> Any:
    """Resolve `package.module:qualname` (or a dotted path) to a callable."""
    if ":" in target:
        module_name, qualname = target.split(":", 1)
    else:
        module_name, _, qualname = target.rpartition(".")
    if not module_name or not qualname:
        raise typer.BadParameter("target must look like package.module:function")
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise typer.BadParameter(f"cannot import {module_name!r}: {exc}") from exc
    resolved: Any = module
    for part in qualname.split("."):
        if not hasattr(resolved, part):
            raise typer.BadParameter(f"{module_name!r} has no attribute {qualname!r}")
        resolved = getattr(resolved, part)
    if not callable(resolved):
        raise typer.BadParameter(f"{target} is not callable")
    return resolved


def _parse_arguments(raw: list[str] | None) -> list[Any]:
    values: list[Any] = []
    for item in raw or []:
        try:
            values.append(json.loads(item))
        except json.JSONDecodeError as exc:
            raise typer.BadParameter(f"--arg {item!r} is not valid JSON: {exc.msg}") from exc
    return values


@app.callback()
def main(
    version: bool = typer.Option(False, "--version", callback=_version, is_eager=True),
) -> None:
    """Entry point shared by every command."""
    configure_logging(os.environ.get("DTT_LOG_LEVEL", "INFO"))


@app.command()
def record(
    target: str = typer.Option(..., "--target", "-t", help="package.module:function to record"),
    out: Path = typer.Option(Path("trace.dtt.gz"), "--out", "-o", help="destination .dtt.gz file"),
    arg: list[str] = typer.Option([], "--arg", help="JSON-encoded positional argument; repeatable"),
    env_allowlist: str = typer.Option(
        "", "--env-allowlist", help="comma-separated env names copied into the header"
    ),
) -> None:
    """Run a function once and persist every captured input."""
    function = resolve_target(target)
    allowlist = [part.strip() for part in env_allowlist.split(",") if part.strip()] or None
    recorder = Recorder(out, entry=function, env_allowlist=allowlist)
    with recorder:
        result = function(*_parse_arguments(arg))
    typer.echo(f"recorded {recorder.record_count} calls to {out}")
    typer.echo(f"result: {result!r}")


@app.command(name="replay")
def replay_cmd(
    trace: Path = typer.Argument(..., help="trace file to replay"),
    target: str = typer.Option(..., "--target", "-t", help="package.module:function to replay"),
    arg: list[str] = typer.Option([], "--arg", help="JSON-encoded positional argument; repeatable"),
) -> None:
    """Replay a function, raising on the first divergence."""
    function = resolve_target(target)
    result = replay(trace, function, *_parse_arguments(arg))
    typer.echo(f"result: {result!r}")


@app.command()
def inspect(
    trace: Path = typer.Argument(..., help="trace file to inspect"),
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=500),
) -> None:
    """Print the header, digest, and first records of a trace."""
    reader = TraceReader(trace)
    entry = reader.entry
    typer.echo(f"entry:   {entry.get('module')}:{entry.get('qualname')}")
    typer.echo(f"created: {reader.created_at}")
    typer.echo(f"records: {len(reader.records)}  size: {reader.size_bytes} B  digest: {reader.digest[:16]}")
    typer.echo(f"kinds:   {reader.footer.get('kinds', {})}")
    for record in reader.records[:limit]:
        result = json.dumps(record["result"], ensure_ascii=False)
        typer.echo(
            f"{record['seq']:>4}  {record['kind']:<8} {record['name']:<28} "
            f"args={record['args_digest'][:12]}  result={result[:120]}"
        )


@app.command(name="diff")
def diff_cmd(
    left: Path = typer.Argument(..., help="first trace"),
    right: Path = typer.Argument(..., help="second trace"),
) -> None:
    """Compare two traces by sequence number."""
    result = diff_traces(left, right)
    typer.echo(f"identical: {result.identical}  first_divergence: {result.first_divergence}")
    typer.echo(f"left: {result.left_count} records  right: {result.right_count} records")
    for difference in result.differences:
        typer.echo(f"  seq {difference['seq']}: {difference['classification']}")
    if not result.identical:
        raise typer.Exit(code=1)


@app.command()
def serve(
    host: str = typer.Option(None, "--host", help="bind address (default DTT_HOST or 127.0.0.1)"),
    port: int = typer.Option(None, "--port", help="bind port (default DTT_PORT or 8040)"),
    trace_dir: Path = typer.Option(None, "--trace-dir", help="trace directory (default DTT_TRACE_DIR)"),
) -> None:
    """Serve the trace browser and HTTP API."""
    from dtt.server.app import create_app

    address = host or os.environ.get("DTT_HOST", "127.0.0.1")
    number = port or int(os.environ.get("DTT_PORT", "8040"))
    typer.echo(f"serving {trace_dir or os.environ.get('DTT_TRACE_DIR', 'traces')} on http://{address}:{number}")
    uvicorn.run(create_app(trace_dir), host=address, port=number)


if __name__ == "__main__":
    app()
