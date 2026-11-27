"""Tests for #1956 (S3-KB-024): review reminders, review actions, overdue list.

Acceptance criteria (verbatim from the platform):
1. 冻结时间测试：到期前 14 天与 3 天各提醒一次，不重复
2. confirm 后 next_review_at 按类别周期顺延正确（测试）
3. offline 未填原因返回 422；非负责人调用返回 403（测试）
4. 每次复审写一条审计记录（桩断言）
"""

from __future__ import annotations

from datetime import date

import pytest

from src.fixtures import TODAY, make_docs
from src.reminder_store import (
    JsonConfirmStore,
    JsonFailureStore,
    JsonReminderStore,
)
from src.review import AuditLogStub, NotificationStub, ReviewService


@pytest.fixture
def svc():
    notifier = NotificationStub()
    audit = AuditLogStub()
    service = ReviewService(make_docs(), notifier, audit, today=TODAY)
    return service, notifier, audit


# ---- AC1: frozen-time reminders, 14 days and 3 days, once each ----

def test_reminder_at_14_days(svc):
    service, notifier, _ = svc
    sent = service.scan_reminders()
    assert {"doc_id": "doc-14d", "days_before": 14,
            "due": "2026-12-11"} in sent
    assert [n for n in notifier.sent if n["doc_id"] == "doc-14d"] == [
        {"owner_id": "owner-a", "doc_id": "doc-14d", "days_before": 14,
         "due": "2026-12-11"}]


def test_reminder_at_3_days(svc):
    service, notifier, _ = svc
    sent = service.scan_reminders()
    assert {"doc_id": "doc-3d", "days_before": 3,
            "due": "2026-11-30"} in sent


def test_no_reminder_at_13_days(svc):
    service, _, _ = svc
    service.scan_reminders()
    assert all(n["doc_id"] != "doc-13d" for n in service.notifier.sent)


def test_no_reminder_for_future_or_overdue(svc):
    service, _, _ = svc
    service.scan_reminders()
    ids = {n["doc_id"] for n in service.notifier.sent}
    assert "doc-future" not in ids
    assert "doc-overdue-a" not in ids
    assert "doc-overdue-b" not in ids


def test_reminder_not_repeated_same_cycle(svc):
    service, notifier, _ = svc
    first = service.scan_reminders()
    second = service.scan_reminders()
    third = service.scan_reminders()
    assert second == [] and third == []
    assert len(notifier.sent) == len(first) == 2


def test_reminder_sent_again_next_cycle_after_confirm(svc):
    service, notifier, _ = svc
    service.scan_reminders()
    # Owner confirms doc-14d: next_review_at advances 180 days (sop).
    code, _ = service.review("doc-14d", "owner-a", "member", "confirm")
    assert code == 200
    # Move the clock to 14 days before the new due date: new cycle reminds.
    service.today = date(2027, 5, 26)  # 2027-06-09 minus 14 days
    sent = service.scan_reminders()
    assert {"doc_id": "doc-14d", "days_before": 14,
            "due": "2027-06-09"} in sent


# ---- AC2: confirm advances next_review_at by the category cycle ----

def test_confirm_advances_sop_180_days(svc):
    service, _, _ = svc
    code, body = service.review("doc-14d", "owner-a", "member", "confirm")
    assert code == 200
    # 2026-12-11 + 180 days = 2027-06-09.
    assert body["data"]["next_review_at"] == "2027-06-09"
    assert body["data"]["status"] == "active"


def test_confirm_advances_policy_365_days(svc):
    service, _, _ = svc
    code, body = service.review("doc-13d", "owner-b", "member", "confirm")
    assert code == 200
    # 2026-12-10 + 365 days = 2027-12-10.
    assert body["data"]["next_review_at"] == "2027-12-10"


def test_confirm_advances_guide_90_days(svc):
    service, _, _ = svc
    code, body = service.review("doc-3d", "owner-a", "member", "confirm")
    assert code == 200
    # 2026-11-30 + 90 days = 2027-02-28.
    assert body["data"]["next_review_at"] == "2027-02-28"


def test_confirm_does_not_change_status_or_version(svc):
    service, _, _ = svc
    code, body = service.review("doc-14d", "owner-a", "member", "confirm")
    assert code == 200
    assert body["data"]["status"] == "active"
    assert body["data"]["version"] == 1


