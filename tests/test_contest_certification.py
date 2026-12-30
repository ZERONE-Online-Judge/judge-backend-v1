from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import ContestStatus
from app.orm_models import ProblemRow
from app.services import contest_certification as cert
from app.services.store import store

client = TestClient(app)


def login(email):
    reply = TestClient(app).post(
        "/api/auth/general/otp/verify", json={"email": email, "otp_code": "", "force_new_session": True}
    )
    return {"Authorization": "Bearer " + reply.json()["data"]["operator_session"]["access_token"]}


@pytest.fixture
def contest(monkeypatch):
    cid = store.create_contest(
        "Certification", "ZOJ", "Review", start_at=cert.now_utc() + timedelta(days=21), status=ContestStatus.OPEN
    ).contest_id
    division = store.create_contest_division(cid, "M", "Main")
    pid = store.create_problem(cid, division.division_id, "A", "Sum", "Statement", 1000, 128, None, 1).problem_id
    version = store.create_testcase_set(cid, pid, True)
    store.add_testcase(cid, pid, version.testcase_set_id, 1, "a", "b", "a" * 64, "b" * 64, None, None)

    def add(role, name):
        return store.upsert_contest_operator(cid, f"{uuid4().hex}@zoj.com", name, [role] if role else None)

    owner = add(None, "Owner")
    author = add("problem_author", "Writer")
    readers = [add("problem_reviewer", f"Reader {i}") for i in range(3)]
    monkeypatch.setattr(
        cert,
        "qualifications",
        lambda people: {
            sid: {"solved_count": 999 if person["role"] == "author" else 2000} for sid, person in people.items()
        },
    )
    path = f"/api/operator/contests/{cid}/certification"
    admin = login("test3@zoj.com")
    res = client.get(path, headers=admin)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert not data["certified_at"] and len(data["members"]) == 5
    assert data["problems"][0]["tests"] == 1
    sheet = data["checklist"]
    sheet["prepared"] = sheet["applied"] = True
    sheet["history_proof"] = "University contest 2025"
    sheet["qualifications"] = {r.staff_account_id: {"external": True} for r in readers}
    sheet["qualifications"][author.staff_account_id] = {"kind": "icpc", "value": 30, "proof": "Regional standings"}
    sheet["checks"] = list(data["contest_checks"])
    sheet["problems"][pid] = {
        "authors": [author.staff_account_id],
        "reviewers": [r.staff_account_id for r in readers],
        "quality": "적합",
        "similarity": "No overlap",
        "topics": "Data",
        "checks": list(data["problem_checks"]),
        "note": "External submissions verified",
    }
    return (
        cid,
        pid,
        path,
        admin,
        login(owner.email),
        login(readers[0].email),
        {k: data[k] for k in ("checklist", "revision", "fingerprint")},
    )


def test_award_and_invalidation(contest):
    cid, pid, path, admin, owner, reader, body = contest
    assert client.get(path, headers=reader).status_code == 403
    assert client.put(path, headers=reader, json=body).status_code == 403
    progress = client.put(path, headers=owner, json=body)
    assert progress.status_code == 200, progress.text
    assert progress.json()["data"]["steps"] == [True] * 4
    assert client.put(path, headers=admin, json=body).status_code == 409
    body["revision"] += 1
    body["checklist"]["reviewed"] = True
    assert client.put(path, headers=owner, json=body).status_code == 403
    award = client.put(path, headers=admin, json=body)
    assert award.status_code == 200 and award.json()["data"]["certified_at"]
    assert client.get(path, headers=admin).json()["data"]["certified_at"]
    public = client.get("/api/public/contests/" + cid)
    assert public.json()["data"]["contest"]["zoj_certified"]
    assert "Regional standings" not in public.text and "External submissions" not in public.text
    assert any(
        c["contest_id"] == cid and c["zoj_certified"] for c in client.get("/api/public/contests").json()["data"]
    )
    with store._session() as db:
        db.get(ProblemRow, pid).statement = "Changed"
        db.commit()
    assert not client.get("/api/public/contests/" + cid).json()["data"]["contest"]["zoj_certified"]
    stale = client.get(path, headers=admin).json()["data"]
    assert stale["stale"] and not stale["certified_at"] and not stale["checklist"]["problems"]
    body["revision"] += 1
    assert client.put(path, headers=admin, json=body).status_code == 409


