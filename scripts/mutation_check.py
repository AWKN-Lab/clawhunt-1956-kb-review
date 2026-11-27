#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""变异自证：证明测试真能抓住回归，不是恒绿。

A 相：原样跑 pytest 全过。
B 相：依次注入 10 个变异（每次只改一处，跑完立即恢复并核对 SHA256）：
  M1 提醒触发日 14 改 13，预期 test_reminder_at_14_days 失败；
  M2 confirm 顺延改成不顺延，预期 test_confirm_advances_sop_180_days 失败；
  M3 删掉 offline 原因必填校验，预期 test_offline_without_reason_422 失败；
  M4 删掉审计记录写入，预期 test_audit_record_written_per_review 失败；
  M5 删掉 offline 空白原因校验，预期 test_offline_blank_reason_422 失败；
  M6 关掉重复 confirm 拦截，预期 test_duplicate_confirm_same_cycle_422 失败；
  M7 关掉逾期清单的他人越权拦截，预期
  test_overdue_owner_requesting_other_owner_403 失败；
  M8 关掉通知幂等键去重，预期
  test_notification_idempotency_key_dedupes_repeat_send 失败；
  M9 关掉待处理失败重试，预期
  test_failed_reminder_retried_next_day_after_trigger_day 失败；
  M10 关掉重复 confirm 落盘登记，预期
  test_duplicate_confirm_blocked_after_restart_with_persistent_store 失败。
任一相不符合预期即 exit 1；全部符合打印 MUTATION CHECK: PASS。
用法：python3 scripts/mutation_check.py [pytest解释器]
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "src" / "review.py"

MUTANTS = [
    (
        "M1-reminder-day-14-to-13",
        TARGET,
        "REMINDER_DAYS = (14, 3)",
        "REMINDER_DAYS = (13, 3)  # MUTATED: 14-day trigger changed to 13",
        ["tests/test_review.py::test_reminder_at_14_days"],
    ),
    (
        "M2-confirm-no-advance",
        TARGET,
        "            doc.next_review_at = doc.next_review_at + timedelta(days=cycle)",
        "            doc.next_review_at = doc.next_review_at  # MUTATED: no advance",
        ["tests/test_review.py::test_confirm_advances_sop_180_days"],
    ),
    (
        "M3-offline-reason-not-required",
        TARGET,
        '        if action == "offline" and (reason is None or not reason.strip()):',
        '        if False:  # MUTATED: offline reason check disabled',
        ["tests/test_review.py::test_offline_without_reason_422"],
    ),
    (
        "M4-audit-record-dropped",
        TARGET,
        "        self.audit.append(actor_id, doc.id, action, reason)",
        "        pass  # MUTATED: audit record not written",
        ["tests/test_review.py::test_audit_record_written_per_review"],
    ),
    (
        "M5-offline-blank-reason-allowed",
        TARGET,
        '        if action == "offline" and (reason is None or not reason.strip()):',
        '        if action == "offline" and reason is None:  # MUTATED: blank reason allowed',
        ["tests/test_review.py::test_offline_blank_reason_422"],
    ),
    (
        "M6-duplicate-confirm-guard-off",
        TARGET,
        "                if doc.next_review_at == new_due and self.today < window_start:",
        "                if False:  # MUTATED: duplicate confirm guard disabled",
        ["tests/test_review.py::test_duplicate_confirm_same_cycle_422"],
    ),
    (
        "M7-overdue-other-owner-allowed",
        TARGET,
        '        if owner_id is not None and owner_id != caller_id:',
        '        if False:  # MUTATED: overdue cross-owner check disabled',
        ["tests/test_review.py::test_overdue_owner_requesting_other_owner_403"],
    ),
    (
        "M8-idempotency-dedupe-off",
        TARGET,
        "            if idempotency_key in self.seen_keys:",
        "            if False:  # MUTATED: idempotency dedupe disabled",
        ["tests/test_review.py::test_notification_idempotency_key_dedupes_repeat_send"],
    ),
    (
        "M9-pending-failure-retry-off",
        TARGET,
        "                result, error = self._attempt_reminder(doc, key)  # pending retry",
        '                result, error = "failed", "mutated"  # MUTATED: pending retry disabled',
        ["tests/test_review.py::test_failed_reminder_retried_next_day_after_trigger_day"],
    ),
    (
        "M10-confirm-record-not-persisted",
        TARGET,
        "                self.confirm_store.record(doc.id, doc.next_review_at, self.today)",
        "                pass  # MUTATED: confirm record not persisted",
        ["tests/test_review.py::test_duplicate_confirm_blocked_after_restart_with_persistent_store"],
    ),
]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(py: str, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [py, "-m", "pytest", "-q", *args],
        cwd=ROOT, capture_output=True, text=True, timeout=600,
    )


def main() -> int:
    py = sys.argv[1] if len(sys.argv) > 1 else sys.executable
    original = TARGET.read_text(encoding="utf-8")
    sha_before = sha(TARGET)

    a = run(py, ["tests/"])
    last = a.stdout.strip().splitlines()[-1] if a.stdout.strip() else ""
    print("A-phase:", last)
    if a.returncode != 0:
        print("MUTATION CHECK: FAIL (A phase did not pass)")
        print(a.stdout[-2000:], a.stderr[-2000:])
        return 1

    caught = 0
    for name, target, anchor, mutated, tests in MUTANTS:
        assert anchor in original, f"mutation anchor not found: {name}"
        target.write_text(original.replace(anchor, mutated, 1),
                          encoding="utf-8")
        try:
            b = run(py, tests)
        finally:
            target.write_text(original, encoding="utf-8")
        ok = b.returncode != 0 and sha(target) == sha_before
        print(f"{name}: returncode={b.returncode} "
              f"restored_sha_ok={sha(target) == sha_before}")
        if not ok:
            print(f"MUTATION CHECK: FAIL ({name} not caught or file not restored)")
            print(b.stdout[-2000:], b.stderr[-2000:])
            return 1
        caught += 1

    c = run(py, ["tests/"])
    last = c.stdout.strip().splitlines()[-1] if c.stdout.strip() else ""
    print("C-phase:", last)
    if c.returncode != 0 or sha(TARGET) != sha_before:
        print("MUTATION CHECK: FAIL (C phase did not pass or file changed)")
        return 1

    print(f"MUTATION CHECK: PASS (mutants caught {caught}/{len(MUTANTS)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
