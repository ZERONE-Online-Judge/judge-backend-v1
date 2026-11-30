from dataclasses import dataclass

from app.models import Contest
from app.services.contest_roles import title_for_roles, title_for_scopes
from app.services.contest_visibility import contest_has_ended
from app.services.credit_handles import lookup
from app.services.store import store


@dataclass(frozen=True)
class CreditAssignment:
    name: str
    email: str
    leadership_role: str | None = None


CREDIT_GROUPS = {
    "총괄": ("leadership", "owner"),
    "마스터": ("leadership", "master"),
    "운영진": ("operators", None),
    "출제진": ("authors", None),
    "검수진": ("reviewers", None),
}


def contest_credit_assignments(contest: Contest) -> dict[str, list[CreditAssignment]]:
    """Read the roster only when credits are enabled for this contest phase."""
    visible = (
        contest.show_staff_credits_after_end if contest_has_ended(contest)
        else contest.show_staff_credits_before_end
    )
    if not visible:
        return {}

    groups = {group: [] for group in ("leadership", "operators", "authors", "reviewers")}
    contest_id = contest.contest_id
    accounts = sorted(
        store.contest_operator_accounts(contest_id),
        key=lambda account: account.display_name.casefold(),
    )
    for account in accounts:
        name = account.display_name.strip()
        if not name:
            continue
        roles = account.contest_roles.get(contest_id, [])
        scopes = account.contest_scopes.get(contest_id, [])
        title = title_for_roles(roles) if roles else title_for_scopes(scopes)
        group = CREDIT_GROUPS.get(title)
        if group is None:
            continue
        group_name, role = group
        email = str(account.email).strip().lower()
        groups[group_name].append(CreditAssignment(name, email, role))

    groups["leadership"].sort(key=lambda member: member.leadership_role != "owner")
    return groups


def contest_staff_credits(assignments: dict[str, list[CreditAssignment]]) -> dict | None:
    if not any(assignments.values()):
        return None
    handles = lookup.get([member.email for members in assignments.values() for member in members])
    return {
        group: [
            {"name": member.name, "username": handles.get(member.email),
             **({"role": member.leadership_role} if member.leadership_role else {})}
            for member in members
        ]
        for group, members in assignments.items()
    }