def test_cannot_forge_checks_or_count_duplicate_reviewers(contest):
    cid, pid, path, admin, _, _, body = contest
    sheet = body["checklist"]
    sheet["reviewed"] = True
    review = sheet["problems"][pid]
    r = review["reviewers"]

    def rejected():
        assert client.put(path, headers=admin, json=body).status_code == 422
        assert not cert.certified_ids([cid])

    r.append(r[0])
    rejected()
    r.pop()
    r[-1], original = review["authors"][0], r[-1]
    rejected()
    r[-1] = original
    sheet["qualifications"][original]["external"] = False
    rejected()
    sheet["qualifications"][original]["external"] = True
    sheet["qualifications"][review["authors"][0]]["value"] = 31
    rejected()
    sheet["qualifications"][review["authors"][0]]["value"] = 30
    review["checks"].pop()
    rejected()


def test_qualification_boundaries():
    for level, thresholds in cert.THRESHOLDS.items():
        assert cert.qualified({"solved_count": thresholds["solved"]}, cert.Qualification(), level) == "solved"
        for kind in ("codeforces", "atcoder", "icpc"):
            proof = cert.Qualification(kind=kind, value=thresholds[kind], proof="verified")
            assert cert.qualified({}, proof, level) == kind
            proof.value += 1 if kind == "icpc" else -1
            assert not cert.qualified({}, proof, level)
    facts = {"people": {}, "problems": {str(i): {"tests": 0} for i in range(13)}}
    assert cert.assess(cert.Checklist(), facts, {}, {})["external_needed"] == 4


def test_report_language_topics_and_test_evidence():
    from types import SimpleNamespace

    from app.services.certification_report import analyze

    meta = '<!--ZOJ_META:{"inputDescription":"정수 두 개","outputDescription":"합","examples":[{"input":"1 2","output":"삼"}]}-->\n'
    problem = SimpleNamespace(
        title="A+B",
        statement=meta + "첫번째 줄에 두 정수의 합을 출력한다.",
        default_statement_language="ko",
        statement_translations={},
        editorial="",
    )
    report = analyze(problem, [(1, "x", "y"), (2, "x", "z")], set(), [("wrong_answer", "accepted", None)])
    assert "사칙연산" in report["tags"] and report["similar"][0]["number"] == 1000
    assert {x["area"] for x in report["findings"] if x["error"]} == {"예제", "검증"}
    assert any(x["reason"] == "첫번째 → 첫 번째" for x in report["findings"])
    assert any("#1 · #2" in x["example"] for x in report["findings"])


def test_deadlines_after_first_save_and_against_backdating(monkeypatch):
    from types import SimpleNamespace

    start = cert.now_utc() + timedelta(days=20)
    event = SimpleNamespace(start_at=start, status="open")
    sheet = cert.Checklist(applied=True)
    monkeypatch.setattr(cert, "now_utc", lambda: start - timedelta(days=14))
    initial = cert.timeline(event, None, False, sheet, False, True)
    row = SimpleNamespace(snapshot=initial, checklist=sheet.model_dump())
    monkeypatch.setattr(cert, "now_utc", lambda: start - timedelta(days=7))
    on_time = cert.timeline(event, row, False, sheet, True, True)
    assert on_time["timely"]
    monkeypatch.setattr(cert, "now_utc", lambda: start - timedelta(days=6))
    assert not cert.timeline(event, row, False, sheet, True, True)["timely"]
    row.snapshot = on_time
    assert cert.timeline(event, row, False, sheet, True, True)["timely"]
    assert not cert.timeline(event, row, True, sheet, True, True)["timely"]
    monkeypatch.setattr(cert, "now_utc", lambda: start)
    assert not cert.timeline(event, row, False, sheet, True, True)["open"]


def transition(data, action, reason="Checked by staff"):
    return {"revision": data["revision"], "fingerprint": data["fingerprint"], "action": action, "reason": reason}


