# clawhunt-1956-kb-review

ClawHunt #1956 样品仓（任务编码 S3-KB-024）：会员空间平台 · 文档复审提醒与复审确认接口。

实现每日扫描 `next_review_at`：到期前 14 天与 3 天各给文档负责人发一次站内提醒（通知接口用桩，不重复发送）；`POST /api/kb/documents/{id}/review {action, reason}`：confirm（内容仍有效，`next_review_at` 按类别复审周期顺延）、update（标记待更新，要求随后上传新版本）、offline（必填原因，文档下线）；`GET /api/kb/reviews/overdue` 供知识管理员与文档负责人查看逾期清单（按负责人、类别筛选，他人返回 403）。只有文档负责人与知识管理员可执行复审；每次复审写审计日志（审计接口 S2-AUDIT 用桩）。

提醒去重登记落盘保存（`JsonReminderStore`，见下），服务重启后仍不重发；发送失败不登记，下次扫描重试，不漏发。offline 原因拒绝纯空白字符串；同一复审周期内重复 confirm 返回 422，不再顺延，重复 confirm 登记同样落盘保存，重启后仍拦截。

通知带确定性幂等键（`reminder:{doc_id}:{due}:{days_before}`）：发送成功、落盘登记之间的窗口靠幂等键兜底，同一键重复投递只发一次。发送失败记进落盘的失败登记（含失败日期与重试次数），跨日后仍重试，不漏发；失败不阻塞其他文档。

只用虚构测试数据，不含任何真实个人信息、企业信息与客户名称。

## 复审周期（类别配置，虚构）

| 类别 | 周期 |
| --- | --- |
| sop | 180 天 |
| policy | 365 天 |
| guide | 90 天 |

## 接口

```http
POST /api/kb/documents/{id}/review
{"action": "confirm" | "update" | "offline", "reason": "可选，offline 必填"}
```

- confirm：`next_review_at` 按类别周期顺延，状态保持 active；同一复审周期内重复 confirm 返回 422，不再顺延（新周期进入复审窗口后再次 confirm 才允许）。
- update：状态置为 `pending_update`，随后须上传新版本。
- offline：`reason` 缺失或纯空白返回 422；文档状态置为 `offline`。
- 非负责人且非知识管理员调用返回 403；未知文档返回 404；未知 action 返回 422。

```http
GET /api/kb/reviews/overdue?owner_id=&category=
```

只返回仍 active 且已过 `next_review_at` 的文档，按到期日升序，可按负责人与类别筛选。访问权限控制：知识管理员可查全部；文档负责人只查自己的（不传负责人筛选时自动只限本人，查他人返回 403）；未登录调用返回 403。内部无权限的清单函数 `list_overdue` 不是接口，不得直接对外暴露，须经 `list_overdue_authorized` 的权限检查。

## 提醒规则

每日扫描一次：到期前 14 天与 3 天各提醒一次；同一文档同一周期内同一触发日只提醒一次（重复扫描不重发）；confirm 顺延后进入新周期，到新触发日再提醒。

提醒去重登记是持久化的（`src/reminder_store.py` 的 `JsonReminderStore`）：已提醒键（doc_id、next_review_at、days_before）写进 JSON 文件，服务重启后重新加载，仍不重发；写盘是原子写（先写同目录临时文件再改名），写一半损坏不会丢登记。正式交付时同一键形映射到数据库表（如 `reminder_sent(doc_id, next_review_at, days_before)`，三列唯一约束），键形与先发后记的顺序不变。顺序是先发送、发送成功后才登记：发送失败不登记、不记入已提醒，本次失败记进 `last_scan_failures`，下次扫描重试同一提醒，不漏发；失败不阻塞其他文档的提醒。

幂等键（`reminder:{doc_id}:{due}:{days_before}`）：每次发送都带这个键，通知接口按 key 去重，同一键重复投递只发一次。发送成功、落盘登记之间的窗口就靠它兜底：进程在窗口内崩溃，下次扫描用同一键重发，接口认出已发过，不再重复投递。正式交付时 S3-NOTIF 真实接口须按同一键去重。

跨日失败恢复（`JsonFailureStore`）：失败登记落盘保存，每条含失败日期（`failed_on`）与重试次数（`attempts`）。每次扫描先重试待处理失败，再扫触发日：触发日失败后，次日即使已不是触发日（14 天变 13 天）仍重试，直到成功、文档换周期或到期日已过；到期日已过则丢弃该条，逾期清单仍能看到文档。失败不阻塞其他文档。

重复 confirm 登记（`JsonConfirmStore`）：上次 confirm 产生的新到期日与确认日期落盘保存，与提醒登记同一原子写机制；重启后重新加载，同一周期重复 confirm 仍返回 422。进入新周期复审窗口后再次 confirm 才允许。

## 一键复跑

```bash
bash setup.sh
```

依次跑：1/3 pytest；2/3 变异自证（10 个变异全部被测试抓住）；3/3 MANIFEST 核验。全部通过打印 `SELFTEST: PASS`。

## 预期输出

```text
== 1/3 pytest ==
45 passed
== 2/3 mutation check ==
MUTATION CHECK: PASS (mutants caught 10/10)
== 3/3 MANIFEST check ==
MANIFEST: OK
SELFTEST: PASS
```

## 边界说明（纯函数、通知桩、审计桩各到哪里）

