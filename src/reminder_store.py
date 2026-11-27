"""Persistent reminder registry for #1956 (S3-KB-024).

M1 fix (GPT verdict 2026-11-28): the original sample kept the
"already reminded" set only in memory, so a service restart could
re-send a reminder, and a key was recorded *before* sending, so a
failed send could lose the reminder entirely.

This module is the sample's durable registry: one JSON file holding
the set of reminder keys that have actually been sent. The production
delivery maps the same keys onto a database table (e.g.
``reminder_sent(doc_id, next_review_at, days_before)`` with a unique
constraint on the three columns); the key shape and the
send-then-record order are identical in both.

Key: (doc_id, next_review_at, days_before) -- one reminder per
document, per review cycle, per trigger day (14 / 3 days before due).

Failure rule, enforced by the caller (ReviewService.scan_reminders):
send first, record only after the send returns successfully. A send
that raises is never recorded, so the next scan retries it; nothing
is lost and nothing is duplicated.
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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(sorted(self._keys), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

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
