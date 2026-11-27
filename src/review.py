"""ClawHunt #1956 (S3-KB-024) sample: document review reminders and review API.

Pure-Python core logic (no framework dependency): daily scan of
``next_review_at``, review actions (confirm / update / offline) and the
overdue list. The HTTP layer in the real delivery maps these functions
onto FastAPI routes; the behaviour and the status codes are identical.
All data below is fictional test data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from src.reminder_store import (
    JsonConfirmStore,
    JsonFailureStore,
    JsonReminderStore,
    ReminderKey,
)

# Review cycle per document category, in days (fictional config).
REVIEW_CYCLE_DAYS = {
    "sop": 180,      # SOP: half-yearly review
    "policy": 365,   # policy: yearly review
    "guide": 90,     # guide: quarterly review
}

# Days before expiry at which a reminder is sent, exactly once per cycle.
REMINDER_DAYS = (14, 3)


def reminder_idempotency_key(doc_id: str, due: date,
                             days_before: int) -> str:
    """Deterministic idempotency key for one reminder (M10).

    The same document, cycle and trigger day always produce the same
    key, so a re-send after a crash between send and record is
    recognised as a duplicate by the notification interface instead
    of being delivered twice. The production S3-NOTIF interface must
    dedupe on this key; the sample stub does the same (see below).
    """
    return f"reminder:{doc_id}:{due.isoformat()}:{days_before}"


@dataclass
class Document:
    id: str
    title: str
    category: str
    owner_id: str
    next_review_at: date
    status: str = "active"  # active | pending_update | offline
    version: int = 1


@dataclass
class NotificationStub:
    """Stand-in for the in-site notification interface (S3-NOTIF stub).

    ``fail_doc_ids`` is a test-only fault-injection hook: sending to a
    listed document raises RuntimeError, simulating a failed send so
    the caller can prove the failure path (no record, retry works).
    The real interface raises on failure the same way.

    Idempotency (M10): ``send`` takes an ``idempotency_key`` and
    returns True only when the reminder is actually delivered. A
    second send with a key that was already delivered returns False
    and appends nothing -- this is what closes the window between a
    successful send and the durable record of it: if the process
    crashes in that window, the next scan re-sends with the same key
    and the interface delivers it once, not twice. The production
    S3-NOTIF interface must dedupe on the same key.
    """

    sent: list[dict] = field(default_factory=list)
    fail_doc_ids: set[str] = field(default_factory=set)
    seen_keys: set[str] = field(default_factory=set)

    def send(self, owner_id: str, doc_id: str, days_before: int,
             due: date, idempotency_key: str | None = None) -> bool:
        if doc_id in self.fail_doc_ids:
            raise RuntimeError(f"notification send failed for {doc_id}")
        if idempotency_key is not None:
            if idempotency_key in self.seen_keys:
                return False  # duplicate delivery suppressed
            self.seen_keys.add(idempotency_key)
        self.sent.append({
            "owner_id": owner_id,
            "doc_id": doc_id,
            "days_before": days_before,
            "due": due.isoformat(),
        })
        return True


@dataclass
class AuditLogStub:
    """Stand-in for the S2-AUDIT audit-log interface."""

    records: list[dict] = field(default_factory=list)

    def append(self, actor_id: str, doc_id: str, action: str,
               reason: str | None) -> None:
        self.records.append({
            "actor_id": actor_id,
            "doc_id": doc_id,
            "action": action,
            "reason": reason,
        })


class ReviewService:
    """Review reminders, review actions and the overdue list."""

    def __init__(self, docs: list[Document], notifier: NotificationStub,
                 audit: AuditLogStub, today: date | None = None,
                 reminder_store: JsonReminderStore | None = None,
                 failure_store: JsonFailureStore | None = None,
                 confirm_store: JsonConfirmStore | None = None):
        self.docs = {d.id: d for d in docs}
        self.notifier = notifier
        self.audit = audit
        self.today = today or date.today()
        # Durable reminder registry (M1). When a store is supplied, the
        # in-memory set is only a cache of it: keys survive a restart
        # because they live in the store file (production: a DB table
        # with a unique key). Without a store the old in-memory-only
        # behaviour applies and is documented as sample-only.
        self.reminder_store = reminder_store
        # (doc_id, next_review_at, days_before) already reminded this cycle.
        self._reminded: set[ReminderKey] = set()
        if reminder_store is not None:
            self._reminded = set(reminder_store.keys())
        # Durable failure registry (M10): failed sends survive restarts
        # and day boundaries so they can be retried on a later scan.
        # Without a store, failures live only in last_scan_failures for
        # the current process (sample-only).
        self.failure_store = failure_store
        self._mem_failure_attempts: dict[ReminderKey, int] = {}
        # Failures from the most recent scan: each entry is
        # {"doc_id", "days_before", "due", "failed_on", "attempts",
        # "error"}. Never recorded as reminded, so the next scan
        # retries them.
        self.last_scan_failures: list[dict] = []
        # Pending failures dropped by the most recent scan because the
        # due date passed: {"doc_id", "days_before", "due",
        # "expired_on"}. The reminder is moot then; the overdue list
        # still surfaces the document.
        self.last_scan_expired: list[dict] = []
        # M2 duplicate-confirm guard, durable when a confirm store is
        # supplied (M10): doc_id -> (new next_review_at produced by
        # the last confirm, date of that confirm). A second confirm is
        # refused while the document is still in the cycle that confirm
        # opened, i.e. until today reaches the new cycle's review
        # window (14 days before the new due date).
        self.confirm_store = confirm_store
        self._last_confirm: dict[str, tuple[date, date]] = {}
        if confirm_store is not None:
            self._last_confirm = dict(confirm_store.all())

    def _is_reminded(self, key: ReminderKey) -> bool:
        if self.reminder_store is not None:
            return self.reminder_store.has(key)
        return key in self._reminded

    def _mark_reminded(self, key: ReminderKey) -> None:
        self._reminded.add(key)
        if self.reminder_store is not None:
            self.reminder_store.record(key)

    def _record_failure(self, key: ReminderKey, error: str) -> None:
        """Record a failed send with its date and retry count (M10)."""
        entry = {
            "doc_id": key[0],
            "days_before": key[2],
            "due": key[1].isoformat(),
            "failed_on": self.today.isoformat(),
            "error": error,
        }
        if self.failure_store is not None:
            rec = self.failure_store.record(key, self.today, error)
            entry["attempts"] = rec["attempts"]
        else:
            attempts = self._mem_failure_attempts.get(key, 0) + 1
            self._mem_failure_attempts[key] = attempts
            entry["attempts"] = attempts
        self.last_scan_failures.append(entry)

    def _attempt_reminder(self, doc: Document, key: ReminderKey
                          ) -> tuple[str, str | None]:
        """Send one reminder with its idempotency key (M10).

        Returns ("sent", None) when delivered now, ("duplicate", None)
        when the key was already delivered (send-to-record window:
        the reminder is known delivered, so it is marked reminded
        without a second delivery), ("failed", error) when the send
        raised.
        """
        idem = reminder_idempotency_key(doc.id, key[1], key[2])
        try:
            delivered = self.notifier.send(
                doc.owner_id, doc.id, key[2], key[1],
                idempotency_key=idem)
        except Exception as exc:  # noqa: BLE001 - record and continue
            return "failed", str(exc)
        return ("duplicate" if not delivered else "sent"), None

    def _handle_attempt(self, doc: Document, key: ReminderKey,
                        result: str, error: str | None,
                        sent_now: list[dict]) -> None:
        """Shared post-send handling for retry and trigger-day paths."""
        if result == "sent":
            sent_now.append({
                "doc_id": doc.id,
                "days_before": key[2],
                "due": key[1].isoformat(),
            })
            self._mark_reminded(key)
            if self.failure_store is not None:
                self.failure_store.remove(key)
        elif result == "duplicate":
            # Already delivered before the crash window: record it so
            # the next scan does not try again, but do not count it as
            # a new delivery.
            self._mark_reminded(key)
            if self.failure_store is not None:
                self.failure_store.remove(key)
        else:
            self._record_failure(key, error or "unknown send error")

    def scan_reminders(self) -> list[dict]:
        """Daily scan: remind once at 14 days and once at 3 days before due.

        Idempotent: the same document in the same cycle is never reminded
        twice for the same trigger day, even if the scan runs repeatedly
        or the service restarts (M1: keys are durable when a store is
        supplied; M10: the send carries a deterministic idempotency
        key, so a re-send after a crash between send and record is
        delivered once, not twice). Send-then-record: a key is
        persisted only after the send succeeds; a failed send is left
        unrecorded, reported in ``last_scan_failures`` and retried by
        the next scan, so a failure can neither duplicate nor lose a
        reminder. Cross-day recovery (M10): pending failures are
        retried first on every later scan even when the day is no
        longer a trigger day; a failure on the 14-day trigger day is
        therefore not lost when tomorrow is 13 days before due.
        """
        sent_now: list[dict] = []
        self.last_scan_failures = []
        self.last_scan_expired = []
        # 1) Retry pending failures first (M10 cross-day recovery).
        if self.failure_store is not None:
            for key in sorted(self.failure_store.pending()):
                doc = self.docs.get(key[0])
                if (doc is None or doc.status != "active"
                        or doc.next_review_at != key[1]):
                    # Stale: document gone, offline, or confirm moved
                    # it into a new cycle; the old reminder is moot.
                    self.failure_store.remove(key)
                    continue
                if self.today > key[1]:
                    self.failure_store.remove(key)
                    self.last_scan_expired.append({
                        "doc_id": key[0],
                        "days_before": key[2],
                        "due": key[1].isoformat(),
                        "expired_on": self.today.isoformat(),
                    })
                    continue
                if self._is_reminded(key):
                    self.failure_store.remove(key)
                    continue
                result, error = self._attempt_reminder(doc, key)  # pending retry
                self._handle_attempt(doc, key, result, error, sent_now)
        # 2) Normal trigger-day scan.
        for doc in self.docs.values():
            if doc.status != "active":
                continue
            days_left = (doc.next_review_at - self.today).days
            if days_left not in REMINDER_DAYS:
                continue
            key = (doc.id, doc.next_review_at, days_left)
            if self._is_reminded(key):
                continue
            result, error = self._attempt_reminder(doc, key)  # trigger-day scan
            self._handle_attempt(doc, key, result, error, sent_now)
        return sent_now

    def review(self, doc_id: str, actor_id: str, actor_role: str,
               action: str, reason: str | None = None) -> tuple[int, dict]:
        """POST /api/kb/documents/{id}/review {action, reason}.

        Only the document owner and knowledge admins may review.
        confirm: content still valid, next_review_at advances by the
        category review cycle. update: mark pending update (a new version
        must be uploaded afterwards). offline: reason required, document
        goes offline.
        """
        doc = self.docs.get(doc_id)
        if doc is None:
            return 404, {"code": 404, "message": "document not found"}
        if actor_role != "kb_admin" and actor_id != doc.owner_id:
            return 403, {"code": 403, "message": "only the document owner "
                         "or a knowledge admin may review"}
        if action not in ("confirm", "update", "offline"):
            return 422, {"code": 422, "message": "unknown action"}
        # M2: a blank (whitespace-only) reason is not a reason. The old
        # check ``not reason`` accepted "   " as a valid offline reason.
        if action == "offline" and (reason is None or not reason.strip()):
            return 422, {"code": 422, "message": "reason is required to "
                         "take a document offline"}
        if action == "confirm":
            # M2: one confirm per review cycle. A second confirm on the
            # document the last confirm just opened (same new due date,
            # today still before that cycle's review window) must not
            # advance the date again: it is a duplicate, not a new
            # review. Once today reaches the new cycle's review window
            # (14 days before the new due date) a fresh confirm is a
            # legitimate next-cycle review and is allowed. M10: the
            # last-confirm record is persisted (confirm_store) with
            # the same atomic-write mechanism as reminders, so a
            # restart cannot bypass this guard.
            last = self._last_confirm.get(doc.id)
            if last is not None:
                new_due, _confirmed_on = last
                window_start = new_due - timedelta(days=REMINDER_DAYS[0])
                if doc.next_review_at == new_due and self.today < window_start:
                    return 422, {"code": 422, "message": "document already "
                                 "confirmed for this review cycle"}
            cycle = REVIEW_CYCLE_DAYS[doc.category]
            doc.next_review_at = doc.next_review_at + timedelta(days=cycle)
            self._last_confirm[doc.id] = (doc.next_review_at, self.today)
            if self.confirm_store is not None:
                self.confirm_store.record(doc.id, doc.next_review_at, self.today)
        elif action == "update":
            doc.status = "pending_update"
        elif action == "offline":
            doc.status = "offline"
        self.audit.append(actor_id, doc.id, action, reason)
        return 200, {
            "code": 0,
            "data": {
                "id": doc.id,
                "status": doc.status,
                "next_review_at": doc.next_review_at.isoformat(),
                "version": doc.version,
            },
        }

    def list_overdue(self, owner_id: str | None = None,
                     category: str | None = None) -> list[dict]:
        """GET /api/kb/reviews/overdue: active docs past next_review_at,
        filterable by owner and category."""
        out: list[dict] = []
        for doc in self.docs.values():
            if doc.status != "active":
                continue
            if doc.next_review_at >= self.today:
                continue
            if owner_id is not None and doc.owner_id != owner_id:
                continue
            if category is not None and doc.category != category:
                continue
            out.append({
                "id": doc.id,
                "title": doc.title,
                "category": doc.category,
                "owner_id": doc.owner_id,
                "next_review_at": doc.next_review_at.isoformat(),
                "days_overdue": (self.today - doc.next_review_at).days,
            })
        out.sort(key=lambda row: row["next_review_at"])
        return out

    def list_overdue_authorized(
            self, caller_id: str | None, caller_role: str | None,
            owner_id: str | None = None,
            category: str | None = None) -> tuple[int, list[dict] | dict]:
        """GET /api/kb/reviews/overdue with access control (M3).

        Only a knowledge admin (``kb_admin``) or a document owner may
        list overdue documents; anyone else gets 403. An admin sees
        every overdue document (optional owner/category filters apply).
        An owner sees only their own overdue documents: the owner
        filter is forced to the caller, and asking for another
        owner's list is 403. Anonymous callers (no caller id) get 403.

        ``list_overdue`` above stays as the unauthenticated internal
        listing used by the service itself; it is not an endpoint and
        must never be exposed without this check in front of it.
        """
        if caller_id is None:
            return 403, {"code": 403, "message": "authentication required"}
        if caller_role == "kb_admin":
            return 200, self.list_overdue(owner_id=owner_id,
                                          category=category)
        # Any non-admin caller may only see their own documents.
        if owner_id is not None and owner_id != caller_id:
            return 403, {"code": 403, "message": "only the document owner "
                         "or a knowledge admin may list overdue documents"}
        return 200, self.list_overdue(owner_id=caller_id,
                                      category=category)