# ---- AC3: offline without reason -> 422; non-owner -> 403 ----

def test_offline_without_reason_422(svc):
    service, _, audit = svc
    code, body = service.review("doc-14d", "owner-a", "member", "offline")
    assert code == 422
    assert body["code"] == 422
    assert service.docs["doc-14d"].status == "active"
    assert audit.records == []


def test_offline_with_reason_200(svc):
    service, _, _ = svc
    code, body = service.review("doc-14d", "owner-a", "member", "offline",
                                reason="内容已废止")
    assert code == 200
    assert body["data"]["status"] == "offline"


def test_non_owner_403(svc):
    service, _, audit = svc
    code, body = service.review("doc-14d", "someone-else", "member",
                                "confirm")
    assert code == 403
    assert body["code"] == 403
    assert service.docs["doc-14d"].next_review_at == date(2026, 12, 11)
    assert audit.records == []


def test_admin_may_review(svc):
    service, _, _ = svc
    code, _ = service.review("doc-14d", "admin-1", "kb_admin", "confirm")
    assert code == 200


def test_owner_may_review(svc):
    service, _, _ = svc
    code, _ = service.review("doc-14d", "owner-a", "member", "update")
    assert code == 200


def test_update_marks_pending_update(svc):
    service, _, _ = svc
    code, body = service.review("doc-3d", "owner-a", "member", "update")
    assert code == 200
    assert body["data"]["status"] == "pending_update"
    assert body["data"]["next_review_at"] == "2026-11-30"


def test_unknown_document_404(svc):
    service, _, _ = svc
    code, body = service.review("doc-nope", "owner-a", "member", "confirm")
    assert code == 404


def test_unknown_action_422(svc):
    service, _, _ = svc
    code, body = service.review("doc-14d", "owner-a", "member", "archive")
    assert code == 422


# ---- AC4: every review writes exactly one audit record (stub assertion) ----

def test_audit_record_written_per_review(svc):
    service, _, audit = svc
    service.review("doc-14d", "owner-a", "member", "confirm")
    service.review("doc-3d", "owner-a", "member", "update")
    service.review("doc-13d", "owner-b", "member", "offline",
                   reason="已合并进新版")
    assert len(audit.records) == 3
    assert audit.records[0] == {
        "actor_id": "owner-a", "doc_id": "doc-14d",
        "action": "confirm", "reason": None}
    assert audit.records[2] == {
        "actor_id": "owner-b", "doc_id": "doc-13d",
        "action": "offline", "reason": "已合并进新版"}


def test_failed_review_writes_no_audit_record(svc):
    service, _, audit = svc
    service.review("doc-14d", "owner-a", "member", "offline")  # 422
    service.review("doc-14d", "someone-else", "member", "confirm")  # 403
    assert audit.records == []


# ---- Overdue list: GET /api/kb/reviews/overdue ----

def test_overdue_lists_only_overdue_active(svc):
    service, _, _ = svc
    rows = service.list_overdue()
    assert [r["id"] for r in rows] == ["doc-overdue-b", "doc-overdue-a"]


def test_overdue_filter_by_owner(svc):
    service, _, _ = svc
    rows = service.list_overdue(owner_id="owner-a")
    assert [r["id"] for r in rows] == ["doc-overdue-a"]
    assert rows[0]["days_overdue"] == 5


def test_overdue_filter_by_category(svc):
    service, _, _ = svc
    rows = service.list_overdue(category="policy")
    assert [r["id"] for r in rows] == ["doc-overdue-b"]


def test_overdue_excludes_offline(svc):
    service, _, _ = svc
    rows = service.list_overdue()
    assert "doc-offline" not in {r["id"] for r in rows}


# ---- M1 (GPT 2026-11-28): persistent reminder registry, send-then-record ----

def test_reminder_not_repeated_after_restart_with_persistent_store(tmp_path):
    store_path = tmp_path / "reminders.json"
    store1 = JsonReminderStore(store_path)
    svc1 = ReviewService(make_docs(), NotificationStub(), AuditLogStub(),
                         today=TODAY, reminder_store=store1)
    assert len(svc1.scan_reminders()) == 2
    assert store_path.exists()
    assert len(store1) == 2
    # Simulate a restart: brand-new service and notifier, same store file.
    notifier2 = NotificationStub()
    store2 = JsonReminderStore(store_path)
    assert len(store2) == 2
    svc2 = ReviewService(make_docs(), notifier2, AuditLogStub(),
                         today=TODAY, reminder_store=store2)
    assert svc2.scan_reminders() == []
    assert notifier2.sent == []


