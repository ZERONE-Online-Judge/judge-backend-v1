from app.models import Contest
from app.services.contest_roles import ROLE_PERMISSIONS, title_for_scopes
from app.services.contest_visibility import contest_has_ended
from app.services.store import store


def contest_staff_credits(contest: Contest) -> dict | None:
    """Expose display names and public credit groups only when enabled."""
    visible = (
        contest.show_staff_credits_after_end if contest_has_ended(contest)
        else contest.show_staff_credits_before_end
    )
    if not visible:
        return None

    leadership = []
    operators = []
    authors = []
    reviewers = []
    contest_id = contest.contest_id
    accounts = sorted(
        store.contest_operator_accounts(contest_id),
        key=lambda account: account.display_name.casefold(),
    )
    for account in accounts:
        name = account.display_name.strip()
        if not name:
            continue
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
            leadership.append({"name": name, "role": "owner" if "owner" in roles else "master"})
            continue

        # The editor historically persists included roles as checked boxes.
        # Credit the assignment separately from its inherited access.
        if "problem_author" in roles:
            authors.append(name)
            roles.discard("problem_reviewer")
            roles.discard("problems_viewer")
        elif "problem_reviewer" in roles:
            reviewers.append(name)
            roles.discard("problems_viewer")
        if roles - {"problem_author", "problem_reviewer"}:
            operators.append(name)

    if not (leadership or operators or authors or reviewers):
        return None
    leadership.sort(key=lambda member: member["role"] != "owner")
    return {"leadership": leadership, "operators": operators, "authors": authors, "reviewers": reviewers}
