"""Fictional test fixtures for #1956 (S3-KB-024).

All documents, owners and dates are invented. The frozen "today" is
2026-11-27 so the reminder and overdue cases are deterministic.
"""

from __future__ import annotations

from datetime import date

from src.review import Document

TODAY = date(2026, 11, 27)


def make_docs() -> list[Document]:
    return [
        # Due in exactly 14 days -> 14-day reminder.
        Document(id="doc-14d", title="入驻流程 SOP（虚构）", category="sop",
                 owner_id="owner-a",
                 next_review_at=date(2026, 12, 11)),
        # Due in exactly 3 days -> 3-day reminder.
        Document(id="doc-3d", title="访客登记指引（虚构）", category="guide",
                 owner_id="owner-a",
                 next_review_at=date(2026, 11, 30)),
        # Due in 13 days -> no reminder yet.
        Document(id="doc-13d", title="会议室使用政策（虚构）", category="policy",
                 owner_id="owner-b",
                 next_review_at=date(2026, 12, 10)),
        # Overdue 5 days, owner-a, sop.
        Document(id="doc-overdue-a", title="过期 SOP（虚构）", category="sop",
                 owner_id="owner-a",
                 next_review_at=date(2026, 11, 22)),
        # Overdue 20 days, owner-b, policy.
        Document(id="doc-overdue-b", title="过期政策（虚构）", category="policy",
                 owner_id="owner-b",
                 next_review_at=date(2026, 11, 7)),
        # Overdue but already offline -> must not appear in overdue list.
        Document(id="doc-offline", title="已下线文档（虚构）", category="guide",
                 owner_id="owner-a",
                 next_review_at=date(2026, 11, 1), status="offline"),
        # Not due yet, far future.
        Document(id="doc-future", title="远期文档（虚构）", category="guide",
                 owner_id="owner-b",
                 next_review_at=date(2027, 3, 1)),
    ]
