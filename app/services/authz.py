import hmac
from fastapi import Request

from app.models import ContestStatus, StaffAccount
from app.services.errors import authentication_required, not_found, permission_denied, scope_denied
from app.services.participant_access import require_problem_access
from app.services.store import store
from app.settings import settings


def bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def require_staff(request: Request, *, read_only: bool = False) -> StaffAccount:
    if request.headers.get("x-core-admin-session") is not None:
        return require_service_master(request, "contest.admin.view", "contest.update")
    token = bearer_token(request)
    account = (store.get_staff_by_access_token(token, touch=False) if read_only else store.get_staff_by_access_token(token)) if token else None
    if not account and token:
        account = store.get_staff_by_general_access_token(token, touch=False) if read_only else store.get_staff_by_general_access_token(token)
    if not account:
        raise authentication_required("Staff or general operator access token is required.")
    return account


def require_service_master(request: Request, *permissions: str) -> StaffAccount:
    central_session = request.headers.get("x-core-admin-session")
    if central_session is not None:
        from app.services import sso_client

        key = settings.core_admin_token.get_secret_value() if settings.core_admin_token else ""
        token = bearer_token(request) or ""
        if len(key) < 32 or not hmac.compare_digest(token.encode(), key.encode()) or not sso_client.enabled():
            raise authentication_required("Core admin credentials are required.")
        identity = sso_client.inspect_cookie(central_session)
        if not identity.is_service_master and not set(permissions).intersection(identity.permissions):
            raise permission_denied("Service master permission is required.")
        account = StaffAccount(staff_account_id=identity.account_id, email=identity.email,
                               display_name=identity.display_name, is_service_master=identity.is_service_master,
                               service_permissions=identity.permissions)
        account._sso_account_id = identity.account_id
        account._sso_handle = identity.handle
        request.state.core_admin_actor = account
        return account
    account = require_staff(request)
    if not account.is_service_master and not set(permissions).intersection(account.service_permissions):
        raise permission_denied("Service master permission is required.")
    return account


def has_contest_permission(account: StaffAccount, contest_id: str, permission: str) -> bool:
    from app.services.service_permissions import contest_permissions

    if permission in contest_permissions(account.service_permissions):
        return True
    scopes = account.contest_scopes.get(contest_id, [])
    if (
        account.is_service_master or "contest.*" in scopes or permission in scopes
        or (permission == "contest.problem.view" and "contest.problem.review" in scopes)
        or (permission == "contest.mail.logs.view" and "contest.audit.view" in scopes)
    ):
        return True
    if not scopes:
        return False
    if permission in {"contest.notice.view", "contest.board.question.view"}:
        return True
    if permission == "contest.problem.view":
        contest = store.get_contest(contest_id)
        return bool(contest and contest.status == ContestStatus.RUNNING)
    return False


def is_contest_master(account: StaffAccount, contest_id: str) -> bool:
    return account.is_service_master or "contest.*" in account.contest_scopes.get(contest_id, [])


def require_contest_role_assignment(account: StaffAccount, contest_id: str, roles: list[str] | None) -> None:
    """Do not turn operational management into independent log/master grants."""
    if roles is None or is_contest_master(account, contest_id):
        return
    from app.services.contest_roles import permissions_for_roles

    requested = set(permissions_for_roles(roles))
    if "contest.*" in requested:
        raise permission_denied("대회 마스터 권한은 대회 마스터만 변경할 수 있습니다.")
    independent_logs = {"contest.audit.view", "contest.access_log.view", "contest.mail.logs.view"}
    if "contest.audit.view" in requested:
        # Legacy local audit roles can also read mail logs. Delegation must
        # account for that effective access, not only the explicit role list.
        requested.add("contest.mail.logs.view")
    if any(not has_contest_permission(account, contest_id, permission)
           for permission in requested.intersection(independent_logs)):
        raise permission_denied("보유하지 않은 운영·접속·이메일 로그 조회 권한은 다른 운영자에게 부여할 수 없습니다.")


def require_contest_staff(request: Request, contest_id: str, *permissions: str, read_only: bool = False) -> StaffAccount:
    account = require_staff(request, read_only=read_only)
    if not is_contest_master(account, contest_id) and not any(
        has_contest_permission(account, contest_id, permission) for permission in (permissions or ("contest.view",))
    ):
        raise scope_denied()
    if store.is_contest_deleted(contest_id):
        raise not_found("대회를 찾을 수 없습니다.")
    request.state.operator_access = (contest_id, account)
    return account


def require_participant(request: Request, contest_id: str, *, submitting: bool = False) -> dict:
    token = bearer_token(request)
    session = store.get_participant_by_access_token(contest_id, token) if token else None
    if not session and token:
        # Enforce contest restrictions before the token-kind error; callers
        # cannot turn a blocked participant into a public/general fallback.
        general_participant = store.get_participant_by_general_access_token(contest_id, token)
        if submitting and general_participant:
            require_problem_access(
                store.get_contest(contest_id), general_participant["team"], general_participant["member"], submitting=True,
            )
    if not session:
        raise authentication_required("Participant access token is required.")
    return session
