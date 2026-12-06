"""Verified global grants supplement existing contest-local roles."""

CONTEST_READ_PERMISSIONS = frozenset({
    "contest.view", "contest.settings.view", "contest.problem.view", "contest.problem.resource.view",
    "contest.testcase.view", "contest.generator.view", "contest.participant.view",
    "contest.notice.view", "contest.board.question.view", "contest.staff.view",
    "contest.submission.view", "contest.submission.source.view", "contest.scoreboard.view",
})

# Service-wide editors can operate contests without receiving a local role.
# Keep this explicit: adding a new local role must not silently expand global
# privileges, and logs, owner assignment and contest deletion stay independent.
CONTEST_OPERATION_PERMISSIONS = frozenset({
    "contest.settings.manage", "contest.update_organization", "contest.update_overview",
    "contest.update_rule", "contest.update_schedule", "contest.participant.manage",
    "contest.participant.create", "contest.participant.update", "contest.participant.remove",
    "contest.participant.bulk_create", "contest.participant.preview",
    "contest.board.question.manage", "contest.board.answer.create",
    "contest.notice.manage", "contest.notice.create", "contest.notice.update",
    "contest.notice.delete", "contest.notice.emergency_publish", "contest.staff.manage",
    "contest.scoreboard.manage", "contest.scoreboard.freeze", "contest.scoreboard.unfreeze",
    "contest.scoreboard.setting", "contest.problem.manage", "contest.problem.review",
    "contest.problem.test", "contest.problem.create", "contest.problem.update",
    "contest.problem.delete", "contest.problem.reorder", "contest.problem.resource.manage",
    "contest.testcase.manage", "contest.generator.manage",
})


def contest_permissions(grants: list[str]) -> list[str]:
    can_view = bool({"contest.admin.view", "contest.update"}.intersection(grants))
    permissions = set(CONTEST_READ_PERMISSIONS if can_view else ())
    if "contest.update" in grants:
        permissions.update(CONTEST_OPERATION_PERMISSIONS)
    if can_view:
        if "audit_log.view" in grants:
            permissions.add("contest.audit.view")
        if "access_log.view" in grants:
            permissions.add("contest.access_log.view")
        if "mail.logs.view" in grants:
            permissions.add("contest.mail.logs.view")
    return sorted(permissions)


def has_service_permission(account, *permissions: str) -> bool:
    return account.is_service_master or bool(set(permissions).intersection(account.service_permissions))
