"""Durable recovery intent, keyed by server incarnation and stable pane ID.

Coordinates are display data. Every removed intent receives an explicit terminal
resolution in the same atomic write; unrelated servers are preserved verbatim.
Mutations run under the recovery engine's file lock.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from recovery_plan import RecoveryPlanError, TOOL_TAGS, normalize_plan, session_identity
from recovery_snapshot import atomic_json


# These names occur in valid pending files written before the adapters were removed.
STORED_TOOLS = TOOL_TAGS.keys() | {"cursor", "opencode", "qwen"}


class RecoveryStateError(RecoveryPlanError):
    pass


def pane_key(item: dict) -> tuple[str, str, str]:
    return (str(item.get("socket_path", "")), str(item.get("server_pid", "")),
            str(item.get("pane_id") or "coordinate:" + item["target"]))


def recovery_id(item: dict) -> str:
    identity = session_identity(item)
    value = (*pane_key(item), identity.tool, identity.store, identity.sid or item["command"])
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()[:16]


def pending_agy_intent(by_pane: dict, pane: tuple[str, str, str], binding: dict) -> dict | None:
    """Return the confirmed target only for the same live pane and conversation."""
    prior = by_pane.get(pane)
    if (prior is None or not all(pane) or not prior.get("pane_id")
            or binding["tool"] != "agy" or prior["tool"] != "agy"
            or binding["kind"] != "resume" or prior["kind"] != "resume"
            or not binding.get("sid") or prior.get("sid") != binding["sid"]):
        return None
    for key in ("cwd", "agy_home"):
        expected, observed = Path(prior.get(key, "")), Path(binding.get(key, ""))
        if not expected.is_absolute() or not observed.is_absolute() or expected.resolve() != observed.resolve():
            return None
    return prior


class PendingStore:
    def __init__(self, path: Path, max_age: float, server: tuple[str, str] | None):
        self.path, self.max_age, self.server = path, max_age, server

    @property
    def lock_path(self) -> Path:
        # Callers with different state directories can share one pending file.
        return self.path.parent / "restore-executor.lock"

    @contextmanager
    def read_lock(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RecoveryStateError("recovery is running; keeping the previous snapshot") from error
            yield

    def revision(self) -> tuple[int, int, int] | None:
        """Each executor write atomically replaces this file before changing panes."""
        try:
            info = self.path.stat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_ctime_ns

    def _read(self) -> dict:
        if not self.path.exists():
            return {"version": 1, "items": [], "history": []}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise RecoveryStateError(f"cannot read pending recovery {self.path}: {error}") from error
        if not isinstance(payload, dict) or payload.get("version") not in (1, 2):
            raise RecoveryStateError(f"unsupported pending recovery format: {self.path}")
        if not isinstance(payload.get("items"), list) or not isinstance(payload.get("history", []), list):
            raise RecoveryStateError(f"invalid pending recovery items: {self.path}")
        for raw in payload["items"]:
            try:
                valid = (isinstance(raw, dict) and float(raw.get("created_at", 0)) > 0
                         and raw.get("restorable") is True and raw.get("tool") in STORED_TOOLS
                         and all(isinstance(raw.get(key), str) and raw[key]
                                 for key in ("target", "tool", "command", "cwd", "kind")))
            except (TypeError, ValueError):
                valid = False
            if not valid:
                raise RecoveryStateError(f"invalid pending recovery identity: {self.path}")
        return payload

    def read_all(self) -> list[dict[str, Any]]:
        return [item for item in self._read()["items"] if item["tool"] in TOOL_TAGS]

    def owns(self, item: dict) -> bool:
        return self.server is not None and (item.get("socket_path"), item.get("server_pid")) == self.server

    def _record(self, item: dict) -> dict:
        record = dict(item)
        if record["tool"] == "codex":
            record["codex_home"] = session_identity(record).store
        elif record["tool"] == "agy":
            # Validate without adding optional fields to older recovery records.
            normalize_plan([record], source="pending recovery")
        return {**record, "recovery_id": record.get("recovery_id") or recovery_id(record)}

    def load(self, now: float) -> list[dict]:
        result = [self._record(item) for item in self.read_all() if self.owns(item)
                  and (not self.max_age or now - float(item["created_at"]) <= self.max_age)]
        keys = [pane_key(item) for item in result]
        if len(set(keys)) != len(keys):
            raise RecoveryStateError("pending recovery contains multiple intents for the same stable pane")
        return result

    def foreign_items(self) -> list[dict]:
        return [item for item in self.read_all() if not self.owns(item)]

    def foreign_records(self) -> list[dict[str, Any]]:
        return [self._record(item) for item in self.foreign_items()]

    def find(self, identifier: str, *, include_foreign: bool = False) -> tuple[dict[str, Any], bool] | None:
        local_matches = [item for item in self.load(time.time()) if item["recovery_id"] == identifier]
        if len(local_matches) == 1:
            return local_matches[0], False
        if not include_foreign:
            return None
        foreign_matches = [item for item in self.foreign_records() if item["recovery_id"] == identifier]
        if len(foreign_matches) == 1:
            return foreign_matches[0], True
        return None

    def merge(self, current: list[dict], *, dump: str, now: float,
              preserve_identity: bool = True) -> list[dict]:
        if self.server is None:
            raise RecoveryStateError("cannot identify the current tmux server")
        previous = {pane_key(item): item for item in self.load(now)}
        merged = dict(previous)
        for item in current:
            if item["restorable"] is not True:
                # A failed/newer snapshot is not authority to erase saved intent.
                continue
            record = {**item, "socket_path": self.server[0], "server_pid": self.server[1]}
            record.pop("guard", None)
            key = pane_key(record)
            prior = previous.get(key)
            confirmed = pending_agy_intent(previous, key, record) if preserve_identity else None
            if confirmed is not None:
                # An old dump can contain the fallback that caused recovery to stay pending.
                merged[key] = {**confirmed, "target": record["target"]}
                continue
            if preserve_identity and prior is None and any(
                old["target"] == record["target"] for old in previous.values()
            ):
                # A coordinate reused by a new pane cannot take over old intent.
                # Only a newly confirmed sealed plan may authorize replacement.
                continue
            same = prior is not None and session_identity(prior) == session_identity(record)
            if same and not record.get("sid"):
                same = prior["command"] == record["command"]
            record.update(created_at=prior["created_at"] if same else now,
                          updated_at=now, attempts=prior.get("attempts", 0) if same else 0,
                          last_error=prior.get("last_error", "") if same else "", source_dump=dump)
            record["recovery_id"] = prior["recovery_id"] if same else recovery_id(record)
            merged[key] = record
        return sorted(merged.values(), key=lambda row: row["target"])

    def display_plan(self, current: list[dict], *, now: float) -> list[dict]:
        pending = {pane_key(item): item for item in self.load(now)}
        result = []
        for item in current:
            key = pane_key(item)
            confirmed = pending_agy_intent(pending, key, item)
            prior = pending.pop(key, None)
            if prior is None:
                prior = next((old for old in pending.values() if old["target"] == item["target"]), None)
                if prior is not None:
                    pending.pop(pane_key(prior))
                    result.append({**prior, "pending": True})
                    continue
            if confirmed is not None:
                result.append({**confirmed, "target": item["target"], "pending": True})
            elif item["restorable"] is not True and item["kind"] == "fresh" and prior and prior["tool"] == item["tool"]:
                result.append({**prior, "pending": True})
            else:
                same = prior is not None and session_identity(prior) == session_identity(item)
                result.append({**item, "pending": same})
        result.extend({**item, "pending": True} for item in pending.values())
        return result

    def save(self, items: list[dict], *, resolutions: dict[str, tuple[str, str]] | None = None) -> None:
        if self.server is None or any(not self.owns(item) for item in items):
            raise RecoveryStateError("cannot save recovery intent outside the current tmux server")
        payload = self._read()
        own = [self._record(item) for item in items]
        ids = {item["recovery_id"] for item in own}
        if len(ids) != len(own) or len({pane_key(item) for item in own}) != len(own):
            raise RecoveryStateError("duplicate recovery identity")
        history = list(payload.get("history", []))
        own_keys = {pane_key(item) for item in own}
        for previous in payload["items"]:
            if not self.owns(previous):
                continue
            record = self._record(previous)
            if record["recovery_id"] in ids:
                continue
            if record["tool"] not in TOOL_TAGS:
                status, reason = "discarded", "tool is no longer supported"
            elif record["recovery_id"] in (resolutions or {}):
                status, reason = resolutions[record["recovery_id"]]
            elif pane_key(record) in own_keys:
                status, reason = "superseded", "replaced by a newly selected recovery intent"
            elif self.max_age and time.time() - record["created_at"] > self.max_age:
                status, reason = "expired", "configured pending retention elapsed"
            else:
                status, reason = "verified", "requested session was verified and rebound"
            history.append({**record, "resolution": status, "resolution_reason": reason,
                            "resolved_at": time.time()})
        # Additive fields preserve compatibility with the previous runtime.
        atomic_json(self.path, {"version": 1, "identity_version": 2, "updated_at": time.time(), "history": history,
                               "items": [*[item for item in payload["items"] if not self.owns(item)], *own]})

    def discard(self, identifier: str) -> dict:
        items = self.load(time.time())
        matches = [item for item in items if item["recovery_id"] == identifier]
        if len(matches) == 1:
            self.save([item for item in items if item is not matches[0]],
                      resolutions={identifier: ("discarded", "explicitly discarded by the user; no pane was changed")})
            return matches[0]
        payload = self._read()
        raw_items = payload["items"]
        foreign_indices = [
            index for index, raw in enumerate(raw_items)
            if not self.owns(raw) and raw["tool"] in TOOL_TAGS
            and self._record(raw)["recovery_id"] == identifier
        ]
        if len(foreign_indices) != 1:
            raise RecoveryStateError(f"no pending recovery with ID {identifier}")
        index = foreign_indices[0]
        matched = self._record(raw_items[index])
        history = list(payload.get("history", []))
        history.append({
            **matched,
            "resolution": "discarded",
            "resolution_reason": "explicitly discarded by the user; no pane was changed",
            "resolved_at": time.time(),
        })
        atomic_json(self.path, {
            "version": 1,
            "identity_version": 2,
            "updated_at": time.time(),
            "history": history,
            "items": [raw for i, raw in enumerate(raw_items) if i != index],
        })
        return matched