- 纯函数（可由单元测试完全验证）：提醒触发日判定（14 天 / 3 天）、类别周期顺延日期算术（sop +180、policy +365、guide +90）、逾期筛选与排序、去重键判定。以上用冻结时间 2026-11-27 的测试逐项核对，期望值与字面日期一致。
- 通知桩 `NotificationStub`（只能验证调用，不能验证真实发送）：测试只断言桩的 `send` 被调用时参数正确、失败时抛错、失败后不登记且可重试。桩断言不能当成真实接口验证：真实 S3-NOTIF 的投递、重试、收件箱落库与渲染，须在联调时对真实接口另测，本样品不声称已验证。
- 审计桩 `AuditLogStub`（只能验证调用，不能验证真实落库）：测试只断言每次成功复审调一次 `append` 且字段一致、失败复审不调。桩断言不能当成真实接口验证：真实 S2-AUDIT 的持久化、查询与留存，须在联调时对真实接口另测，本样品不声称已验证。
- 持久化登记（可由测试验证）：`JsonReminderStore` 落盘文件在重启后仍去重、发送失败不登记且可重发；`JsonFailureStore` 落盘保存失败日期与重试次数，跨日重试可测；`JsonConfirmStore` 落盘保存上次 confirm，重启后重复 confirm 仍拦截。正式交付的数据库表版须用同一键形与同一顺序另测，不在本样品的验证范围内。

## 验收对照

| 验收标准 | 对照 |
| --- | --- |
| 1. 冻结时间测试：到期前 14 天与 3 天各提醒一次，不重复 | 冻结今天为 2026-11-27：到期日 2026-12-11 的文档在 14 天触发日提醒，到期日 2026-11-30 的文档在 3 天触发日提醒；13 天前不提醒；同一周期重复扫描 3 次只发 2 条；confirm 顺延后新周期到触发日再提醒。登记落盘：重启后同一登记文件仍去重，不重发；发送失败不登记，下次扫描重试，不漏发。幂等键：同一键重复投递只发一次，发送成功、落盘登记之间的窗口靠幂等键兜底。跨日恢复：触发日失败记失败日期与重试次数，次日即使已不是触发日仍重试，直到成功或到期日已过。测试 test_reminder_at_14_days、test_reminder_at_3_days、test_no_reminder_at_13_days、test_reminder_not_repeated_same_cycle、test_reminder_sent_again_next_cycle_after_confirm、test_reminder_not_repeated_after_restart_with_persistent_store、test_reminder_send_failure_not_recorded_and_retry_succeeds、test_reminder_failure_does_not_block_other_documents、test_notification_idempotency_key_dedupes_repeat_send、test_reminder_send_then_crash_before_record_still_sends_once、test_failed_reminder_retried_next_day_after_trigger_day、test_failure_attempts_increment_across_days、test_failed_reminder_expires_after_due_date |
| 2. confirm 后 next_review_at 按类别周期顺延正确 | sop 2026-12-11 + 180 天 = 2027-06-09；policy 2026-12-10 + 365 天 = 2027-12-10；guide 2026-11-30 + 90 天 = 2027-02-28。同一周期重复 confirm 返回 422 且日期不再顺延；进入新周期复审窗口后再次 confirm 才允许，2027-06-09 + 180 天 = 2027-12-06。重复 confirm 登记落盘保存，重启后仍拦截。测试 test_confirm_advances_sop_180_days、test_confirm_advances_policy_365_days、test_confirm_advances_guide_90_days、test_duplicate_confirm_same_cycle_422、test_duplicate_confirm_by_admin_same_cycle_422、test_confirm_allowed_in_next_cycle_window、test_duplicate_confirm_blocked_after_restart_with_persistent_store、test_confirm_store_record_survives_reload |
| 3. offline 未填原因返回 422；非负责人调用返回 403 | offline 无 reason 返回 422 且状态不变；reason 为空串、纯空格或纯空白字符同样返回 422；非负责人 confirm 返回 403 且日期不变；知识管理员可复审。逾期清单加权限控制：知识管理员可查全部，负责人只查自己的，查他人或未登录返回 403。测试 test_offline_without_reason_422、test_offline_blank_reason_422、test_offline_with_reason_200、test_non_owner_403、test_admin_may_review、test_overdue_admin_may_list_all、test_overdue_owner_lists_only_own、test_overdue_owner_requesting_other_owner_403、test_overdue_anonymous_403、test_overdue_owner_category_filter_still_scoped_to_own |
| 4. 每次复审写一条审计记录（桩断言） | 3 次成功复审写 3 条审计记录（actor、doc、action、reason 逐项一致）；422/403 的失败复审不写记录。测试 test_audit_record_written_per_review、test_failed_review_writes_no_audit_record |

## 对接点

- 通知接口：本样品用 `NotificationStub`（站内提醒发送桩）；正式交付时替换为 S3-NOTIF 的真实通知接口，触发日与去重键（doc_id、next_review_at、days_before）不变，发送须带幂等键 `reminder:{doc_id}:{due}:{days_before}`，真实接口须按同一键去重。去重登记正式版落到数据库表（`reminder_sent`，三列唯一约束），先发后记的顺序不变；失败登记正式版落到数据库表（失败日期、重试次数），跨日重试与告警在联调时对真实接口另测，桩测试只验证调用与失败处理。重复 confirm 登记正式版同样落表（doc_id、新到期日、确认日期）。
- 审计日志：本样品用 `AuditLogStub`（S2-AUDIT 桩）；正式交付时替换为 S2-AUDIT 的真实审计接口，每次复审写一条记录，字段不变。桩测试只验证调用，真实落库与查询在联调时另测。
- 逾期清单权限：正式交付时 `list_overdue_authorized` 的权限判定挂到 FastAPI 路由的登录态与角色上（kb_admin 查全部，负责人只查自己，他人 403）；角色名以核心团队确认为准，见提案待确认问题。
- 核心逻辑在 `src/review.py`（纯 Python，无框架依赖），提醒登记在 `src/reminder_store.py`，正式交付时同一份逻辑挂到 FastAPI 路由上，状态码与响应字段不变。
