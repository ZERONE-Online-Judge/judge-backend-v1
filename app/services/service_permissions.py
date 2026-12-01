"""Verified global grants supplement existing contest-local roles."""

CONTEST_READ_PERMISSIONS = frozenset({
    "contest.view", "contest.settings.view", "contest.problem.view", "contest.problem.resource.view",
    "contest.testcase.view", "contest.generator.view", "contest.participant.view",
    "contest.notice.view", "contest.board.question.view", "contest.staff.view",
    "contest.submission.view", "contest.submission.source.view", "contest.scoreboard.view",
})


def contest_permissions(grants: list[str]) -> list[str]:
    permissions = set(CONTEST_READ_PERMISSIONS if "contest.admin.view" in grants else ())
    if "contest.update" in grants:
        permissions.update({"contest.view", "contest.settings.manage"})
    if "contest.admin.view" in grants:
        if "audit_log.view" in grants:
            permissions.add("contest.audit.view")
        if "access_log.view" in grants:
            permissions.add("contest.access_log.view")
        if "mail.logs.view" in grants:
            permissions.add("contest.mail.logs.view")
    return sorted(permissions)


def has_service_permission(account, *permissions: str) -> bool:
    return account.is_service_master or bool(set(permissions).intersection(account.service_permissions))