def test_request_reject_and_accept_conversion(contest):
    cid, _pid, path, admin, owner, reader, body = contest
    data = client.put(path, headers=owner, json=body).json()["data"]
    body["revision"] = data["revision"]
    body["checklist"]["reviewed"] = True
    data = client.put(path, headers=admin, json=body).json()["data"]
    assert data["certified_at"] and data["can_convert"]

    def act(who, action, code=200, reason="Checked by staff"):
        result = client.put(path, headers=who, json=transition(data, action, reason))
        assert result.status_code == code, result.text
        return result.json().get("data")

    act(reader, "request", 403)
    act(owner, "request", 422, " ")
    act(owner, "force", 403)
    data = act(owner, "request")
    assert data["certified_at"] and data["conversion_request"]
    rows = client.get("/api/admin/contests", headers=admin).json()["data"]
    assert next(row for row in rows if row["contest_id"] == cid)["conversion_requested"]
    assert "Checked by staff" not in client.get("/api/public/contests/" + cid).text
    act(owner, "accept", 403)
    act(owner, "request", 409)
    data = act(admin, "reject")
    assert data["certified_at"] and not data["conversion_request"]
    data = act(owner, "request")
    data = act(owner, "cancel")
    assert not data["conversion_request"]
    data = act(owner, "request")
    data = act(admin, "accept")
    assert not data["certified_at"] and not data["checklist"]["applied"]
    assert not cert.certified_ids([cid])
    assert data["events"][-1]["action"] == "accept"
    from sqlalchemy import select

    from app.orm_models import CertificationEventRow

    with store._session() as db:
        events = db.scalars(
            select(CertificationEventRow.kind)
            .where(CertificationEventRow.contest_id == cid)
            .order_by(CertificationEventRow.created_at)
        ).all()
        assert events == ["submitted", "approved", "request", "reject", "request", "cancel", "request", "accept"]
    assert not data["schedule"]["submitted_at"]


@pytest.mark.parametrize("action", ["voluntary", "force"])
def test_convert_releases_start_gate(contest, action, monkeypatch):
    import importlib

    backend = importlib.import_module("app.services.store")
    cid, _, path, admin, owner, _, body = contest
    data = client.put(path, headers=owner, json=body).json()["data"]
    body["revision"] = data["revision"]
    body["checklist"]["applied"] = False
    assert client.put(path, headers=owner, json=body).status_code == 409
    for status in [ContestStatus.RUNNING, ContestStatus.ENDED, ContestStatus.FINALIZED, ContestStatus.ARCHIVED]:
        with pytest.raises(cert.AppError, match=".*") as err:
            store.update_contest_settings(cid, status=status)
        assert err.value.code == "certification_pending"
    who = admin if action == "force" else owner
    resp = client.put(path, headers=who, json=transition(data, action))
    assert resp.status_code == 200, resp.text
    assert not resp.json()["data"]["checklist"]["applied"]
    scheduled = store.get_contest(cid).start_at
    monkeypatch.setattr(backend, "now_utc", lambda: scheduled)
    assert store.get_contest(cid).status == ContestStatus.RUNNING


@pytest.mark.parametrize("mode", ["at_start", "after_end", "stale", "approved"])
def test_scheduled_start_and_no_accidental_publication(contest, monkeypatch, mode):
    import importlib

    backend = importlib.import_module("app.services.store")
    cid, pid, path, admin, owner, _, body = contest
    data = client.put(path, headers=owner, json=body).json()["data"]
    if mode in ("approved", "stale"):
        body["revision"] = data["revision"]
        body["checklist"]["reviewed"] = True
        assert client.put(path, headers=admin, json=body).status_code == 200
        if mode == "stale":
            with store._session() as db:
                db.query(cert.TestcaseRow).filter(
                    cert.TestcaseRow.testcase_set_id.in_(
                        cert.select(cert.TestcaseSetRow.testcase_set_id).where(
                            cert.TestcaseSetRow.problem_id == pid
                        )
                    )
                ).update({"input_sha256": "c" * 64}, synchronize_session=False)
                db.commit()
    contest = store.get_contest(cid)
    now = contest.end_at if mode == "after_end" else contest.start_at
    monkeypatch.setattr(backend, "now_utc", lambda: now)
    if mode in ("after_end", "approved"):
        store.refresh_contest_statuses()
    if mode == "approved":
        assert store.get_contest(cid).status == ContestStatus.RUNNING
    else:
        assert not store.get_public_contest(cid, allow_private=True)
        assert store.get_contest(cid).status == ContestStatus.SCHEDULE_TBD
    from app.orm_models import CertificationEventRow

    with store._session() as db:
        held = db.query(CertificationEventRow).filter_by(contest_id=cid, kind="held").count()
        assert held == (0 if mode == "approved" else 1)


