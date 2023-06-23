"""Patch registry for every nondeterministic source dtt understands.

`HookInstaller` swaps module attributes (and datetime class aliases) for
wrappers that route through a provider. A recorder provider calls the real
implementation and stores the result; a replay provider returns the stored
result without touching the real clock, RNG, resolver, or network.

Datetime aliasing pitfall: `from datetime import datetime` binds the class
itself, so patching `datetime.datetime` alone is not enough. The installer
walks every module namespace and swaps attributes that reference the exact
datetime class, then restores them on exit. Aliases created inside function
locals after installation still point at the real class; prefer
`datetime.datetime.now()` in code you intend to record.
"""
from __future__ import annotations

import base64
import datetime as dt_mod
import logging
import os
import random
import secrets
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from dtt.errors import RecorderError
from dtt.recorder.trace import TraceWriter

LOGGER = logging.getLogger("dtt.hooks")

HTTP_BODY_LIMIT = int(os.environ.get("DTT_HTTP_BODY_LIMIT", str(64 * 1024)))
MAX_RECORDED_HEADERS = 32
_SKIP_ALIAS_MODULES = frozenset({"datetime", "dtt.recorder.hooks"})
_INSTALL_LOCK = threading.RLock()
_ACTIVE_INSTALLER: HookInstaller | None = None
_ACTIVE_PROVIDER: Any = None

_REAL_TIME = time.time
_ORIGINALS: dict[str, Any] = {
    "time": {name: getattr(time, name) for name in ("time", "time_ns", "monotonic", "perf_counter", "sleep")},
    "datetime": dt_mod.datetime,
    "random_funcs": {
        name: getattr(random, name)
        for name in ("random", "randint", "choice", "shuffle", "uniform", "sample", "randrange", "getrandbits")
    },
    "random_class": random.Random,
    "urandom": os.urandom,
    "getenv": os.getenv,
    "environ_getitem": type(os.environ).__getitem__,
    "uuid4": uuid.uuid4,
    "token_hex": secrets.token_hex,
    "token_bytes": secrets.token_bytes,
    "gethostbyname": socket.gethostbyname,
    "client_send": httpx.Client.send,
    "async_client_send": httpx.AsyncClient.send,
}


