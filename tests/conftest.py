"""Shared fixtures for the dtt test suite."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dtt.recorder.hooks import Recorder
from dtt.server.app import create_app


@pytest.fixture()
def traces_dir(tmp_path: Path) -> Path:
    return tmp_path / "traces"


@pytest.fixture()
def client(traces_dir: Path) -> TestClient:
    with TestClient(create_app(traces_dir)) as test_client:
        yield test_client


@pytest.fixture()
def record_trace(tmp_path: Path) -> Callable[..., tuple[Path, Any]]:
    def _record(fn: Callable[..., Any], filename: str = "trace.dtt.gz") -> tuple[Path, Any]:
        path = tmp_path / filename
        with Recorder(path, entry=fn):
            value = fn()
        return path, value

    return _record
