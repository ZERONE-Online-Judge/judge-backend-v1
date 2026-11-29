"""Keep Contest authorization local while using the SSO session as proof."""

import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.models import now_utc
from app.orm_models import GeneralSessionRow, TeamSessionRow
from app.services import sso_client
from app.services.access_logging import general_role, write_access_log
from app.services.client_environment import decode_environment, encode_environment, request_environment
from app.services.errors import AppError
from app.services.security import new_session_token, token_hash
from app.services.shared_login import domain
from app.services.store import _aware, store
from app.settings import settings


def require_origin(request):
    if request.headers.get("origin") != settings.public_base_url.rstrip("/"):
        raise AppError(403, "origin_denied", "허용되지 않은 로그인 요청입니다.")


def restore(request, current_token):
    require_origin(request)
    identity = sso_client.inspect_cookie(request.cookies.get(sso_client.COOKIE))
    at = now_utc()
    expires = datetime.fromtimestamp(identity.expires_at, tz=timezone.utc)
    lifetime = min(settings.staff_access_token_ttl_seconds, int((expires - at).total_seconds()))
    if lifetime <= 0:
        raise AppError(401, "authentication_required", "ZOJ SSO로 다시 로그인해 주세요.")
    email, issued = identity.email.lower(), False
    with store._session() as db:
        profile = store._general_profile(db, email, issue_operator_session=True, sso_identity=identity)
        row = db.scalar(select(GeneralSessionRow).where(
            GeneralSessionRow.access_token_hash == token_hash(current_token),
            GeneralSessionRow.sso_session_id == identity.session_id,
            GeneralSessionRow.email == email,
            GeneralSessionRow.revoked_at.is_(None),
        ).with_for_update()) if current_token else None
        if row and _aware(row.access_expires_at) > at:
            access_token = current_token
            store._touch_session(db, row)
        else:
            access_token = new_session_token("general_access", email, lifetime, sso_client.claims_for(identity))
            if row is None:
                row = GeneralSessionRow(
                    email=email,
                    sso_session_id=identity.session_id,
                    # The schema requires a unique hash. There is no Contest
                    # refresh credential to exchange or to give the browser.
                    refresh_token_hash=token_hash(secrets.token_urlsafe(32)),
                    issued_at=at,
                    client_environment=encode_environment(request_environment(request)),
                )
                db.add(row)
                issued = True
            row.access_token_hash = token_hash(access_token)
            row.access_expires_at = at + timedelta(seconds=lifetime)
            row.refresh_expires_at = expires
            row.last_seen_at = at
            db.commit()
        environment = decode_environment(row.client_environment)
    if profile.get("operator_session"):
        profile["operator_session"]["access_token"] = access_token
    result = {**profile, "access_token": access_token, "refresh_token": "", "environment": environment}
    if issued:
        write_access_log(request, event_type="general_login", account_scope="general", email=email,
                         display_name=identity.display_name, actor_role=general_role(result),
                         details={"method": "sso"})
    return result


def logout(request, response):
    require_origin(request)
    cookie = request.cookies.get(sso_client.COOKIE)
    revoked = False
    identity = None
    if cookie:
        try:
            identity = sso_client.inspect_cookie(cookie)
            revoked = sso_client.call("logout", {"session_token": cookie}).get("revoked") is True
        except AppError as error:
            if error.status_code not in {401, 404}:
                raise
    if identity:
        with store._session() as db:
            for row in (GeneralSessionRow, TeamSessionRow):
                db.execute(update(row).where(row.sso_session_id == identity.session_id,
                                              row.revoked_at.is_(None)).values(revoked_at=now_utc()))
            db.commit()
        write_access_log(request, event_type="logout", account_scope="general", email=identity.email,
                         display_name=identity.display_name, details={"method": "sso"})
    response.delete_cookie(sso_client.COOKIE, domain=domain(), path="/", httponly=True,
                           secure=settings.app_env == "production", samesite="lax")
    return {"revoked": revoked}
