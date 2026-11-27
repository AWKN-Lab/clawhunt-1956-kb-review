"""Persistent registries for #1956 (S3-KB-024).

M1 fix (GPT verdict 2026-11-28): the original sample kept the
"already reminded" set only in memory, so a service restart could
re-send a reminder, and a key was recorded *before* sending, so a
failed send could lose the reminder entirely.

M10 fix (GPT second-round verdict 2026-11-28): three gaps remain.
1) Idempotency: a reminder is sent with a deterministic idempotency
   key (``reminder:{doc_id}:{due}:{days_before}``). If the send
   succeeds but the process crashes before the key is recorded, the
   next scan re-sends with the *same* key and the notification
   interface delivers it only once -- the key, not the local record,
   closes the send-to-record window.
2) Cross-day failure recovery: a failed send is recorded in
   ``JsonFailureStore`` with the failure date and a retry count. The
   next scan retries pending failures even when the day is no longer
   a trigger day (a failure on the 14-day trigger day must not be
   lost just because tomorrow is 13 days before due). A pending
   failure is retried until it succeeds, the document leaves the
   cycle (confirm moves the due date), or the due date passes.
3) Duplicate-confirm registry: the last-confirm record is persisted
   in ``JsonConfirmStore`` with the same atomic-write mechanism, so a
   restart can no longer bypass the same-cycle duplicate-confirm
   422 (M2).

This module is the sample's durable registry: JSON files holding the
sets that have actually been sent / failed / confirmed. The
production delivery maps the same keys onto database tables (e.g.
``reminder_sent(doc_id, next_review_at, days_before)`` with a unique
constraint on the three columns); the key shapes and the
send-then-record order are identical in both.

Key: (doc_id, next_review_at, days_before) -- one reminder per
document, per review cycle, per trigger day (14 / 3 days before due).

Failure rule, enforced by the caller (ReviewService.scan_reminders):
send first, record only after the send returns successfully. A send
that raises is never recorded as reminded, so the next scan retries
it; nothing is lost and nothing is duplicated.
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

ReminderKey = tuple[str, date, int]


def _encode(key: ReminderKey) -> str:
    doc_id, due, days_before = key
    return f"{doc_id}|{due.isoformat()}|{days_before}"


def _decode(raw: str) -> ReminderKey:
    doc_id, due, days_before = raw.split("|")
    return doc_id, date.fromisoformat(due), int(days_before)


def _atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically (sibling temp file + rename).

    A crash mid-write never leaves a half-written registry behind.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class JsonReminderStore:
    """A JSON-file reminder registry (durable across restarts).

    Writes are atomic: the new content is written to a sibling
    temporary file in the same directory and then renamed over the
    store file, so a crash mid-write never leaves a half-written
    registry behind.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._keys: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            # A corrupt registry must not silently drop keys: surface it.
            raise
        if not isinstance(data, list):
            raise ValueError(f"reminder store is not a JSON list: {self.path}")
        self._keys = {str(item) for item in data}

    def _save(self) -> None:
        _atomic_write(
            self.path,
            json.dumps(sorted(self._keys), ensure_ascii=False, indent=2),
        )

    def has(self, key: ReminderKey) -> bool:
        return _encode(key) in self._keys

    def record(self, key: ReminderKey) -> None:
        """Persist *after* a successful send. Never call before sending."""
        encoded = _encode(key)
        if encoded in self._keys:
            return
        self._keys.add(encoded)
        self._save()

    def keys(self) -> set[ReminderKey]:
        return {_decode(raw) for raw in self._keys}

    def __len__(self) -> int:
        return len(self._keys)


class JsonFailureStore:
    """A JSON-file registry of failed reminder sends (M10).

    One entry per failed reminder key: the date of the latest failure
    (``failed_on``), how many times the send has been attempted
    (``attempts``) and the latest error. Entries survive restarts and
    day boundaries, so a failure on a trigger day is still retried
    the next day even though that day is no longer a trigger day.
    An entry is removed when the send finally succeeds, when the
    document leaves the cycle, or when the due date passes.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._failures: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            raise
        if not isinstance(data, dict):
            raise ValueError(f"failure store is not a JSON object: {self.path}")
        self._failures = {str(k): dict(v) for k, v in data.items()}

    def _save(self) -> None:
        _atomic_write(
            self.path,
            json.dumps(self._failures, ensure_ascii=False, indent=2,
                       sort_keys=True),
        )

    def record(self, key: ReminderKey, failed_on: date,
               error: str) -> dict:
        """Record (or refresh) a failure: attempts + 1, date = today."""
        encoded = _encode(key)
        prev = self._failures.get(encoded, {})
        rec = {
            "failed_on": failed_on.isoformat(),
            "attempts": int(prev.get("attempts", 0)) + 1,
            "last_error": error,
        }
        self._failures[encoded] = rec
        self._save()
        return rec

    def get(self, key: ReminderKey) -> dict | None:
        return self._failures.get(_encode(key))

    def remove(self, key: ReminderKey) -> None:
        if _encode(key) in self._failures:
            del self._failures[_encode(key)]
            self._save()

    def pending(self) -> dict[ReminderKey, dict]:
        return {_decode(raw): dict(rec)
                for raw, rec in self._failures.items()}

    def __len__(self) -> int:
        return len(self._failures)


class JsonConfirmStore:
    """A JSON-file registry of last confirms, one per document (M10).

    Same atomic-write mechanism as the reminder registry: the record
    is ``{doc_id: {"new_due", "confirmed_on"}}``. A restart reloads
    it, so the same-cycle duplicate-confirm 422 survives a restart
    instead of living only in memory.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._confirms: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            raise
        if not isinstance(data, dict):
            raise ValueError(f"confirm store is not a JSON object: {self.path}")
        self._confirms = {str(k): dict(v) for k, v in data.items()}

    def _save(self) -> None:
        _atomic_write(
            self.path,
            json.dumps(self._confirms, ensure_ascii=False, indent=2,
                       sort_keys=True),
        )

    def record(self, doc_id: str, new_due: date,
               confirmed_on: date) -> None:
        """Persist a confirm *after* it succeeds (same order as reminders)."""
        self._confirms[doc_id] = {
            "new_due": new_due.isoformat(),
            "confirmed_on": confirmed_on.isoformat(),
        }
        self._save()

    def get(self, doc_id: str) -> tuple[date, date] | None:
        rec = self._confirms.get(doc_id)
        if rec is None:
            return None
        return (date.fromisoformat(rec["new_due"]),
                date.fromisoformat(rec["confirmed_on"]))

    def all(self) -> dict[str, tuple[date, date]]:
        return {doc_id: (date.fromisoformat(rec["new_due"]),
                         date.fromisoformat(rec["confirmed_on"]))
                for doc_id, rec in self._confirms.items()}

    def __len__(self) -> int:
        return len(self._confirms)