def _freeze(value: Any, depth: int = 0) -> Any:
    """Copy argument containers so a mutation later in the call cannot rewrite history."""
    if depth > 4:
        return value
    if isinstance(value, list):
        return [_freeze(item, depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_freeze(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return {key: _freeze(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return {_freeze(item, depth + 1) for item in value}
    return value


def _provider() -> Any:
    return _ACTIVE_PROVIDER


RECORDABLE_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "content-type",
        "user-agent",
        "x-request-id",
        "x-correlation-id",
    }
)


def _safe_headers(headers: Any) -> dict[str, str]:
    """Record only an allowlisted header set.

    A denylist loses to the next vendor prefix (X-Api-Key, X-Amz-Security-Token, ...), so anything
    that is not explicitly safe is dropped rather than merely masked.
    """
    recorded: dict[str, str] = {}
    for key, value in headers.items():
        lowered = key.lower()
        if lowered not in RECORDABLE_HEADERS:
            continue
        if len(recorded) >= MAX_RECORDED_HEADERS:
            break
        recorded[lowered] = value
    return recorded


def _request_payload(request: httpx.Request) -> dict[str, Any]:
    try:
        body = bytes(request.content or b"")
    except Exception:
        body = b""
    return {
        "method": request.method,
        "url": str(request.url),
        "headers": _safe_headers(request.headers),
        "body_b64": base64.b64encode(body[:HTTP_BODY_LIMIT]).decode("ascii"),
        "body_truncated": len(body) > HTTP_BODY_LIMIT,
    }


def _response_payload(response: httpx.Response, stream: bool) -> dict[str, Any]:
    body = b""
    if not stream:
        try:
            body = bytes(response.content or b"")
        except Exception:
            body = b""
    return {
        "status": response.status_code,
        "headers": _safe_headers(response.headers),
        "body_b64": base64.b64encode(body[:HTTP_BODY_LIMIT]).decode("ascii"),
        "body_truncated": len(body) > HTTP_BODY_LIMIT,
        "url": str(response.url),
        "reason_phrase": response.reason_phrase,
    }


def _recorded_response(payload: dict[str, Any], request: httpx.Request) -> httpx.Response:
    """Rebuild an httpx.Response from a recorded payload without I/O."""
    headers = {
        key: value
        for key, value in (payload.get("headers") or {}).items()
        if key.lower() not in {"content-encoding", "content-length", "transfer-encoding"}
    }
    body = base64.b64decode(payload.get("body_b64") or "")
    return httpx.Response(int(payload["status"]), headers=headers, content=body, request=request)


class _RecordingDatetime(dt_mod.datetime):
    """Datetime subclass whose classmethods are interception points."""

    @classmethod
    def now(cls, tz: Any = None) -> dt_mod.datetime:
        provider = _provider()
        args = [None if tz is None else str(tz)]
        if provider is None:
            return _ORIGINALS["datetime"].now(tz=tz)
        return provider.call(
            "datetime",
            "datetime.now",
            args,
            lambda: _run_suppressed(lambda: _ORIGINALS["datetime"].now(tz=tz)),
        )

    @classmethod
    def utcnow(cls) -> dt_mod.datetime:
        provider = _provider()
        if provider is None:
            return _ORIGINALS["datetime"].utcnow()
        return provider.call(
            "datetime",
            "datetime.utcnow",
            [],
            lambda: _run_suppressed(_ORIGINALS["datetime"].utcnow),
        )

    @classmethod
    def today(cls) -> dt_mod.datetime:
        provider = _provider()
        if provider is None:
            return _ORIGINALS["datetime"].today()
        return provider.call(
            "datetime",
            "datetime.today",
            [],
            lambda: _run_suppressed(_ORIGINALS["datetime"].today),
        )


class _RecordingRandom(_ORIGINALS["random_class"]):
    """Random subclass installed while recording so new instances are captured too."""

    def _dispatch(self, name: str, args: tuple[Any, ...], run: Callable[[], Any]) -> Any:
        provider = _provider()
        if provider is None:
            return run()
        return provider.call("random", f"random.Random.{name}", _freeze(list(args)), run)

    def random(self) -> float:
        return self._dispatch("random", (), lambda: _ORIGINALS["random_class"].random(self))

    def randint(self, a: int, b: int) -> int:
        return self._dispatch("randint", (a, b), lambda: _ORIGINALS["random_class"].randint(self, a, b))

    def choice(self, seq: Any) -> Any:
        return self._dispatch("choice", (seq,), lambda: _ORIGINALS["random_class"].choice(self, seq))

    def uniform(self, a: float, b: float) -> float:
        return self._dispatch("uniform", (a, b), lambda: _ORIGINALS["random_class"].uniform(self, a, b))

    def sample(self, population: Any, k: int, **kwargs: Any) -> list[Any]:
        return self._dispatch(
            "sample", (population, k), lambda: _ORIGINALS["random_class"].sample(self, population, k, **kwargs)
        )

    def randrange(self, start: int, stop: int | None = None, step: int = 1) -> int:
        return self._dispatch(
            "randrange", (start, stop, step), lambda: _ORIGINALS["random_class"].randrange(self, start, stop, step)
        )

    def getrandbits(self, k: int) -> int:
        return self._dispatch("getrandbits", (k,), lambda: _ORIGINALS["random_class"].getrandbits(self, k))

    def shuffle(self, x: list[Any]) -> None:
        if _provider() is None:
            return _ORIGINALS["random_class"].shuffle(self, x)
        before = list(x)

        def run() -> list[Any]:
            _ORIGINALS["random_class"].shuffle(self, x)
            return list(x)

        ordered = self._dispatch("shuffle", (before,), run)
        x[:] = list(ordered)
        return None


def _clock_wrapper(name: str) -> Callable[..., Any]:
    real = _ORIGINALS["time"][name]

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        provider = _provider()
        if provider is None:
            return real(*args, **kwargs)
        return provider.call("time", f"time.{name}", _freeze(list(args)), lambda: real(*args, **kwargs))

    wrapper.__name__ = f"recorded_time_{name}"
    return wrapper


def _random_wrapper(name: str) -> Callable[..., Any]:
    real = _ORIGINALS["random_funcs"][name]

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        provider = _provider()
        if provider is None:
            return real(*args, **kwargs)
        return provider.call("random", f"random.{name}", _freeze(list(args)), lambda: real(*args, **kwargs))

    wrapper.__name__ = f"recorded_random_{name}"
    return wrapper


def _shuffle_wrapper(sequence: list[Any], *args: Any, **kwargs: Any) -> None:
    provider = _provider()
    real = _ORIGINALS["random_funcs"]["shuffle"]
    if provider is None:
        return real(sequence, *args, **kwargs)
    before = list(sequence)

    def run() -> list[Any]:
        real(sequence, *args, **kwargs)
        return list(sequence)

    ordered = provider.call("random", "random.shuffle", [before], run)
    sequence[:] = list(ordered)
    return None


def _urandom_wrapper(size: int) -> bytes:
    provider = _provider()
    if provider is None:
        return _ORIGINALS["urandom"](size)
    return provider.call("urandom", "os.urandom", [size], lambda: _ORIGINALS["urandom"](size))


def _token_hex_wrapper(nbytes: int | None = None) -> str:
    provider = _provider()
    if provider is None:
        return _ORIGINALS["token_hex"](nbytes)
    return provider.call("secrets", "secrets.token_hex", [nbytes], lambda: _ORIGINALS["token_hex"](nbytes))


def _token_bytes_wrapper(nbytes: int | None = None) -> bytes:
    provider = _provider()
    if provider is None:
        return _ORIGINALS["token_bytes"](nbytes)
    return provider.call("secrets", "secrets.token_bytes", [nbytes], lambda: _ORIGINALS["token_bytes"](nbytes))


def _uuid4_wrapper() -> uuid.UUID:
    provider = _provider()
    if provider is None:
        return _ORIGINALS["uuid4"]()
    return provider.call("uuid", "uuid.uuid4", [], _ORIGINALS["uuid4"])


def _gethostbyname_wrapper(host: str) -> str:
    provider = _provider()
    if provider is None:
        return _ORIGINALS["gethostbyname"](host)
    return provider.call(
        "socket", "socket.gethostbyname", [host], lambda: _ORIGINALS["gethostbyname"](host)
    )


def _getenv_wrapper(key: str, default: Any = None) -> Any:
    provider = _provider()

    def run() -> Any:
        try:
            return _ORIGINALS["environ_getitem"](os.environ, key)
        except KeyError:
            return default

    if provider is None:
        return run()
    return provider.call("env", "getenv", [key, default], run)


def _environ_getitem_wrapper(environ: Any, key: str) -> str:
    provider = _provider()
    if provider is None:
        return _ORIGINALS["environ_getitem"](environ, key)
    return provider.call(
        "env", "environ.__getitem__", [key], lambda: _ORIGINALS["environ_getitem"](environ, key)
    )


def _client_send_wrapper(client: Any, request: httpx.Request, *args: Any, **kwargs: Any) -> httpx.Response:
    provider = _provider()
    if provider is None:
        return _ORIGINALS["client_send"](client, request, *args, **kwargs)
    payload = _request_payload(request)

    def run() -> dict[str, Any]:
        return _response_payload(_ORIGINALS["client_send"](client, request, *args, **kwargs), False)

    recorded = provider.call("http", "httpx.Client.send", [payload], run)
    if isinstance(recorded, httpx.Response):
        return recorded
    return _recorded_response(recorded, request)


async def _async_client_send_wrapper(
    client: Any, request: httpx.Request, *args: Any, **kwargs: Any
) -> httpx.Response:
    provider = _provider()
    if provider is None:
        return await _ORIGINALS["async_client_send"](client, request, *args, **kwargs)
    payload = _request_payload(request)

    async def run() -> dict[str, Any]:
        response = await _ORIGINALS["async_client_send"](client, request, *args, **kwargs)
        return _response_payload(response, False)

    recorded = await provider.call_async("http", "httpx.AsyncClient.send", [payload], run)
    if isinstance(recorded, httpx.Response):
        return recorded
    return _recorded_response(recorded, request)


_TIME_WRAPPERS = {name: _clock_wrapper(name) for name in ("time", "time_ns", "monotonic", "perf_counter")}
_RANDOM_WRAPPERS = {name: _random_wrapper(name) for name in _ORIGINALS["random_funcs"] if name != "shuffle"}
_RANDOM_WRAPPERS["shuffle"] = _shuffle_wrapper


def _noop_sleep(_seconds: float) -> None:
    """Replay must not wait: recorded clock values are returned directly."""
    return None


@dataclass
class _Patch:
    target: Any
    attribute: str
    original: Any
    replacement: Any


class HookInstaller:
    """Install and restore every supported interception point exactly once."""

    def __init__(self, provider: Any, *, noop_sleep: bool = False) -> None:
        self._provider = provider
        self._noop_sleep = noop_sleep
        self._patches: list[_Patch] = []
        self._installed = False

    @property
    def installed(self) -> bool:
        return self._installed

    def install(self) -> HookInstaller:
        global _ACTIVE_INSTALLER, _ACTIVE_PROVIDER
        with _INSTALL_LOCK:
            if _ACTIVE_INSTALLER is not None:
                raise RecorderError("another dtt hook installer is already active")
            if _ACTIVE_PROVIDER is not None:
                raise RecorderError("nondeterministic sources are already patched")
            _ACTIVE_PROVIDER = self._provider
            self._installed = True
            try:
                self._apply()
            except Exception:
                self._restore_all()
                _ACTIVE_PROVIDER = None
                self._installed = False
                raise
            _ACTIVE_INSTALLER = self
            LOGGER.debug("installed %d nondeterministic hooks", len(self._patches))
            return self

    def uninstall(self) -> None:
        global _ACTIVE_INSTALLER, _ACTIVE_PROVIDER
        with _INSTALL_LOCK:
            try:
                if self._installed:
                    self._restore_all()
            finally:
                self._installed = False
                if _ACTIVE_INSTALLER is self:
                    _ACTIVE_INSTALLER = None
                if _ACTIVE_PROVIDER is self._provider:
                    _ACTIVE_PROVIDER = None

    def _swap(self, target: Any, attribute: str, expected: Any, replacement: Any) -> None:
        current = getattr(target, attribute)
        if current is not expected:
            raise RecorderError(
                f"{getattr(target, '__name__', target)!r}.{attribute} was already patched by another party"
            )
        setattr(target, attribute, replacement)
        self._patches.append(_Patch(target, attribute, expected, replacement))

    def _apply(self) -> None:
        for name, wrapper in _TIME_WRAPPERS.items():
            self._swap(time, name, _ORIGINALS["time"][name], wrapper)
        if self._noop_sleep:
            self._swap(time, "sleep", _ORIGINALS["time"]["sleep"], _noop_sleep)
        self._swap(dt_mod, "datetime", _ORIGINALS["datetime"], _RecordingDatetime)
        for module_name, module in list(sys.modules.items()):
            if module is None or module_name in _SKIP_ALIAS_MODULES:
                continue
            namespace = getattr(module, "__dict__", None)
            if not isinstance(namespace, dict):
                continue
            for attribute, value in list(namespace.items()):
                if value is _ORIGINALS["datetime"]:
                    self._swap(module, attribute, _ORIGINALS["datetime"], _RecordingDatetime)
        for name, wrapper in _RANDOM_WRAPPERS.items():
            self._swap(random, name, _ORIGINALS["random_funcs"][name], wrapper)
        self._swap(random, "Random", _ORIGINALS["random_class"], _RecordingRandom)
        self._swap(os, "urandom", _ORIGINALS["urandom"], _urandom_wrapper)
        self._swap(secrets, "token_hex", _ORIGINALS["token_hex"], _token_hex_wrapper)
        self._swap(secrets, "token_bytes", _ORIGINALS["token_bytes"], _token_bytes_wrapper)
        self._swap(uuid, "uuid4", _ORIGINALS["uuid4"], _uuid4_wrapper)
        self._swap(socket, "gethostbyname", _ORIGINALS["gethostbyname"], _gethostbyname_wrapper)
        self._swap(os, "getenv", _ORIGINALS["getenv"], _getenv_wrapper)
        self._swap(type(os.environ), "__getitem__", _ORIGINALS["environ_getitem"], _environ_getitem_wrapper)
        self._swap(httpx.Client, "send", _ORIGINALS["client_send"], _client_send_wrapper)
        self._swap(httpx.AsyncClient, "send", _ORIGINALS["async_client_send"], _async_client_send_wrapper)

    def _restore_all(self) -> None:
        while self._patches:
            patch = self._patches.pop()
            try:
                if getattr(patch.target, patch.attribute) is patch.replacement:
                    setattr(patch.target, patch.attribute, patch.original)
            except (AttributeError, TypeError):
                LOGGER.warning("could not restore %s.%s", patch.target, patch.attribute)


_SCOPE_EXEMPT_KINDS = frozenset({"http"})
_NESTED_STATE = threading.local()


def _nested_depth() -> int:
    return getattr(_NESTED_STATE, "depth", 0)


def _run_suppressed(run: Callable[[], Any]) -> Any:
    """Run a wrapped source without recording the entropy its own implementation reads.

    datetime.today() reads time.time() in C before it can answer. That read is an implementation
    detail of today(), not an independent input of the tracee, and replay never performs it, so
    recording it would desynchronise the two passes.
    """
    _NESTED_STATE.depth = _nested_depth() + 1
    try:
        return run()
    finally:
        _NESTED_STATE.depth = _nested_depth() - 1
_HOOK_PLUMBING = frozenset({"dtt.recorder.hooks", "dtt.replayer.engine"})
_RUNTIME_MODULES = frozenset(
    set(sys.stdlib_module_names)
    | {"httpx", "httpcore", "anyio", "starlette", "fastapi", "uvicorn", "h11", "sniffio"}
)
_ACTIVE_SCOPE: frozenset[str] | None = None
_SCOPE_LOCK = threading.RLock()


def is_scope_exempt(kind: str) -> bool:
    """Protocol level sources (HTTP) are always captured: their call site is never the tracee."""
    return kind in _SCOPE_EXEMPT_KINDS


def set_scope(modules: Any) -> None:
    """Restrict capture to the given module namespaces.

    Nothing is more damaging to a trace than recording entropy that belongs to the runtime
    rather than the tracee: the event loop, the HTTP library and uuid.uuid4 all read clocks or
    pull entropy on their own schedule, and they do it a different number of times on replay.
    Capture is therefore limited to code executing in the recorded module.
    """
    global _ACTIVE_SCOPE
    with _SCOPE_LOCK:
        _ACTIVE_SCOPE = None if not modules else frozenset(name for name in modules if name)


def current_scope() -> frozenset[str] | None:
    return _ACTIVE_SCOPE


def caller_in_scope() -> bool:
    """True when the frame that reached the hook belongs to a scoped module."""
    scope = _ACTIVE_SCOPE
    if not scope:
        return True
    frame = sys._getframe(2)
    hops = 0
    while frame is not None and hops < 12:
        module = frame.f_globals.get("__name__", "")
        hops += 1
        if module in _HOOK_PLUMBING:
            frame = frame.f_back
            continue
        for name in scope:
            if (
                module == name
                or module.startswith(name + ".")
                or name.endswith("." + module)
                or module.endswith("." + name)
            ):
                return True
        top = module.split(".")[0]
        # A clock read driven by the standard library or by a third-party runtime belongs to that
        # library, not to the tracee, even when the tracee is further up the stack. Application
        # helper modules are not in either set, so their reads keep climbing to the tracee frame.
        if top in _RUNTIME_MODULES:
            return False
        frame = frame.f_back
    return False


class Recorder:
    """Context manager that writes every captured input to a trace."""

    def __init__(
        self,
        path: Any,
        entry: Any,
        env_allowlist: Any = None,
        scope_modules: Any = None,
    ) -> None:
        self.writer = TraceWriter(path, entry=entry, env_allowlist=env_allowlist)
        self._installer = HookInstaller(self)
        self._active = False
        if scope_modules is not None:
            self._scope = frozenset(scope_modules)
        else:
            module = getattr(entry, "__module__", "") if not isinstance(entry, dict) else ""
            self._scope = frozenset({module}) if module else frozenset()

    @property
    def path(self) -> Any:
        return self.writer.path

    @property
    def record_count(self) -> int:
        return len(self.writer.records)

    @property
    def footer(self) -> dict[str, Any] | None:
        return self.writer.footer

    def call(self, kind: str, name: str, args: Any, run: Callable[[], Any]) -> Any:
        if _nested_depth() or (not is_scope_exempt(kind) and not caller_in_scope()):
            return run()
        result = run()
        self.writer.append(kind, name, args, result)
        return result

    async def call_async(self, kind: str, name: str, args: Any, run: Callable[[], Any]) -> Any:
        if not is_scope_exempt(kind) and not caller_in_scope():
            return await run()
        result = await run()
        self.writer.append(kind, name, args, result)
        return result

    def __enter__(self) -> Recorder:
        set_scope(self._scope)
        try:
            self._installer.install()
        except Exception:
            self.writer.close()
            raise
        self._active = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            self._installer.uninstall()
        finally:
            self.writer.close()
            self._active = False
            set_scope(None)
        return False
