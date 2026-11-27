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

# Review cycle per document category, in days (fictional config).
REVIEW_CYCLE_DAYS = {
    "sop": 180,      # SOP: half-yearly review
    "policy": 365,   # policy: yearly review
    "guide": 90,     # guide: quarterly review
}

# Days before expiry at which a reminder is sent, exactly once per cycle.
REMINDER_DAYS = (14, 3)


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
    """Stand-in for the in-site notification interface (S3-NOTIF stub)."""

    sent: list[dict] = field(default_factory=list)

    def send(self, owner_id: str, doc_id: str, days_before: int,
             due: date) -> None:
        self.sent.append({
            "owner_id": owner_id,
            "doc_id": doc_id,
            "days_before": days_before,
            "due": due.isoformat(),
        })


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
                 audit: AuditLogStub, today: date | None = None):
        self.docs = {d.id: d for d in docs}
        self.notifier = notifier
        self.audit = audit
        self.today = today or date.today()
        # (doc_id, next_review_at, days_before) already reminded this cycle.
        self._reminded: set[tuple[str, date, int]] = set()

    def scan_reminders(self) -> list[dict]:
        """Daily scan: remind once at 14 days and once at 3 days before due.

        Idempotent: the same document in the same cycle is never reminded
        twice for the same trigger day, even if the scan runs repeatedly.
        """
        sent_now: list[dict] = []
        for doc in self.docs.values():
            if doc.status != "active":
                continue
            days_left = (doc.next_review_at - self.today).days
            if days_left not in REMINDER_DAYS:
                continue
            key = (doc.id, doc.next_review_at, days_left)
            if key in self._reminded:
                continue
            self._reminded.add(key)
            self.notifier.send(doc.owner_id, doc.id, days_left,
                               doc.next_review_at)
            sent_now.append({
                "doc_id": doc.id,
                "days_before": days_left,
                "due": doc.next_review_at.isoformat(),
            })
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
        if action == "offline" and not reason:
            return 422, {"code": 422, "message": "reason is required to "
                         "take a document offline"}
        if action == "confirm":
            cycle = REVIEW_CYCLE_DAYS[doc.category]
            doc.next_review_at = doc.next_review_at + timedelta(days=cycle)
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