def test_reminder_send_failure_not_recorded_and_retry_succeeds(tmp_path):
    store_path = tmp_path / "reminders.json"
    store = JsonReminderStore(store_path)
    notifier = NotificationStub(fail_doc_ids={"doc-14d"})
    service = ReviewService(make_docs(), notifier, AuditLogStub(),
                            today=TODAY, reminder_store=store)
    sent = service.scan_reminders()
    assert {s["doc_id"] for s in sent} == {"doc-3d"}
    assert [f["doc_id"] for f in service.last_scan_failures] == ["doc-14d"]
    # The failed reminder must NOT be recorded: it is not lost.
    assert not store.has(("doc-14d", date(2026, 12, 11), 14))
    assert store.has(("doc-3d", date(2026, 11, 30), 3))
    # Fix the failure and rescan: the failed reminder is sent, once,
    # and the already-sent one is not duplicated.
    notifier.fail_doc_ids = set()
    retry = service.scan_reminders()
    assert {"doc_id": "doc-14d", "days_before": 14,
            "due": "2026-12-11"} in retry
    assert service.last_scan_failures == []
    assert len(notifier.sent) == 2
    assert store.has(("doc-14d", date(2026, 12, 11), 14))


def test_reminder_failure_does_not_block_other_documents(tmp_path):
    store_path = tmp_path / "reminders.json"
    store = JsonReminderStore(store_path)
    notifier = NotificationStub(fail_doc_ids={"doc-3d"})
    service = ReviewService(make_docs(), notifier, AuditLogStub(),
                            today=TODAY, reminder_store=store)
    sent = service.scan_reminders()
    assert {s["doc_id"] for s in sent} == {"doc-14d"}
    assert len(service.last_scan_failures) == 1


# ---- M2 (GPT 2026-11-28): blank offline reason, duplicate confirm ----

@pytest.mark.parametrize("blank", ["", "   ", "\t\n "])
def test_offline_blank_reason_422(svc, blank):
    service, _, audit = svc
    code, body = service.review("doc-14d", "owner-a", "member", "offline",
                                reason=blank)
    assert code == 422
    assert body["code"] == 422
    assert service.docs["doc-14d"].status == "active"
    assert audit.records == []


def test_duplicate_confirm_same_cycle_422(svc):
    service, _, audit = svc
    code, _ = service.review("doc-14d", "owner-a", "member", "confirm")
    assert code == 200
    code2, body2 = service.review("doc-14d", "owner-a", "member", "confirm")
    assert code2 == 422
    assert body2["code"] == 422
    # The date must not advance a second time.
    assert service.docs["doc-14d"].next_review_at == date(2027, 6, 9)
    assert len(audit.records) == 1


def test_duplicate_confirm_by_admin_same_cycle_422(svc):
    service, _, _ = svc
    code, _ = service.review("doc-14d", "owner-a", "member", "confirm")
    assert code == 200
    code2, _ = service.review("doc-14d", "admin-1", "kb_admin", "confirm")
    assert code2 == 422
    assert service.docs["doc-14d"].next_review_at == date(2027, 6, 9)


def test_confirm_allowed_in_next_cycle_window(svc):
    service, _, _ = svc
    code, _ = service.review("doc-14d", "owner-a", "member", "confirm")
    assert code == 200
    # Move the clock into the new cycle's review window (14 days before
    # the new due date 2027-06-09): a fresh confirm is legitimate.
    service.today = date(2027, 5, 26)
    code2, body2 = service.review("doc-14d", "owner-a", "member", "confirm")
    assert code2 == 200
    # 2027-06-09 + 180 days = 2027-12-06.
    assert body2["data"]["next_review_at"] == "2027-12-06"


# ---- M3 (GPT 2026-11-28): overdue list access control ----

