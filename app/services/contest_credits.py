from dataclasses import dataclass

from app.models import Contest
from app.services.contest_roles import ROLE_PERMISSIONS, title_for_scopes
from app.services.contest_visibility import contest_has_ended
from app.services.credit_handles import lookup
from app.services.store import store


@dataclass(frozen=True)
class CreditAssignment:
    name: str
    email: str
    leadership_role: str | None = None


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
        email = str(account.email).strip().lower()
        roles = ROLE_PERMISSIONS.keys() & account.contest_roles.get(contest_id, [])
        if not roles:
            # Older assignments can have scopes without a full role selection.
            fallback = {
                "총괄": "owner", "마스터": "master", "출제진": "problem_author",
                "검수진": "problem_reviewer", "운영진": "problems_viewer",
            }.get(title_for_scopes(account.contest_scopes.get(contest_id, [])))
            if fallback:
                roles.add(fallback)
        if roles & {"owner", "master"}:
            role = "owner" if "owner" in roles else "master"
            groups["leadership"].append(CreditAssignment(name, email, role))
            continue

        assignment = CreditAssignment(name, email)
        # Older operator forms saved the entire inherited chain for authors.
        # Where author and reviewer are both explicitly stored without that
        # chain, the member belongs to both groups.
        inherited_review = {"problem_author", "problem_reviewer", "problems_viewer"} <= roles
        if "problem_author" in roles:
            groups["authors"].append(assignment)
        if "problem_reviewer" in roles and not inherited_review:
            groups["reviewers"].append(assignment)
        if roles and not roles & {"problem_author", "problem_reviewer"}:
            groups["operators"].append(assignment)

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
