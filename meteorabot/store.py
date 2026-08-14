from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class Store:
    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        self._load()

    def _load(self) -> None:
        if self._path.exists():
            try:
                self._data = json.loads(self._path.read_text())
            except (json.JSONDecodeError, OSError):
                self._data = {}

    def _save(self) -> None:
        try:
            disk: dict[str, Any] = {}
            if self._path.exists():
                try:
                    disk = json.loads(self._path.read_text())
                except (json.JSONDecodeError, OSError):
                    disk = {}
            for k, v in self._data.items():
                disk[k] = v
            self._data = disk
            self._path.write_text(json.dumps(disk, indent=2))
        except OSError as exc:
            logger.warning("could not persist state: %s", exc)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = value
            self._save()

    def positions_state(self) -> dict:
        return self.get("positions", {})

    def set_position_state(self, position_address: str, state: dict) -> None:
        with self._lock:
            positions = self._data.setdefault("positions", {})
            positions[position_address] = state
            self._save()

    def arming_state(self) -> dict:
        return self.get("arming", {})

    def set_arming(self, key: str, value: bool) -> None:
        with self._lock:
            arming = self._data.setdefault("arming", {})
            arming[key] = value
            self._save()

    def record_execution(self, record: dict) -> None:
        """Append an execution-intent/result record to the self-diagnosis ledger."""
        with self._lock:
            log = self._data.setdefault("exec_log", [])
            log.append(record)
            self._data["exec_log"] = log[-500:]  # bounded
            self._save()

    def exec_log(self) -> list[dict]:
        return list(self.get("exec_log", []) or [])

    def add_finding(self, finding: dict) -> None:
        """Record a reconciliation finding (self-diagnosis) for code tracing."""
        with self._lock:
            findings = self._data.setdefault("findings", [])
            findings.append(finding)
            self._data["findings"] = findings[-300:]  # bounded
            self._save()

    def findings(self) -> list[dict]:
        return list(self.get("findings", []) or [])