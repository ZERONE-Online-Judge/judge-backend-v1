from fastapi import APIRouter, Request, Response

from app.services.authz import is_contest_master, require_contest_staff
from app.services.contest_certification import Transition, Update, inspect_checklist
from app.services.errors import permission_denied
from app.services.responses import ok
from app.services.service_permissions import has_service_permission

router = APIRouter(prefix="/operator/contests/{contest_id}", tags=["operator"])


def checklist(contest_id, request, response, update=None):
    actor = require_contest_staff(request, contest_id, "contest.staff.view", "contest.problem.manage")
    review = has_service_permission(actor, "contest.update")
    edit = review or is_contest_master(actor, contest_id)
    if not edit and not has_service_permission(actor, "contest.admin.view"):
        raise permission_denied()
    response.headers["Cache-Control"] = "private, no-store"
    data = inspect_checklist(contest_id, actor, edit, review, update)
    if update:
        request.state.certification_audit = {
            "decision": getattr(update, "action", "checklist"),
            "revision": data["revision"],
            "steps": data["steps"],
            "certified": bool(data["certified_at"]),
        }
    return ok(request, data)


@router.get("/certification")
def read_certification(contest_id: str, request: Request, response: Response):
    return checklist(contest_id, request, response)


@router.put("/certification")
def write_certification(contest_id: str, payload: Update | Transition, request: Request, response: Response):
    return checklist(contest_id, request, response, payload)
