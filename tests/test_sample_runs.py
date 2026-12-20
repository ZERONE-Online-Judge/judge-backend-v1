from app import sample_runs
from pydantic import SecretStr

from app.routers import participant
from app.services.store import store
from app.settings import settings
from test_participant_access import client, context


def test_samples_use_public_statement_and_respect_contest_switch(context, monkeypatch):
    c = context
    pid = c["problem"].problem_id
    store.update_problem(c["cid"], pid, statement='<!--ZOJ_META:{"examples":[{"output":"hi"}]}-->test')
    monkeypatch.setattr(settings, "core_judge_token", SecretStr("x" * 45))
    monkeypatch.setattr(settings, "core_judge_api_url", "https://core.example/api")
    calls = []
    def send(method, path, payload=None):
        calls.append((method, path, payload))
        return {"id": calls[0][2]["id"], "status": "preparing"}
    monkeypatch.setattr(participant, "_sample_call", send)
    url = c["base"] + f"/problems/{pid}/sample-runs"
    data = {"language": "cpp17", "source_code": "int main(){}"}
    assert client.post(url, json=data).status_code in (401, 403, 404)
    r = client.post(url, json=data, headers=c["legacy"])
    assert r.status_code in (200, 202), r.text
    token = r.json()["data"]["token"]
    assignment = calls[0][2]["assignment"]
    assert assignment["collect_all_results"] and assignment["testcases"] == [
        {"display_order": 1, "input_text": "", "output_text": "hi"}]
    assert client.get(url + "/" + token, headers=c["legacy"]).json()["data"]["status"] == "preparing"
    assert client.get(url + "/" + token, headers=c["other"]).status_code in (403, 404)
    store.update_contest_settings(c["cid"], sample_tests_enabled=False)
    assert client.post(url, json=data, headers=c["legacy"]).status_code == 404
    assert client.get(url + "/" + token, headers=c["legacy"]).status_code == 404
    assert len(calls) == 2


def test_complete_sample_console_preserves_caret_and_first_error():
    diagnostic = "Main.c:3:16: error: expected ';' before 'return'\n    3 |     puts(\"hi\")\n      |               ^\n" + "note\n" * 4000
    result = sample_runs.progress("id", dict(id="id", status="completed", result={
        "final_status": "compile_error", "compile_message": diagnostic
    }), lambda: None)
    assert result["error"] == diagnostic
    result = sample_runs.progress("id", dict(id="id", status="judging", testcase_results=[
        dict(index=1, final_status="runtime_error", judge_message=diagnostic)
    ]), lambda: None)
    assert result["cases"][0]["error"] == diagnostic
