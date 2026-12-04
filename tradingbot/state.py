"""Atomic JSON state persistence."""
from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Dict, Optional

STATE_VERSION = 1


class StateError(Exception):
    pass


class StateStore:
    """Persists one JSON document. ``path=None`` keeps it in memory (backtests)."""

    def __init__(self, path: Optional[str], durable: bool = True):
        self.path = path
        self.durable = durable  # fsync before the atomic rename (disable only in tests/benchmarks)
        self._mem: Optional[Dict[str, Any]] = None

    def load(self) -> Optional[Dict[str, Any]]:
        if self.path is None:
            return json.loads(json.dumps(self._mem)) if self._mem is not None else None
        if not os.path.exists(self.path):
            return None
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise StateError(
                "State file %s is unreadable (%s). Refusing to continue so no state is "
                "overwritten silently; fix or move the file." % (self.path, exc)
            )
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            raise StateError("State file %s has an unsupported format/version." % self.path)
        return data

    def save(self, data: Dict[str, Any]) -> None:
        data = dict(data)
        data["version"] = STATE_VERSION
        if self.path is None:
            self._mem = json.loads(json.dumps(data))
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=1, sort_keys=True)
                fh.flush()
                if self.durable:
                    os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