def test_sample_and_similarity_report():
    from collections import defaultdict
    from types import SimpleNamespace

    from app.services.certification_report import reports, text_hashes

    meta = '<!--ZOJ_META:{"examples":[{"input":"7 8","output":"14"}]}-->'
    problems = {
        pid: SimpleNamespace(
            problem_code=pid,
            title="A+B",
            statement=meta + "입력한 두 수의 합을 출력한다.",
            default_statement_language="ko",
            statement_translations={},
            editorial="solution",
        )
        for pid in ["A", "B"]
    }
    tests = {pid: [(1, next(iter(text_hashes("7 8"))), next(iter(text_hashes("15"))))] for pid in problems}
    report = reports(problems, tests, defaultdict(set), defaultdict(list))["A"]
    assert any("예제와 같은 입력" in f["reason"] for f in report["findings"])
    assert any("100%" in entry["reason"] for entry in report["similar"])
    assert report["quality"] == "검토 필요" and report["reason"] and report["errors"] == 0


def test_cannot_approve_changed_or_unsubmitted_materials(contest):
    _, pid, path, admin, owner, _, body = contest
    body["checklist"]["reviewed"] = True
    assert client.put(path, headers=admin, json=body).status_code == 422
    body["checklist"]["reviewed"] = False
    saved = client.put(path, headers=owner, json=body).json()["data"]
    body["revision"] = saved["revision"]
    body["checklist"]["reviewed"] = True
    body["checklist"]["problems"][pid]["quality"] = "우수"
    assert client.put(path, headers=admin, json=body).status_code == 422


def test_disallowed_statement_and_duplicate_external_check(contest):
    _cid, pid, path, admin, owner, _, body = contest
    sheet = body["checklist"]
    reader = sheet["problems"][pid]["reviewers"][0]
    sheet["qualifications"][reader]["external"] = False
    saved = client.put(path, headers=owner, json=body).json()["data"]
    assert not saved["steps"][2] and saved["external_count"] == 2 and not saved["schedule"]["submitted_at"]
    with store._session() as db:
        db.get(ProblemRow, pid).statement = '<!--ZOJ_META:{"examples":[{"input":"가","output":"X"}]}-->test'
        db.commit()
    after = client.get(path, headers=admin).json()["data"]
    body.update(fingerprint=after["fingerprint"], revision=after["revision"])
    sheet["qualifications"][reader]["external"] = True
    saved = client.put(path, headers=owner, json=body).json()["data"]
    assert saved["external_count"] == 3 and not saved["steps"][2]
    assert saved["problems"][0]["report"]["errors"] == 1


def test_verified_runs_use_current_material_and_full_suite_results(contest):
    from app.orm_models import VerificationExecutionRow
    from app.services import verification_ai

    cid, pid, path, admin, _, _, _ = contest
    with store._session() as db:
        problem = db.get(ProblemRow, pid)
        asset = cert.ProblemAssetRow(
            contest_id=cid,
            problem_id=pid,
            original_filename="bad.py",
            storage_key=f"{pid}/verification-solutions/wrong_answer/bad.py",
            sha256="d" * 64,
            mime_type="text/plain",
            file_size=100,
        )
        db.add(asset)
        db.flush()
        context = verification_ai.digest(verification_ai.current_context(db, problem))
        submission = cert.SubmissionRow(
            contest_id=cid,
            problem_id=pid,
            division_id=problem.division_id,
            status="accepted",
            language=problem.allowed_languages[0],
            source_code="pass",
            submission_kind="operator_test",
        )
        db.add(submission)
        db.flush()
        sid = submission.submission_id
        db.add(
            cert.VerificationRunRow(
                submission_id=sid,
                contest_id=cid,
                problem_id=pid,
                expected_status="wrong_answer",
                context_hash=context,
                asset_id=asset.asset_id,
            )
        )
        db.add(
            VerificationExecutionRow(
                submission_id=sid,
                problem_id=pid,
                full_suite_complete=True,
                testcases=[],
                storage_keys=[],
                results=[{"final_status": "accepted"}],
            )
        )
        db.commit()

    def report():
        return client.get(path, headers=admin).json()["data"]["problems"][0]["report"]

    assert report()["runs"] == 1 and report()["errors"] == 1
    with store._session() as db:
        db.get(VerificationExecutionRow, sid).results = [
            {"final_status": "wrong_answer"},
            {"final_status": "accepted"},
        ]
        db.commit()
    assert not report()["errors"]
    with store._session() as db:
        db.get(ProblemRow, pid).time_limit_ms += 100
        db.commit()
    assert not report()["runs"]


