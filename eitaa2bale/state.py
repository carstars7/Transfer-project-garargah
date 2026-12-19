"""Persistent state so each Eitaa post is forwarded exactly once."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

STATE_VERSION = 1
MAX_PROCESSED_ENTRIES = 500  # keep the state file small


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class State:
    def __init__(self, path: str, data: Optional[Dict[str, Any]] = None) -> None:
        self.path = Path(path)
        self.data: Dict[str, Any] = data or {"version": STATE_VERSION, "channels": {}}
        self.dirty = False

    # -- persistence -----------------------------------------------------
    @classmethod
    def load(cls, path: str) -> "State":
        file = Path(path)
        if file.exists() and file.stat().st_size > 0:
            try:
                payload = json.loads(file.read_text(encoding="utf-8"))
                if isinstance(payload, dict) and isinstance(payload.get("channels"), dict):
                    return cls(path, payload)
            except Exception:
                # corrupted state must not crash the run; start fresh
                pass
        return cls(path)

    def save(self) -> bool:
        """Write atomically. Returns True if the file content changed."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        old = self.path.read_text(encoding="utf-8") if self.path.exists() else None
        if old == serialized:
            self.dirty = False
            return False
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            os.replace(tmp, str(self.path))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self.dirty = False
        return True

    # -- accessors -------------------------------------------------------
    def channel(self, eitaa: str, bale: str, rubika: str = "") -> Dict[str, Any]:
        channels = self.data.setdefault("channels", {})
        entry = channels.get(eitaa)
        if entry is None:
            entry = {"bale": bale, "last_seen_id": 0, "processed": {}, "initialized": False}
            channels[eitaa] = entry
            self.dirty = True
        if entry.get("bale") != bale:
            pin_sync = entry.get("pin_sync")
            if isinstance(pin_sync, dict):
                pin_sync.pop("bale", None)
            entry["bale"] = bale
            self.dirty = True
        if rubika and entry.get("rubika") != rubika:
            old_rubika = entry.get("rubika")
            if old_rubika:
                # Message ids are scoped to their destination chat. Never use
                # an old channel's ids for replies, edits, or deletes after a
                # configured Rubika destination changes.
                rubika_fields = (
                    "rubika_status", "rubika_attempts", "rubika_error", "rubika_ids",
                    "rubika_primary", "rubika_text_ids", "rubika_kind",
                    "rubika_fingerprint", "rubika_media_sig", "rubika_edited_count",
                    "rubika_edit_error", "rubika_edit_note", "rubika_delete_error",
                )
                for record in (entry.get("processed") or {}).values():
                    for key in rubika_fields:
                        record.pop(key, None)
            pin_sync = entry.get("pin_sync")
            if isinstance(pin_sync, dict):
                pin_sync.pop("rubika", None)
            entry["rubika"] = rubika
            self.dirty = True
        entry.setdefault("last_seen_id", 0)
        entry.setdefault("processed", {})
        entry.setdefault("initialized", False)
        return entry

    def is_done(self, entry: Dict[str, Any], post_id: int) -> bool:
        record = entry["processed"].get(str(post_id))
        if not record:
            return False
        return record.get("status") == "ok"

    def should_retry(self, entry: Dict[str, Any], post_id: int, max_attempts: int) -> bool:
        record = entry["processed"].get(str(post_id))
        if not record:
            return True
        if record.get("status") == "ok":
            return False
        return int(record.get("attempts", 0)) < max_attempts

    def mark(self, entry: Dict[str, Any], post_id: int, status: str, **info: Any) -> None:
        record = entry["processed"].get(str(post_id), {"attempts": 0})
        record["status"] = status
        record["attempts"] = int(record.get("attempts", 0)) + (1 if status == "failed" else 0)
        record["at"] = _now()
        for key, value in info.items():
            if value is not None:
                record[key] = value
        entry["processed"][str(post_id)] = record
        entry["last_seen_id"] = max(int(entry.get("last_seen_id", 0)), post_id)
        self._prune(entry)
        self.dirty = True

    def mark_skipped(self, entry: Dict[str, Any], post_id: int, reason: str = "skipped") -> None:
        self.mark(entry, post_id, "skipped", reason=reason)

    def set_baseline(self, entry: Dict[str, Any], newest_id: int) -> None:
        """Set the channel baseline, writing only when it actually changes.

        Sync runs frequently. Rewriting ``initialized_at`` on every idle run
        creates a state commit each time and can leave queued dispatches with a
        stale checkout. Keep the original initialization time and avoid marking
        an unchanged baseline dirty.
        """
        current = int(entry.get("last_seen_id", 0) or 0)
        target = max(current, int(newest_id))
        changed = False
        if entry.get("last_seen_id") != target:
            entry["last_seen_id"] = target
            changed = True
        if not entry.get("initialized"):
            entry["initialized"] = True
            entry["initialized_at"] = _now()
            changed = True
        elif not entry.get("initialized_at"):
            entry["initialized_at"] = _now()
            changed = True
        if changed:
            self.dirty = True

    @staticmethod
    def _prune(entry: Dict[str, Any]) -> None:
        processed = entry["processed"]
        if len(processed) <= MAX_PROCESSED_ENTRIES:
            return
        def key(item):
            try:
                return int(item[0])
            except ValueError:
                return 0
        keep = sorted(processed.items(), key=key)[-MAX_PROCESSED_ENTRIES:]
        entry["processed"] = dict(keep)