def test_overdue_admin_may_list_all(svc):
    service, _, _ = svc
    code, rows = service.list_overdue_authorized("admin-1", "kb_admin")
    assert code == 200
    assert [r["id"] for r in rows] == ["doc-overdue-b", "doc-overdue-a"]


def test_overdue_owner_lists_only_own(svc):
    service, _, _ = svc
    code, rows = service.list_overdue_authorized("owner-a", "member")
    assert code == 200
    assert [r["id"] for r in rows] == ["doc-overdue-a"]


def test_overdue_owner_requesting_other_owner_403(svc):
    service, _, _ = svc
    code, body = service.list_overdue_authorized(
        "owner-a", "member", owner_id="owner-b")
    assert code == 403
    assert body["code"] == 403


def test_overdue_anonymous_403(svc):
    service, _, _ = svc
    code, body = service.list_overdue_authorized(None, None)
    assert code == 403
    assert body["code"] == 403


def test_overdue_owner_category_filter_still_scoped_to_own(svc):
    service, _, _ = svc
    code, rows = service.list_overdue_authorized(
        "owner-a", "member", category="policy")
    assert code == 200
    # owner-a has no overdue policy document; owner-b's must not leak.
    assert rows == []


# ---- M10 (GPT second-round verdict 2026-11-28) ----
# 通知幂等键 / 跨日失败恢复 / 重复 confirm 落盘持久化

def test_notification_idempotency_key_dedupes_repeat_send():
    notifier = NotificationStub()
    key = "reminder:doc-14d:2026-12-11:14"
    assert notifier.send("owner-a", "doc-14d", 14, date(2026, 12, 11),
                         idempotency_key=key) is True
    # Same key again: recognised as a duplicate, not delivered twice.
    assert notifier.send("owner-a", "doc-14d", 14, date(2026, 12, 11),
                         idempotency_key=key) is False
    assert len(notifier.sent) == 1
    # A different trigger day is a different key: it is delivered.
    assert notifier.send(
        "owner-a", "doc-14d", 3, date(2026, 12, 11),
        idempotency_key="reminder:doc-14d:2026-12-11:3") is True
    assert len(notifier.sent) == 2


def test_reminder_send_then_crash_before_record_still_sends_once(tmp_path):
    store_path = tmp_path / "reminders.json"
    notifier = NotificationStub()
    store1 = JsonReminderStore(store_path)
    svc1 = ReviewService(make_docs(), notifier, AuditLogStub(),
                         today=TODAY, reminder_store=store1)
    assert len(svc1.scan_reminders()) == 2
    assert len(notifier.sent) == 2
    # Simulate a crash between send and record: the record never
    # landed. Fresh empty store, same notifier (its seen idempotency
    # keys survive, like the real notification interface's dedupe).
    store2 = JsonReminderStore(tmp_path / "reminders-lost.json")
    svc2 = ReviewService(make_docs(), notifier, AuditLogStub(),
                         today=TODAY, reminder_store=store2)
    assert svc2.scan_reminders() == []  # re-send seen as duplicate
    assert len(notifier.sent) == 2  # still only two real deliveries
    assert len(store2) == 2  # the window is closed by recording now


def test_failed_reminder_retried_next_day_after_trigger_day(tmp_path):
    store = JsonReminderStore(tmp_path / "reminders.json")
    failures = JsonFailureStore(tmp_path / "failures.json")
    notifier = NotificationStub(fail_doc_ids={"doc-14d"})
    service = ReviewService(make_docs(), notifier, AuditLogStub(),
                            today=TODAY, reminder_store=store,
                            failure_store=failures)
    sent = service.scan_reminders()
    assert {s["doc_id"] for s in sent} == {"doc-3d"}
    assert len(service.last_scan_failures) == 1
    first = service.last_scan_failures[0]
    assert first["doc_id"] == "doc-14d"
    assert first["failed_on"] == "2026-11-27"
    assert first["attempts"] == 1
    assert len(failures) == 1
    # Next day is 13 days before due: NOT a trigger day. Without the
    # pending-failure retry the reminder would be lost forever.
    service.today = date(2026, 11, 28)
    notifier.fail_doc_ids = set()
    retry = service.scan_reminders()
    assert {"doc_id": "doc-14d", "days_before": 14,
            "due": "2026-12-11"} in retry
    assert service.last_scan_failures == []
    assert len(failures) == 0
    assert len(notifier.sent) == 2
    assert store.has(("doc-14d", date(2026, 12, 11), 14))


