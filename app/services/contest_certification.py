"""Contest certification. Only the final staff review can award the public mark."""

import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app.database import SessionLocal
from app.models import now_utc
from app.orm_models import (
    ContestCertificationRow,
    ContestDivisionRow,
    ContestRow,
    OperationalAuditLogRow,
    ProblemAssetRow,
    ProblemRow,
    StaffAccountRow,
    SubmissionRow,
    TestcaseRow,
    TestcaseSetRow,
    VerificationRunRow,
    VerificationTrialRow,
)
from app.services import certification_notifications, sso_client
from app.services.certification_report import current_runs, document, reports
from app.services.contest_roles import title_for_roles, title_for_scopes
from app.services.errors import AppError, not_found, permission_denied
from app.services.request_sessions import current_session

THRESHOLDS = {
    "A": {"solved": 1000, "codeforces": 1600, "atcoder": 1200, "icpc": 30},
    "B": {"solved": 2000, "codeforces": 1900, "atcoder": 1600, "icpc": 20},
}
PROBLEM_CHECKS = {
    "original": "새로 창작한 문제이며 유명 문제의 재사용, 단순 출력·구현, 운이나 넌센스에 의존하지 않습니다.",
    "statement": "본문만으로 조건이 명확하고 문체·수식·예제·입출력 문자 규칙과 내용 기준을 지켰습니다.",
    "solutions": "검수자가 해설과 난이도를 보기 전에 독립적으로 풀고 정해와 해설을 검증했습니다.",
    "data": "입력 검증기와 채점기를 점검하고 경계값·반례로 잘못된 풀이를 걸러냈습니다.",
    "limits": "사용 언어별 시간·메모리 제한과 배점, 서브태스크를 확인했습니다.",
}
CONTEST_CHECKS = {
    "roster": "공동 출제자를 포함한 참여 명단과 검수자의 독립성·소속을 확인했습니다.",
    "balance": "참가 대상과 대회 시간에 맞춰 난이도·분야 분포와 문제 수를 검토했습니다.",
    "final": "문제 간 표기와 데이터 형식을 통일하고 검수에서 발견된 오류를 최종본에 반영했습니다.",
}
Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Note = Annotated[str, Field(max_length=1000)]


