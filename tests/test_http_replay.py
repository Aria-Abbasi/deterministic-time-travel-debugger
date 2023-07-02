"""HTTP, secrets, and resolver replay through recorded transport payloads."""
from __future__ import annotations

import asyncio
import gzip
import io
import secrets
import socket

import httpx

from dtt.recorder.hooks import Recorder
from dtt.recorder.trace import TraceReader
from dtt.replayer.engine import replay, replay_async

URL = "https://api.example.test/v1/widgets"


def handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "application/json", "x-request-id": "req-123"},
        json={"requested": str(request.url), "items": [1, 2, 3]},
    )


def _client(headers=None) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), headers=headers or {})


def http_workload():
    headers = {"Authorization": "Bearer super-secret", "X-Trace": "abc"}
    with _client(headers) as client:
        response = client.get(URL, params={"page": 2})
        return {
            "status": response.status_code,
            "payload": response.json(),
            "request_id": response.headers.get("x-request-id"),
        }


def http_workload_offline():
    def deny(request: httpx.Request) -> httpx.Response:
        raise AssertionError("replay must not reach the transport")

    headers = {"Authorization": "Bearer super-secret", "X-Trace": "abc"}
    with httpx.Client(transport=httpx.MockTransport(deny), headers=headers) as client:
        response = client.get(URL, params={"page": 2})
        return {
            "status": response.status_code,
            "payload": response.json(),
            "request_id": response.headers.get("x-request-id"),
        }


def test_http_recording_redacts_authorization_and_replays(tmp_path):
    path = tmp_path / "http.dtt.gz"
    with Recorder(path, entry=http_workload):
        recorded = http_workload()

    with gzip.GzipFile(fileobj=io.BytesIO(path.read_bytes())) as handle:
        trace_text = handle.read().decode("utf-8")
    assert "super-secret" not in trace_text
    assert "Bearer" not in trace_text

    reader = TraceReader(path)
    assert [record["name"] for record in reader.records] == ["httpx.Client.send"]
    payload = reader.records[0]
    assert payload["kind"] == "http"
    assert payload["result"]["status"] == 200
    assert payload["result"]["headers"]["x-request-id"] == "req-123"
    assert "authorization" not in payload["args"][0]["headers"]
    assert replay(path, http_workload_offline) == recorded


async def async_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(201, json={"ok": True, "path": request.url.path})


async def async_http_workload():
    async with httpx.AsyncClient(transport=httpx.MockTransport(async_handler)) as client:
        response = await client.post("https://api.example.test/v1/items", content=b"payload")
        return {"status": response.status_code, "body": response.json()}


async def async_http_workload_offline():
    async def deny(request: httpx.Request) -> httpx.Response:
        raise AssertionError("replay must not reach the transport")

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as client:
        response = await client.post("https://api.example.test/v1/items", content=b"payload")
        return {"status": response.status_code, "body": response.json()}


def test_async_http_recording_replays_without_network(tmp_path):
    path = tmp_path / "async-http.dtt.gz"
    with Recorder(path, entry=async_http_workload):
        recorded = asyncio.run(async_http_workload())

    assert TraceReader(path).records[0]["kind"] == "http"
    assert asyncio.run(replay_async(path, async_http_workload_offline)) == recorded


def entropy_workload():
    return [
        secrets.token_hex(8),
        secrets.token_bytes(8).hex(),
        socket.gethostbyname("localhost"),
    ]


def test_secrets_and_resolver_replay_without_entropy_or_dns(tmp_path):
    path = tmp_path / "entropy.dtt.gz"
    with Recorder(path, entry=entropy_workload):
        recorded = entropy_workload()

    reader = TraceReader(path)
    assert [record["kind"] for record in reader.records] == ["secrets", "secrets", "socket"]
    assert replay(path, entropy_workload) == recorded
    assert replay(path, entropy_workload) == recorded