def test_late_application_and_voluntary_conversion(contest, monkeypatch):
    cid, _, path, admin, owner, _, body = contest
    start = store.get_contest(cid).start_at
    with monkeypatch.context() as clock:
        clock.setattr(cert, "now_utc", lambda: start - timedelta(days=13))
        assert client.put(path, headers=owner, json=body).status_code == 409
    data = client.put(path, headers=owner, json=body).json()["data"]
    body["revision"] = data["revision"]
    body["checklist"]["reviewed"] = True
    approved = client.put(path, headers=admin, json=body).json()["data"]
    assert approved["certified_at"]
    assert client.put(path, headers=admin, json=transition(approved, "voluntary")).status_code == 403
    result = client.put(path, headers=owner, json=transition(approved, "voluntary"))
    assert not result.json()["data"]["checklist"]["applied"]
    assert not cert.certified_ids([cid])
    assert client.put(path, headers=admin, json=transition(approved, "force")).status_code == 409


def test_pending_application_without_completed_problems_blocks_rescheduling_to_now(contest):
    cid, _, path, _, owner, _, body = contest
    body["checklist"] = {"applied": True}
    data = client.put(path, headers=owner, json=body).json()["data"]
    assert data["schedule"]["applied_at"] and not data["schedule"]["submitted_at"]
    with pytest.raises(cert.AppError) as caught:
        store.update_contest_settings(cid, start_at=cert.now_utc() - timedelta(minutes=1))
    assert caught.value.code == "certification_pending"
    assert store.get_contest(cid).status == ContestStatus.OPEN


def test_linked_certification_draft_uses_contact_receipt_once(monkeypatch):
    from sqlalchemy import select

    from app.orm_models import ContestCertificationRow, ContestRow

    admin = login("test3@zoj.com")
    application = str(uuid4())
    receipt = int((cert.now_utc() - timedelta(days=4)).timestamp())
    original = cert.sso_client.call

    def lookup(action, body, **kwargs):
        if action != "certification-application":
            return original(action, body, **kwargs)
        assert body == {"inquiry_id": application}
        return {"created_at": receipt}

    monkeypatch.setattr(cert.sso_client, "call", lookup)
    payload = {
        "organization_name": "ZOJ",
        "title": application,
        "certification_requested": True,
        "certification_inquiry_id": application,
    }
    url = "/api/admin/contests"
    assert client.post(url, json=payload | {"certification_requested": False}, headers=admin).status_code == 403
    response = client.post(url, json=payload, headers=admin)
    assert response.status_code == 200, response.text
    cid = response.json()["data"]["contest_id"]
    data = client.get(f"/api/operator/contests/{cid}/certification", headers=admin).json()["data"]
    assert data["checklist"]["applied"] and not data["certified_at"]
    assert cert.datetime.fromisoformat(data["schedule"]["applied_at"]).timestamp() == receipt
    assert client.post(url, json=payload, headers=admin).status_code == 409
    linked = client.get(
        "/api/admin/contact-inquiries", params={"certification_inquiry_id": application}, headers=admin
    )
    assert linked.json()["data"] == {"contest_id": cid}
    with store._session() as db:
        assert db.get(ContestCertificationRow, cid).inquiry_id == application
        contest = db.scalars(select(ContestRow).where(ContestRow.title == application)).one()
        assert not cert.can_launch(db, contest)


