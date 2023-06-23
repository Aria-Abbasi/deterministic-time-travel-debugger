"""Deterministic time-travel debugging for Python.

Public entry points live in `dtt.recorder` (capture) and `dtt.replayer`
(replay). This module only exposes the version and a small logging helper so
importing :mod:`dtt` never installs hooks or touches the filesystem.
"""
from __future__ import annotations

import logging
import os

__version__ = "0.3.0"
__all__ = ["__version__", "configure_logging"]


def configure_logging(level: str | None = None) -> None:
    """Configure process logging from an explicit level or `DTT_LOG_LEVEL`."""
    resolved = (level or os.environ.get("DTT_LOG_LEVEL", "INFO")).upper()
    logging.basicConfig(
        level=getattr(logging, resolved, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
