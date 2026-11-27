# clawhunt-1956-kb-review

ClawHunt #1956 样品仓（任务编码 S3-KB-024）：会员空间平台 · 文档复审提醒与复审确认接口。

实现每日扫描 `next_review_at`：到期前 14 天与 3 天各给文档负责人发一次站内提醒（通知接口用桩，不重复发送）；`POST /api/kb/documents/{id}/review {action, reason}`：confirm（内容仍有效，`next_review_at` 按类别复审周期顺延）、update（标记待更新，要求随后上传新版本）、offline（必填原因，文档下线）；`GET /api/kb/reviews/overdue` 供知识管理员查看逾期清单（按负责人、类别筛选）。只有文档负责人与知识管理员可执行复审；每次复审写审计日志（审计接口 S2-AUDIT 用桩）。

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

- confirm：`next_review_at` 按类别周期顺延，状态保持 active。
- update：状态置为 `pending_update`，随后须上传新版本。
- offline：`reason` 缺失返回 422；文档状态置为 `offline`。
- 非负责人且非知识管理员调用返回 403；未知文档返回 404；未知 action 返回 422。

```http
GET /api/kb/reviews/overdue?owner_id=&category=
```

只返回仍 active 且已过 `next_review_at` 的文档，按到期日升序，可按负责人与类别筛选。

## 提醒规则

每日扫描一次：到期前 14 天与 3 天各提醒一次；同一文档同一周期内同一触发日只提醒一次（重复扫描不重发）；confirm 顺延后进入新周期，到新触发日再提醒。

## 一键复跑

```bash
bash setup.sh
```

依次跑：1/3 pytest；2/3 变异自证（4 个变异全部被测试抓住）；3/3 MANIFEST 核验。全部通过打印 `SELFTEST: PASS`。

## 预期输出

```text
== 1/3 pytest ==
24 passed
== 2/3 mutation check ==
MUTATION CHECK: PASS (mutants caught 4/4)
== 3/3 MANIFEST check ==
MANIFEST: OK
SELFTEST: PASS
```

## 验收对照

| 验收标准 | 对照 |
| --- | --- |
| 1. 冻结时间测试：到期前 14 天与 3 天各提醒一次，不重复 | 冻结今天为 2026-11-27：到期日 2026-12-11 的文档在 14 天触发日提醒，到期日 2026-11-30 的文档在 3 天触发日提醒；13 天前不提醒；同一周期重复扫描 3 次只发 2 条；confirm 顺延后新周期到触发日再提醒。测试 test_reminder_at_14_days、test_reminder_at_3_days、test_no_reminder_at_13_days、test_reminder_not_repeated_same_cycle、test_reminder_sent_again_next_cycle_after_confirm |
| 2. confirm 后 next_review_at 按类别周期顺延正确 | sop 2026-12-11 + 180 天 = 2027-06-09；policy 2026-12-10 + 365 天 = 2027-12-10；guide 2026-11-30 + 90 天 = 2027-02-28。测试 test_confirm_advances_sop_180_days、test_confirm_advances_policy_365_days、test_confirm_advances_guide_90_days |
| 3. offline 未填原因返回 422；非负责人调用返回 403 | offline 无 reason 返回 422 且状态不变；非负责人 confirm 返回 403 且日期不变；知识管理员可复审。测试 test_offline_without_reason_422、test_offline_with_reason_200、test_non_owner_403、test_admin_may_review |
| 4. 每次复审写一条审计记录（桩断言） | 3 次成功复审写 3 条审计记录（actor、doc、action、reason 逐项一致）；422/403 的失败复审不写记录。测试 test_audit_record_written_per_review、test_failed_review_writes_no_audit_record |

## 对接点

- 通知接口：本样品用 `NotificationStub`（站内提醒发送桩）；正式交付时替换为 S3-NOTIF 的真实通知接口，触发日与去重键（doc_id、next_review_at、days_before）不变。
- 审计日志：本样品用 `AuditLogStub`（S2-AUDIT 桩）；正式交付时替换为 S2-AUDIT 的真实审计接口，每次复审写一条记录，字段不变。
- 核心逻辑在 `src/review.py`（纯 Python，无框架依赖），正式交付时同一份逻辑挂到 FastAPI 路由上，状态码与响应字段不变。