def test_event_delivery_retries_without_disclosing_reports(contest, monkeypatch):
    from sqlalchemy import select

    from app.orm_models import CertificationEventRow
    from app.services import certification_notifications as delivery

    cid, _pid, path, admin, owner, _reader, body = contest
    # Keep unrelated test contests out of this worker's time window.
    now = cert.now_utc() - timedelta(days=365)
    monkeypatch.setattr(delivery, "now_utc", lambda: now)
    assert client.put(path, headers=owner, json=body).status_code == 200
    body["revision"] += 1
    body["checklist"]["reviewed"] = True
    now += timedelta(seconds=1)
    assert client.put(path, headers=admin, json=body).status_code == 200
    sent = []

    def send(action, data, **kwargs):
        assert action == "certification-event"
        sent.append(data)
        return {"received": len(sent) > 1}

    monkeypatch.setattr(delivery.sso_client, "enabled", lambda: True)
    monkeypatch.setattr(delivery.sso_client, "call", send)
    assert delivery.deliver_next()
    assert sent[0]["kind"] == "submitted" and len(sent[0]["organizers"]) == 1
    assert "External submissions verified" not in str(sent)
    assert not delivery.deliver_next()
    now += timedelta(minutes=1)
    assert delivery.deliver_next() and sent[1] == sent[0]
    assert delivery.deliver_next() and sent[2]["kind"] == "approved"
    with store._session() as db:
        assert db.scalar(select(CertificationEventRow).where(CertificationEventRow.contest_id == cid)) is None


def test_reminders_only_once_for_each_schedule_and_stale_submission(contest, monkeypatch):
    from sqlalchemy import select

    from app.orm_models import CertificationEventRow
    from app.services import certification_notifications as delivery

    cid, pid, path, _admin, owner, _, body = contest
    start = cert.utc(store.get_contest(cid).start_at)
    now = start - timedelta(days=8)
    monkeypatch.setattr(delivery, "now_utc", lambda: now)
    pending = body | {"checklist": {"applied": True}}
    response = client.put(path, headers=owner, json=pending)
    assert response.status_code == 200
    delivery.stage_reminders()
    delivery.stage_reminders()
    body["revision"] += 1
    assert client.put(path, headers=owner, json=body).status_code == 200
    now = start - timedelta(days=6)
    delivery.stage_reminders()
    with store._session() as db:
        db.get(ProblemRow, pid).statement = "New material"
        db.commit()
    delivery.stage_reminders()
    delivery.stage_reminders()
    with store._session() as db:
        kinds = db.scalars(select(CertificationEventRow.kind).where(CertificationEventRow.contest_id == cid)).all()
        assert sorted(kinds) == ["applied", "deadline", "review", "submitted"]


@pytest.mark.parametrize("missing", ["history", "qualification"])
def test_owner_requires_level_a_and_prior_experience(contest, monkeypatch, missing):
    _, _, path, _, owner, _, body = contest
    if missing == "history":
        body["checklist"]["history_proof"] = ""
    else:
        lookup = cert.qualifications

        def unqualified_owner(people):
            profiles = lookup(people)
            for sid, person in people.items():
                if person["owner"]:
                    profiles[sid] = {"solved_count": 999}
            return profiles

        monkeypatch.setattr(cert, "qualifications", unqualified_owner)
    data = client.put(path, headers=owner, json=body).json()["data"]
    assert next(m for m in data["members"] if m["owner"])["level"] == "A"
    assert not data["steps"][1] and not data["schedule"]["submitted_at"]


def test_operator_changes_after_approval_preserve_the_review_and_launch(contest):
    from app.orm_models import CertificationEventRow

    cid, pid, path, admin, owner, _, body = contest
    body["revision"] = client.put(path, headers=owner, json=body).json()["data"]["revision"]
    body["checklist"]["reviewed"] = True
    approved = client.put(path, headers=admin, json=body).json()["data"]
    assert approved["certified_at"]
    reader = body["checklist"]["problems"][pid]["reviewers"][0]
    with cert.SessionLocal() as db:
        email = db.get(cert.StaffAccountRow, reader).email
    store.upsert_contest_operator(cid, f"{uuid4().hex}@zoj.com", "New reviewer", ["problem_reviewer"])
    assert cert.certified_ids([cid]) == {cid}
    assert store.remove_contest_operator(cid, email)
    data = client.get(path, headers=admin).json()["data"]
    assert data["certified_at"] == approved["certified_at"] and not data["stale"]
    assert data["members"] == approved["members"] and all(data["steps"])
    assert data["checklist"] == approved["checklist"]
    assert cert.certified_ids([cid]) == {cid}
    cert.certification_notifications.stage_reminders()
    with cert.SessionLocal.begin() as db:
        assert cert.can_launch(db, db.get(cert.ContestRow, cid))
        assert not db.query(CertificationEventRow).filter_by(contest_id=cid, kind="review").count()
        db.get(ProblemRow, pid).time_limit_ms += 100
    assert not cert.certified_ids([cid])
    assert client.get(path, headers=admin).json()["data"]["stale"]
    cert.certification_notifications.stage_reminders()
    with cert.SessionLocal() as db:
        assert not cert.can_launch(db, db.get(cert.ContestRow, cid))
        assert db.query(CertificationEventRow).filter_by(contest_id=cid, kind="review").count() == 1


