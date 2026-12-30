"""Contest's protected connection to the independent identity service."""

import re
from functools import lru_cache
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, EmailStr, Field, ValidationError

from app.services.errors import AppError
from app.settings import settings


COOKIE = "zoj_identity"
ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_ACTION = re.compile(
    r"session|logout|profile|contest-qualifications|certification-event|certification-application"
    r"|accounts/(?:by-email|[A-Za-z0-9_-]{1,64})"
    r"|sessions/[A-Za-z0-9_-]{1,64}/introspect|mail(?:/[A-Za-z0-9_-]{1,64}(?:/cancel)?)?"
)


class Identity(BaseModel):
    account_id: str = Field(pattern=ID_PATTERN)
    session_id: str = Field(pattern=ID_PATTERN)
    email: EmailStr
    display_name: str = Field(min_length=1, max_length=120)
    handle: str | None = None
    is_service_master: bool = False
    permissions: list[str] = Field(default_factory=list)
    membership_email: EmailStr | None = None
    expires_at: int


def enabled() -> bool:
    return bool(settings.sso_api_url or settings.sso_client_secret)


@lru_cache(maxsize=1)
def _http():
    return httpx.Client(timeout=httpx.Timeout(5, connect=2), trust_env=False)


def call(action: str, body: dict, *, timeout: float | None = None) -> dict:
    if not _ACTION.fullmatch(action):
        raise ValueError("Unknown ZOJ SSO action")
    base = settings.sso_api_url.strip().rstrip("/")
    parsed = urlsplit(base)
    secret = settings.sso_client_secret.get_secret_value() if settings.sso_client_secret else ""
    if (
        parsed.scheme not in ({"https"} if settings.app_env == "production" else {"https", "http"})
        or not parsed.hostname or parsed.username or parsed.password
        or parsed.fragment or parsed.query or parsed.path != "/api" or len(secret) < 32
    ):
        raise AppError(503, "sso_not_configured", "ZOJ SSO 연결 설정을 확인해 주세요.")
    try:
        response = _http().post(
            f"{base}/services/contest/{action}",
            headers={"Authorization": f"Bearer {secret}"},
            json=body,
            **({"timeout": timeout} if timeout is not None else {}),
        )
    except httpx.HTTPError as error:
        raise AppError(503, "sso_unavailable", "ZOJ SSO에 연결할 수 없습니다.") from error
    try:
        result = response.json()
        if response.status_code in {401, 403} and result.get("error", {}).get("code") == "account_suspended":
            raise AppError(401, "account_suspended", "이 계정은 이용이 정지되었습니다.",
                           {"reason": result["error"].get("details", {}).get("reason", "")})
        if response.status_code in {401, 404}:
            code = result["error"]["code"]
            if action == "certification-application" and code == "application_not_found":
                raise AppError(404, code, "인증 대회 신청서를 찾을 수 없습니다.")
            if code in {"authentication_required", "account_not_found"}:
                raise AppError(response.status_code, code, "ZOJ SSO 계정 또는 세션을 확인할 수 없습니다.")
            if code == "mail_not_found" and action.startswith("mail/") and response.status_code == 404:
                raise AppError(404, code, "공통 메일 발송 기록을 찾을 수 없습니다.")
        if action == "mail" and response.status_code == 409 and result["error"]["code"] == "mail_delivery_conflict":
            raise AppError(409, "mail_delivery_conflict", "이미 등록된 메일의 발송 정보가 일치하지 않습니다.")
        if action == "mail" and response.status_code in {413, 422}:
            raise AppError(422, "mail_invalid", "공통 메일의 발송 정보를 확인해 주세요.")
        if not response.is_success:
            raise ValueError("SSO request was rejected")
        data = result["data"]
        if not isinstance(data, dict):
            raise ValueError("Invalid ZOJ SSO response")
        return data
    except (ValueError, TypeError, KeyError) as error:
        raise AppError(503, "sso_unavailable", "ZOJ SSO 응답을 확인할 수 없습니다.") from error


def _identity(result: dict) -> Identity:
    try:
        return Identity.model_validate(result)
    except ValidationError as error:
        raise AppError(503, "sso_unavailable", "ZOJ SSO 계정 정보를 확인할 수 없습니다.") from error


def inspect_cookie(token: str | None) -> Identity:
    if not token or len(token) > 512:
        raise AppError(401, "authentication_required", "ZOJ SSO로 로그인해 주세요.")
    return _identity(call("session", {"session_token": token}))


def introspect(session_id: str) -> Identity | None:
    if not re.fullmatch(ID_PATTERN, session_id):
        return None
    try:
        identity = _identity(call(f"sessions/{session_id}/introspect", {}))
    except AppError as error:
        if error.code == "account_suspended":
            raise
        if error.status_code in {401, 404}:
            return None
        raise
    return identity if identity.session_id == session_id else None


def claims_for(identity: Identity) -> dict:
    return {"sso_session_id": identity.session_id, "sso_account_id": identity.account_id}


def membership_email(email: str) -> str:
    """Invitations made with a changed email still bind to the same account."""
    if not enabled():
        return email
    try:
        account = call("accounts/by-email", {"email": email})
    except AppError as error:
        if error.status_code == 404 and error.code == "account_not_found":
            return email
        raise
    return str(account.get("membership_email") or account["email"]).lower()


def verified_account_id(claims: dict) -> str | None:
    identity = claims.get("sso_identity")
    return identity.account_id if isinstance(identity, Identity) else None


def legacy_auth_path(path: str) -> bool:
    path = path.rstrip("/")
    if path.startswith(("/api/editor/auth/", "/api/auth/staff/")):
        return path != "/api/auth/staff/me"
    if re.fullmatch(r"/api/contests/[^/]+/participant-login/otp/(?:request|verify)", path):
        return True
    prefix = "/api/auth/general/"
    if not path.startswith(prefix):
        return False
    tail = path.removeprefix(prefix)
    return tail.startswith(("otp/", "editor/otp/", "password/", "passkeys", "security/")) or tail in {
        "login-method", "login-options", "password",
    }