class Form(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Qualification(Form):
    kind: Literal["codeforces", "atcoder", "icpc"] | None = None
    value: int | None = Field(None, ge=1, le=10000)
    proof: Note = ""
    external: StrictBool = False


class ProblemReview(Form):
    quality: Literal["", "보완 필요", "적합", "우수"] = ""
    topics: Note = ""
    similarity: Note = ""
    statement_notes: Note = ""
    test_notes: Note = ""
    authors: list[Key] = Field(default_factory=list, max_length=200)
    reviewers: list[Key] = Field(default_factory=list, max_length=200)
    checks: list[Key] = Field(default_factory=list, max_length=20)
    note: Note = ""


class Checklist(Form):
    applied: StrictBool = False
    prepared: StrictBool = False
    history_proof: Note = ""
    qualifications: dict[Key, Qualification] = Field(default_factory=dict, max_length=500)
    problems: dict[Key, ProblemReview] = Field(default_factory=dict, max_length=500)
    checks: list[Key] = Field(default_factory=list, max_length=20)
    note: Note = ""
    reviewed: StrictBool = False


class Version(Form):
    revision: int = Field(ge=0)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class Update(Version):
    checklist: Checklist


class Transition(Version):
    action: Literal["voluntary", "force", "request", "accept", "reject", "cancel"]
    reason: Note = ""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


def _contest_fingerprint(contest, roster, versions):
    return digest(
        [
            roster,
            versions,
            contest.title,
            contest.allowed_languages,
            contest.scoring_mode,
            contest.start_at,
            contest.end_at,
        ]
    )


def _completed(contest):
    return contest.status in ("ended", "finalized", "archived") and utc(contest.end_at) < now_utc()


def evidence(db, contests, *, include_reports=False):
    """Batch the same source data for a checklist or a list of previously certified contests."""
    people = {cid: {} for cid in contests}
    issues = {cid: {} for cid in contests}
    for staff in db.execute(
        select(
            StaffAccountRow.staff_account_id,
            StaffAccountRow.display_name,
            StaffAccountRow.email,
            StaffAccountRow.contest_scopes,
            StaffAccountRow.contest_roles,
        ).where(StaffAccountRow.is_service_master.is_(False))
    ):
        scopes = json.loads(staff.contest_scopes)
        roles = json.loads(staff.contest_roles)
        for cid in scopes.keys() & contests.keys():
            if not scopes[cid]:
                continue
            assigned = roles.get(cid, [])
            title = title_for_roles(assigned) if assigned else title_for_scopes(scopes[cid])
            kind = {"출제진": "author", "검수진": "reviewer", "총괄": "lead", "마스터": "lead"}.get(title)
            if kind:
                people[cid][staff.staff_account_id] = {
                    "name": staff.display_name,
                    "email": staff.email.lower(),
                    "role": kind,
                    "title": title,
                    "roles": sorted(assigned),
                    "owner": staff.staff_account_id == contests[cid].owner_staff_account_id,
                }
    materials, tests_by_id, roles = defaultdict(list), {}, defaultdict(set)
    documents, active_sets = {}, {}
    assets = defaultdict(list)
    for asset in db.execute(
        select(
            ProblemAssetRow.problem_id,
            ProblemAssetRow.original_filename,
            ProblemAssetRow.sha256,
            ProblemAssetRow.source_language,
            ProblemAssetRow.storage_key,
            ProblemAssetRow.asset_id,
            ProblemAssetRow.file_size,
            ProblemAssetRow.mime_type,
            ProblemAssetRow.asset_status,
        )
        .where(ProblemAssetRow.contest_id.in_(contests))
        .order_by(ProblemAssetRow.created_at, ProblemAssetRow.asset_id)
    ):
        assets[asset.problem_id].append(asset)
        if asset.asset_status != "active":
            continue
        materials[asset.problem_id].append(list(asset)[1:])
        for role in ("validator", "checker", "main-solution"):
            if f"/package-files/{role}/" in asset.storage_key or f"/support/{role}/" in asset.storage_key:
                roles[asset.problem_id].add(role)
    cases = defaultdict(list)
    for case in db.execute(
        select(
            TestcaseRow.testcase_set_id,
            TestcaseRow.display_order,
            TestcaseRow.input_sha256,
            TestcaseRow.output_sha256,
            TestcaseRow.time_limit_ms_override,
            TestcaseRow.memory_limit_mb_override,
            TestcaseRow.input_storage_key,
            TestcaseRow.output_storage_key,
        )
        .join(TestcaseSetRow)
        .join(ProblemRow)
        .where(ProblemRow.contest_id.in_(contests), TestcaseSetRow.is_active.is_(True))
        .order_by(TestcaseRow.testcase_set_id, TestcaseRow.display_order)
    ):
        cases[case.testcase_set_id].append(case)
    for problem, division, active in db.execute(
        select(ProblemRow, ContestDivisionRow.name, TestcaseSetRow)
        .join(ContestDivisionRow, ProblemRow.division_id == ContestDivisionRow.division_id)
        .outerjoin(TestcaseSetRow, (TestcaseSetRow.problem_id == ProblemRow.problem_id) & TestcaseSetRow.is_active)
        .where(ProblemRow.contest_id.in_(contests))
        .order_by(ContestDivisionRow.display_order, ProblemRow.display_order)
    ):
        pid = problem.problem_id
        active_sets[pid] = active
        tests = [list(case)[1:] for case in cases[active.testcase_set_id]] if active else []
        documents[pid] = problem
        tests_by_id[pid] = tests
        fingerprint = digest(
            [
                {c.name: getattr(problem, c.name) for c in ProblemRow.__table__.columns},
                division,
                materials[pid],
                tests,
                active and [active.testcase_set_id, active.version, active.subtasks],
            ]
        )
        issues[problem.contest_id][pid] = {
            "division": division,
            "code": problem.problem_code,
            "title": problem.title,
            "statement": bool(document(problem.statement)[0]),
            "editorial": bool(problem.editorial.strip()),
            "time_ms": problem.time_limit_ms,
            "memory_mb": problem.memory_limit_mb,
            "version": active.version if active else None,
            "tests": len(tests),
            "assets": len(materials[pid]),
            "fingerprint": fingerprint,
        }
    executions = current_runs(db, documents, active_sets, cases, assets)
    for pid, runs in executions.items():
        failed = [r for r in runs if not r[-1]]
        if failed:
            info = issues[documents[pid].contest_id][pid]
            info["fingerprint"] = digest([info["fingerprint"], failed])
    if include_reports:
        (cid,) = contests
        for pid, report in reports(documents, tests_by_id, roles, executions).items():
            issues[cid][pid]["report"] = report
    result = {}
    for cid, contest in contests.items():
        roster = digest(
            [contest.organization_name, contest.organizer_name, contest.owner_staff_account_id, people[cid]]
        )
        versions = {pid: p["fingerprint"] for pid, p in issues[cid].items()}
        result[cid] = {
            "roster": roster,
            "versions": versions,
            "people": people[cid],
            "problems": issues[cid],
            "fingerprint": _contest_fingerprint(contest, roster, versions),
            "organization": digest([contest.organization_name, contest.organizer_name]),
        }
    return result


def _matches_award(contest, facts, fingerprint, roster, organization, retrospective):
    # Freeze the approved roster, including for awards made before the organization
    # was tracked separately. Always compare the live problem set and contest settings.
    if retrospective and not _completed(contest):
        return False
    if organization is not None and organization != facts["organization"]:
        return False
    return fingerprint == _contest_fingerprint(contest, roster, facts["versions"])


def matches_review(contest, row, facts):
    snapshot = row.snapshot
    if not row.certified_at:
        return snapshot["fingerprint"] == facts["fingerprint"]
    return _matches_award(
        contest,
        facts,
        snapshot["fingerprint"],
        snapshot["roster"],
        snapshot.get("organization"),
        snapshot.get("retrospective"),
    )


def certified_ids(contest_ids):
    """Check the same approved version as the checklist without loading private review data."""
    if not contest_ids:
        return set()
    with current_session() as db:
        snapshot = ContestCertificationRow.snapshot
        rows = db.execute(
            select(
                ContestRow,
                snapshot["fingerprint"].as_string(),
                snapshot["roster"].as_string(),
                snapshot["organization"].as_string(),
                snapshot["retrospective"].as_boolean(),
            )
            .join(ContestCertificationRow)
            .where(ContestRow.contest_id.in_(contest_ids), ContestCertificationRow.certified_at.is_not(None))
        ).all()
        if not rows:
            return set()
        live = evidence(db, {contest.contest_id: contest for contest, *_ in rows})
        return {
            contest.contest_id
            for contest, *award in rows
            if _matches_award(contest, live[contest.contest_id], *award)
        }


def can_launch(db, contest):
    """Evaluate the signed version only at the transition into a live contest."""
    row = db.get(ContestCertificationRow, contest.contest_id)
    if not row or not row.checklist["applied"]:
        return True
    if not row.certified_at or row.snapshot.get("retrospective"):
        return False
    cid = contest.contest_id
    return matches_review(contest, row, evidence(db, {cid: contest})[cid])


def management_status(contest_ids):
    certified = certified_ids(contest_ids)
    with current_session() as db:
        rows = db.execute(
            select(
                ContestCertificationRow.contest_id,
                ContestCertificationRow.checklist["applied"].as_boolean(),
                ContestCertificationRow.snapshot["conversion_request"]["at"].as_string(),
            ).where(ContestCertificationRow.contest_id.in_(contest_ids))
        )
        return {
            cid: {
                "zoj_certified": cid in certified,
                "certification_applied": applied,
                "conversion_requested": bool(requested),
            }
            for cid, applied, requested in rows
        }


def utc(value):
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def event(actor, action, reason=""):
    return {"action": action, "actor": actor.display_name, "at": now_utc().isoformat(), "reason": reason}


def begin_application(db, contest, actor, applied_at, inquiry_id):
    """Register the hold atomically with a new draft, using its original receipt time."""
    cid = contest.contest_id
    facts = evidence(db, {cid: contest})[cid]
    record = event(actor, "applied")
    record["at"] = applied_at.isoformat()
    snapshot = {key: facts[key] for key in ("fingerprint", "roster", "versions")} | {
        "profiles": {},
        "history": 0,
        "applied_at": record["at"],
        "submitted_at": None,
        "events": [record],
        "conversion_request": None,
    }
    db.add(
        ContestCertificationRow(
            contest_id=cid,
            inquiry_id=inquiry_id,
            checklist=Checklist(applied=True).model_dump(),
            snapshot=snapshot,
            updated_by=actor.display_name,
            updated_at=now_utc(),
        )
    )
    certification_notifications.enqueue(db, cid, "applied")
    try:
        db.flush()
    except IntegrityError as error:
        if inquiry_id:
            raise AppError(409, "application_linked", "이미 대회에 연결된 인증 신청서입니다.") from error
        raise


def award_retrospective(db, cid, *, expected_title, reason, actor):
    """Offline administrative action for a completed event. No invented review history."""
    contest, row, facts = _read(db, cid, lock=True)
    now = now_utc()
    if contest.title != expected_title or not _completed(contest) or not reason.strip() or not actor.strip():
        raise AppError(409, "not_historical", "종료된 대회와 인증 사유를 확인하세요.")
    if row:
        if row.snapshot.get("retrospective") and row.certified_at:
            return False
        raise conflict()
    snapshot = {key: facts[key] for key in ("fingerprint", "roster", "versions", "organization")} | {
        "profiles": {},
        "history": 0,
        "retrospective": True,
        "conversion_request": None,
        "events": [{"action": "retrospective", "actor": actor, "at": now.isoformat(), "reason": reason}],
    }
    db.add(
        ContestCertificationRow(
            contest_id=cid,
            checklist=Checklist(applied=True).model_dump(),
            snapshot=snapshot,
            updated_by=actor,
            updated_at=now,
            certified_at=now,
        )
    )
    db.flush()
    return True


def convert(cid, actor, can_review, change):
    with SessionLocal() as db:
        contest, row, facts = _read(db, cid, lock=True)
        if not row or change.revision != row.revision or change.fingerprint != facts["fingerprint"]:
            raise conflict()
        if not row.checklist["applied"]:
            raise AppError(409, "not_applied", "이미 일반 대회입니다.")
        action = change.action
        pending = row.snapshot.get("conversion_request")
        if action in ("force", "accept", "reject") and not can_review:
            raise permission_denied()
        if action == "voluntary" and contest.owner_staff_account_id != actor.staff_account_id:
            raise permission_denied("대회 총괄만 직접 일반 대회로 전환할 수 있습니다.")
        if (action in ("accept", "reject", "cancel") and not pending) or (action == "request" and pending):
            raise conflict()
        reason = change.reason.strip()
        if not reason and action in ("request", "force", "reject"):
            raise AppError(422, "conversion_reason", "사유를 입력해 주세요.")
        certification_notifications.enqueue(db, cid, action)
        entry = event(actor, action, reason)
        history = [*row.snapshot.get("events", []), entry]
        row.snapshot = {
            **row.snapshot,
            "events": history,
            "conversion_request": entry if action == "request" else None,
        }
        if action in ("voluntary", "force", "accept"):
            # Conversion must not start a missed contest halfway through its time window.
            if (
                contest.status in ("scheduled", "open")
                and utc(contest.start_at) <= now_utc()
                and (not row.certified_at or not matches_review(contest, row, facts))
            ):
                contest.status = "schedule_tbd"
            row.certified_at = None
            row.snapshot.update(applied_at=None, submitted_at=None, retrospective=False)
            row.checklist = {**row.checklist, "applied": False, "prepared": False, "reviewed": False, "checks": []}
        row.updated_by = actor.display_name
        row.updated_at = now_utc()
        try:
            db.commit()
        except StaleDataError as error:
            raise conflict() from error


def qualifications(people):
    # Never hold a DB connection while waiting on another service.
    profiles = {}
    if sso_client.enabled():
        emails = [person["email"] for person in people.values()]
        for i in range(0, len(emails), 100):
            chunk = emails[i : i + 100]
            try:
                profiles.update(sso_client.call("contest-qualifications", {"emails": chunk}, timeout=5))
            except AppError:
                continue
    result = {}
    for sid, person in people.items():
        user = profiles.get(person["email"]) or {}
        profile = user.get("solved_ac") or {}
        count = profile.get("solved_count")
        result[sid] = {
            "handle": user.get("handle"),
            "solved_handle": profile.get("handle"),
            "solved_count": count if type(count) is int and count >= 0 else None,
            "affiliations": profile.get("affiliations", []),
            "checked": profile.get("checked"),
        }
    return result


def qualified(profile, proof, level):
    cutoff = THRESHOLDS[level]
    if (profile.get("solved_count") or 0) >= cutoff["solved"]:
        return "solved"
    if not proof.kind or not proof.value or not proof.proof.strip():
        return None
    valid = proof.value <= cutoff["icpc"] if proof.kind == "icpc" else proof.value >= cutoff[proof.kind]
    return proof.kind if valid else None


def conflict():
    return AppError(409, "checklist_changed", "심사 자료가 변경되었습니다. 새로 불러온 후 다시 확인해 주세요.")


def latest_sheet(contest, row, facts):
    sheet = Checklist.model_validate(row.checklist) if row else Checklist()
    stale = bool(
        row
        and (row.certified_at or sheet != Checklist(applied=sheet.applied))
        and not matches_review(contest, row, facts)
    )
    if stale:
        # Preserve unrelated work, but never carry a signature onto changed content.
        same_staff = row.snapshot["roster"] == facts["roster"]
        sheet.reviewed = sheet.prepared = False
        sheet.checks = []
        if not same_staff:
            sheet.qualifications = {}
            sheet.history_proof = ""
        sheet.problems = {
            pid: review
            for pid, review in sheet.problems.items()
            if same_staff and facts["versions"].get(pid) == row.snapshot["versions"].get(pid)
        }
    return sheet, stale


def test_results(db, cid, people):
    identities = {p["email"]: sid for sid, p in people.items()}
    results = defaultdict(dict)
    for pid, email, attempts, passed in db.execute(
        select(
            SubmissionRow.problem_id,
            SubmissionRow.submitted_by_email,
            func.count(),
            func.count().filter(SubmissionRow.status == "accepted"),
        )
        .where(
            SubmissionRow.contest_id == cid,
            SubmissionRow.submission_kind == "operator_test",
            ~select(VerificationRunRow.submission_id)
            .where(VerificationRunRow.submission_id == SubmissionRow.submission_id)
            .exists(),
            ~select(VerificationTrialRow.submission_id)
            .where(VerificationTrialRow.submission_id == SubmissionRow.submission_id)
            .exists(),
        )
        .group_by(SubmissionRow.problem_id, SubmissionRow.submitted_by_email)
    ):
        if sid := identities.get((email or "").lower()):
            results[pid][sid] = {"attempts": attempts, "accepted": passed}
    return results


def operating_history(db, cid, people):
    owner = next((p for p in people.values() if p["owner"]), None)
    if not owner:
        return 0
    # Only counts are shown. Never disclose another contest's name or roster.
    return db.scalar(
        select(func.count(func.distinct(ContestRow.contest_id)))
        .join(OperationalAuditLogRow, ContestRow.contest_id == OperationalAuditLogRow.contest_id)
        .where(
            ContestRow.contest_id != cid,
            ContestRow.end_at <= now_utc(),
            ContestRow.status.not_in(["draft", "schedule_tbd"]),
            OperationalAuditLogRow.actor_email == owner["email"],
            OperationalAuditLogRow.scope == "operator",
            OperationalAuditLogRow.status_code.between(200, 299),
            ~OperationalAuditLogRow.path.contains("/test-submissions"),
        )
    )


def assess(sheet, facts, profiles, results, history=0):
    people, problems = facts["people"], facts["problems"]
    if (
        sheet.problems.keys() - problems.keys()
        or sheet.qualifications.keys() - people.keys()
        or set(sheet.checks) - CONTEST_CHECKS.keys()
    ):
        raise conflict()
    levels = {
        sid: "B" if person["role"] == "reviewer" else "A"
        for sid, person in people.items()
        if person["role"] != "lead" or person["owner"]
    }
    owner_present = any(person["owner"] for person in people.values())
    reviewers = {sid for sid, p in people.items() if p["role"] == "reviewer"}
    authors = people.keys() - reviewers
    assignments, external, items = set(), set(), []
    for pid, problem in problems.items():
        review = sheet.problems.get(pid, ProblemReview())
        writers, readers = set(review.authors), set(review.reviewers)
        if (
            writers - authors
            or readers - reviewers
            or set(review.checks) - PROBLEM_CHECKS.keys()
            or len(readers) != len(review.reviewers)
            or len(writers) != len(review.authors)
        ):
            raise AppError(422, "invalid_review", "문제별 출제진과 검수진의 역할 및 중복을 확인해 주세요.")
        for sid in writers:
            levels[sid] = "A"
        assignments.update(readers)
        runs = results.get(pid, {})
        missing = [sid for sid in readers if not runs.get(sid, {}).get("accepted")]
        ready = bool(
            problem["tests"]
            and problem["statement"]
            and writers
            and len(readers) >= 3
            and not problem["report"]["errors"]
            and review.quality in ("적합", "우수")
            and review.note.strip()
            and review.topics.strip()
            and review.similarity.strip()
            and set(review.checks) == PROBLEM_CHECKS.keys()
        )
        items.append(dict(id=pid, **problem, runs=runs, missing=missing, ready=ready))

    members = []
    for sid, person in people.items():
        proof = sheet.qualifications.get(sid, Qualification())
        profile = profiles.get(sid, {})
        level = levels.get(sid)
        method = qualified(profile, proof, level) if level and sheet.prepared else None
        if proof.external and sid in assignments and method:
            external.add(sid)
        members.append(
            dict(
                id=sid,
                name=person["name"],
                role=person["role"],
                title=person["title"],
                owner=person["owner"],
                **profile,
                level=level,
                method=method,
            )
        )
    members.sort(key=lambda m: (m["role"], m["name"], m["id"]))
    needed = max(3, (len(items) + 3) // 4)
    steps = [
        sheet.applied and sheet.prepared and bool(items) and all(p["tests"] and p["statement"] for p in items),
        owner_present
        and bool(history or sheet.history_proof.strip())
        and all(m["method"] for m in members if m["level"]),
        bool(items) and all(item["ready"] for item in items) and len(external) >= needed,
        set(sheet.checks) == CONTEST_CHECKS.keys(),
    ]
    return {
        "history": history,
        "has_owner": owner_present,
        "members": members,
        "problems": items,
        "external_count": len(external),
        "external_needed": needed,
        "steps": steps,
        "ready": all(steps),
    }


def _read(db, cid, *, lock=False):
    query = select(ContestRow).where(ContestRow.contest_id == cid)
    contest = db.scalar(query.with_for_update() if lock else query)
    if not contest:
        raise not_found()
    return (
        contest,
        db.get(ContestCertificationRow, cid),
        evidence(db, {cid: contest}, include_reports=not lock)[cid],
    )


def timeline(contest, row, stale, sheet, complete, saving):
    now = now_utc()
    start = utc(contest.start_at)
    scheduled = contest.status not in ("schedule_tbd", "draft")
    apply_by, submit_by = start - timedelta(days=14), start - timedelta(days=7)
    prev = row.snapshot if row else {}
    applied = prev.get("applied_at")
    submitted = None if stale else prev.get("submitted_at")
    if saving:
        if submitted and sheet.model_copy(update={"reviewed": False}) != Checklist.model_validate(row.checklist):
            submitted = None
        if sheet.applied and not applied:
            applied = now.isoformat()
        if not sheet.applied:
            applied = None
        if applied and complete:
            submitted = submitted or now.isoformat()
        else:
            submitted = None
    timely = bool(
        scheduled
        and applied
        and submitted
        and datetime.fromisoformat(applied) <= apply_by
        and datetime.fromisoformat(submitted) <= submit_by
    )
    return {
        "applied_at": applied,
        "submitted_at": submitted,
        "apply_by": apply_by if scheduled else None,
        "submit_by": submit_by if scheduled else None,
        "start": start if scheduled else None,
        "timely": timely,
        "open": scheduled and now < start and contest.status in ("scheduled", "open"),
        "late": scheduled and (datetime.fromisoformat(applied) if applied else now) > apply_by,
        "overdue": scheduled and (datetime.fromisoformat(submitted) if submitted else now) > submit_by,
    }


def inspect_checklist(cid, actor, can_edit, can_review, update=None):
    if isinstance(update, Transition):
        if not can_edit:
            raise permission_denied()
        convert(cid, actor, can_review, update)
        update = None
    with SessionLocal() as db:
        contest, row, facts = _read(db, cid)
        sheet, stale = latest_sheet(contest, row, facts)
        revision = row.revision if row else 0
        retrospective = bool(row and row.snapshot.get("retrospective"))
        if update:
            if retrospective or not can_edit or (update.checklist.reviewed and not can_review):
                raise permission_denied()
            if update.revision != revision or update.fingerprint != facts["fingerprint"]:
                raise conflict()
            if sheet.reviewed or (sheet.applied and not update.checklist.applied):
                raise AppError(409, "use_conversion", "인증을 해제하려면 일반 대회 전환을 이용하세요.")
            if update.checklist.reviewed and (stale or not row or not row.snapshot.get("submitted_at")):
                raise AppError(422, "not_submitted", "현재 검수 자료를 먼저 제출해 주세요.")
            if update.checklist.reviewed and update.checklist.model_copy(update={"reviewed": False}) != sheet:
                raise AppError(422, "review_changed", "최종 확인 전에 수정한 심사 자료를 저장해 주세요.")
            sheet = update.checklist
        # The checklist describes who reviewed the submitted problems. Permissions
        # and notifications continue to use the current operators.
        frozen = row and row.certified_at and not stale and "approved_people" in row.snapshot
        if frozen:
            facts["people"] = row.snapshot["approved_people"]
            results = row.snapshot["approved_results"]
            history = row.snapshot["history"]
        else:
            results = test_results(db, cid, facts["people"])
            history = operating_history(db, cid, facts["people"])
    prev = row.snapshot if row else {}
    profiles = {}
    if sheet.prepared:
        if frozen:
            profiles = row.snapshot["profiles"]
        else:
            profiles = qualifications(facts["people"])
    assessment = assess(sheet, facts, profiles, results, history)
    dates = timeline(contest, row, stale, sheet, assessment["ready"], bool(update))
    assessment["ready"] = assessment["ready"] and dates["timely"] and dates["open"]
    if update:
        if sheet.prepared and not assessment["steps"][0]:
            raise AppError(422, "not_prepared", "모든 문제의 지문과 활성 테스트를 등록해 주세요.")
        if sheet.reviewed and not assessment["ready"]:
            raise AppError(422, "incomplete_certification", "모든 단계의 요건을 먼저 충족해 주세요.")
        with SessionLocal() as db:
            contest, row, live = _read(db, cid, lock=True)
            if (
                (row.revision if row else 0) != revision
                or live["fingerprint"] != update.fingerprint
                or results != test_results(db, cid, live["people"])
            ):
                raise conflict()
            dates = timeline(contest, row, stale, sheet, all(assessment["steps"]), True)
            if sheet.applied and not prev.get("applied_at") and dates["late"]:
                raise AppError(409, "application_late", "대회 시작 14일 전까지 인증을 신청해 주세요.")
            if sheet.applied and not prev.get("applied_at") and not dates["open"]:
                raise AppError(409, "application_closed", "시작 전인 대회의 일정을 확정하고 신청해 주세요.")
            if sheet.reviewed and not (dates["open"] and dates["timely"]):
                raise conflict()
            if not row:
                row = ContestCertificationRow(contest_id=cid)
                db.add(row)
            row.checklist = sheet.model_dump()
            row.snapshot = {key: live[key] for key in ("fingerprint", "roster", "versions", "organization")} | {
                "profiles": profiles,
                "history": history,
            }
            events = list(prev.get("events", []))
            if dates["applied_at"] and not prev.get("applied_at"):
                events.append(event(actor, "applied"))
            if sheet.reviewed:
                row.snapshot["approved_people"] = {
                    sid: {key: person[key] for key in ("name", "title", "role", "owner")}
                    for sid, person in live["people"].items()
                }
                row.snapshot["approved_results"] = dict(results)
                events.append(event(actor, "approved"))
                certification_notifications.enqueue(db, cid, "approved")
            elif dates["submitted_at"] and dates["timely"] and dates["submitted_at"] != prev.get("submitted_at"):
                certification_notifications.enqueue(db, cid, "submitted")
            elif dates["applied_at"] and not prev.get("applied_at"):
                certification_notifications.enqueue(db, cid, "applied")

            row.snapshot.update(
                applied_at=dates["applied_at"],
                submitted_at=dates["submitted_at"],
                events=events,
                conversion_request=prev.get("conversion_request"),
            )
            row.updated_by = actor.display_name
            row.updated_at = now_utc()
            row.certified_at = row.updated_at if sheet.reviewed else None
            try:
                db.commit()
            except (IntegrityError, StaleDataError) as error:
                raise conflict() from error
        stale = False
    return dict(
        **assessment,
        schedule=dates,
        title=contest.title,
        organization=contest.organization_name,
        revision=row.revision if row else 0,
        fingerprint=facts["fingerprint"],
        checklist=sheet.model_dump(),
        stale=stale,
        retrospective=retrospective,
        can_edit=can_edit and not sheet.reviewed and not retrospective,
        can_convert=can_edit,
        is_owner=actor.staff_account_id == contest.owner_staff_account_id,
        events=row.snapshot.get("events", []) if row else [],
        conversion_request=row.snapshot.get("conversion_request") if row else None,
        can_review=can_review,
        thresholds=THRESHOLDS,
        problem_checks=PROBLEM_CHECKS,
        contest_checks=CONTEST_CHECKS,
        updated_by=row.updated_by if row else None,
        updated_at=utc(row.updated_at) if row else None,
        certified_at=utc(row.certified_at) if row and not stale else None,
    )