def test_unapproved_review_still_checks_current_staff(contest):
    cid, _, path, admin, owner, _, body = contest
    submitted = client.put(path, headers=owner, json=body).json()["data"]
    store.upsert_contest_operator(cid, f"{uuid4().hex}@zoj.com", "Another author", ["problem_author"])
    data = client.get(path, headers=admin).json()["data"]
    assert data["stale"] and not data["checklist"]["qualifications"]
    body["revision"] = submitted["revision"]
    body["checklist"]["reviewed"] = True
    assert client.put(path, headers=admin, json=body).status_code == 409


def test_retrospective_is_single_contest_only_and_not_a_start_permission(contest):
    from app.services.errors import AppError

    cid, _, path, admin, _, _, body = contest
    params = {"expected_title": "Certification", "reason": "Historical decision", "actor": "ZOJ"}
    with cert.SessionLocal.begin() as db:
        with pytest.raises(AppError):
            cert.award_retrospective(db, cid, **params)
        row = db.get(cert.ContestRow, cid)
        row.status = "ended"
        row.start_at = cert.now_utc() - timedelta(days=2)
        row.end_at = cert.now_utc() - timedelta(days=1)
        db.flush()
        db.refresh(row)
        assert cert.award_retrospective(db, cid, **params)
        assert not cert.award_retrospective(db, cid, **params)
        assert not cert.can_launch(db, row)
        # Historical awards issued before the separate organization field.
        award = db.get(cert.ContestCertificationRow, cid)
        award.snapshot = {k: v for k, v in award.snapshot.items() if k != "organization"}
    assert cert.certified_ids([cid]) == {cid}
    store.upsert_contest_operator(cid, f"{uuid4().hex}@zoj.com", "New staff", ["problem_reviewer"])
    for endpoint, headers in (
        ("/api/public/contests", {}),
        ("/api/operator/contests", admin),
        ("/api/admin/contests", admin),
    ):
        rows = client.get(endpoint, headers=headers).json()["data"]
        assert next(item for item in rows if item["contest_id"] == cid)["zoj_certified"]
    assert client.get("/api/public/contests/" + cid).json()["data"]["contest"]["zoj_certified"]
    data = client.get(path, headers=admin).json()["data"]
    assert data["retrospective"] and data["certified_at"] and not data["can_edit"]
    assert not data["schedule"]["submitted_at"] and not data["checklist"]["reviewed"]
    assert client.put(path, headers=admin, json=body).status_code == 403
    assert client.put(path, headers=admin, json=transition(data, "force", "Withdraw")).status_code == 200
    assert not cert.certified_ids([cid])


@pytest.mark.parametrize("change", ["problem", "title", "organization", "reopened"])
def test_retrospective_only_covers_the_original_completed_contest(contest, change):
    cid, pid, path, admin, *_ = contest
    with cert.SessionLocal.begin() as db:
        row = db.get(cert.ContestRow, cid)
        row.status = "ended"
        row.start_at = cert.now_utc() - timedelta(days=2)
        row.end_at = cert.now_utc() - timedelta(days=1)
        db.flush()
        db.refresh(row)
        assert cert.award_retrospective(db, cid, expected_title=row.title, reason="Historical decision", actor="ZOJ")
    assert cert.certified_ids([cid]) == {cid}
    with cert.SessionLocal.begin() as db:
        row = db.get(cert.ContestRow, cid)
        if change == "problem":
            db.get(ProblemRow, pid).statement = "Replacement"
        elif change == "title":
            row.title = "Another contest"
        elif change == "organization":
            row.organization_name = "Another organization"
        else:
            row.status = "open"
    assert not cert.certified_ids([cid])
    data = client.get(path, headers=admin).json()["data"]
    assert data["stale"] and not data["certified_at"]