def test_failure_attempts_increment_across_days(tmp_path):
    store = JsonReminderStore(tmp_path / "reminders.json")
    failures = JsonFailureStore(tmp_path / "failures.json")
    notifier = NotificationStub(fail_doc_ids={"doc-14d"})
    service = ReviewService(make_docs(), notifier, AuditLogStub(),
                            today=TODAY, reminder_store=store,
                            failure_store=failures)
    key = ("doc-14d", date(2026, 12, 11), 14)
    service.scan_reminders()
    rec = failures.get(key)
    assert rec["attempts"] == 1
    assert rec["failed_on"] == "2026-11-27"
    # Still failing the next day: attempts rise, date moves forward.
    service.today = date(2026, 11, 28)
    service.scan_reminders()
    rec = failures.get(key)
    assert rec["attempts"] == 2
    assert rec["failed_on"] == "2026-11-28"
    assert service.last_scan_failures[0]["attempts"] == 2
    # Third day it succeeds: the failure entry is cleared, one delivery.
    service.today = date(2026, 11, 29)
    notifier.fail_doc_ids = set()
    retry = service.scan_reminders()
    assert {"doc_id": "doc-14d", "days_before": 14,
            "due": "2026-12-11"} in retry
    assert len(failures) == 0
    assert len([n for n in notifier.sent
                if n["doc_id"] == "doc-14d"]) == 1


def test_failed_reminder_expires_after_due_date(tmp_path):
    store = JsonReminderStore(tmp_path / "reminders.json")
    failures = JsonFailureStore(tmp_path / "failures.json")
    notifier = NotificationStub(fail_doc_ids={"doc-14d"})
    service = ReviewService(make_docs(), notifier, AuditLogStub(),
                            today=TODAY, reminder_store=store,
                            failure_store=failures)
    service.scan_reminders()
    assert len(failures) == 1
    # Past the due date the reminder is moot: drop it, send nothing.
    service.today = date(2026, 12, 12)
    assert service.scan_reminders() == []
    assert len(failures) == 0
    assert len(service.last_scan_expired) == 1
    assert service.last_scan_expired[0]["doc_id"] == "doc-14d"
    assert notifier.sent == [
        {"owner_id": "owner-a", "doc_id": "doc-3d", "days_before": 3,
         "due": "2026-11-30"}]


def test_duplicate_confirm_blocked_after_restart_with_persistent_store(
        tmp_path):
    confirm_path = tmp_path / "confirms.json"
    store1 = JsonConfirmStore(confirm_path)
    svc1 = ReviewService(make_docs(), NotificationStub(), AuditLogStub(),
                         today=TODAY, confirm_store=store1)
    code, _ = svc1.review("doc-14d", "owner-a", "member", "confirm")
    assert code == 200
    assert store1.get("doc-14d") == (date(2027, 6, 9), TODAY)
    # Restart: new service, same confirm file, same documents (the DB
    # state persists across a restart, so the advanced due date stays).
    store2 = JsonConfirmStore(confirm_path)
    assert store2.get("doc-14d") == (date(2027, 6, 9), TODAY)
    svc2 = ReviewService(list(svc1.docs.values()), NotificationStub(),
                         AuditLogStub(), today=TODAY,
                         confirm_store=store2)
    code2, body2 = svc2.review("doc-14d", "owner-a", "member", "confirm")
    assert code2 == 422
    assert body2["code"] == 422
    assert svc2.docs["doc-14d"].next_review_at == date(2027, 6, 9)
    # Entering the new cycle's review window still allows a fresh confirm.
    svc2.today = date(2027, 5, 26)
    code3, body3 = svc2.review("doc-14d", "owner-a", "member", "confirm")
    assert code3 == 200
    assert body3["data"]["next_review_at"] == "2027-12-06"


def test_confirm_store_record_survives_reload(tmp_path):
    path = tmp_path / "confirms.json"
    first = JsonConfirmStore(path)
    first.record("doc-14d", date(2027, 6, 9), TODAY)
    second = JsonConfirmStore(path)
    assert second.get("doc-14d") == (date(2027, 6, 9), TODAY)
    assert second.get("doc-nope") is None
