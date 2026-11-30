from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from app.services import credit_handles, sso_client
from app.services.errors import AppError


def test_resolves_only_matched_registered_handles_and_retries_after_ttl(monkeypatch):
    monkeypatch.setattr(sso_client, "enabled", lambda: True)
    now = [0]
    monkeypatch.setattr(credit_handles, "monotonic", lambda: now[0])
    looked_up = Counter()
    handle = ["author.id"]

    def get_account(action, body, *, timeout):
        assert action == "accounts/by-email"
        assert timeout == credit_handles._REQUEST_TIMEOUT
        email = body["email"]
        looked_up[email] += 1
        if email == "unavailable@zoj.com":
            raise AppError(503, "sso_unavailable", "Unavailable")
        if email == "missing@zoj.com":
            raise AppError(404, "account_not_found", "Account not found")
        return {
            "author@zoj.com": {"email": email, "handle": handle[0]},
            "mismatch@zoj.com": {"email": "different@zoj.com", "handle": "different"},
            "no-id@zoj.com": {"email": email, "handle": None, "display_name": "localname"},
            "private@zoj.com": {"email": email, "handle": email},
        }[email]

    monkeypatch.setattr(sso_client, "call", get_account)
    resolver = credit_handles.CreditHandleLookup()
    emails = ["author@zoj.com", "mismatch@zoj.com", "no-id@zoj.com", "missing@zoj.com",
              "private@zoj.com", "unavailable@zoj.com"]
    assert resolver.get(emails) == {"author@zoj.com": "author.id"}
    assert resolver.get([*emails, "author@zoj.com"]) == {"author@zoj.com": "author.id"}
    assert all(looked_up[email] == 1 for email in emails)
    now[0] += credit_handles._RETRY_SECONDS
    assert resolver.get(emails) == {"author@zoj.com": "author.id"}
    assert looked_up["unavailable@zoj.com"] == 2
    assert looked_up["mismatch@zoj.com"] == 2
    assert looked_up["missing@zoj.com"] == 1
    now[0] += credit_handles._CACHE_SECONDS
    handle[0] = "updated.id"
    assert resolver.get(emails) == {"author@zoj.com": "updated.id"}


def test_slow_lookup_is_shared_and_graceful(monkeypatch):
    monkeypatch.setattr(sso_client, "enabled", lambda: True)
    monkeypatch.setattr(credit_handles, "_RESPONSE_BUDGET", 0)
    entered = Event()
    release = Event()
    calls = []

    def get_account(action, body, *, timeout):
        calls.append(body["email"])
        entered.set()
        assert release.wait(2)
        return {"email": body["email"], "handle": "new.id"}

    monkeypatch.setattr(sso_client, "call", get_account)
    resolver = credit_handles.CreditHandleLookup()
    email = "person@zoj.com"
    try:
        assert resolver.get([email]) == {}
        assert entered.wait(1)
        with ThreadPoolExecutor(max_workers=3) as requests:
            assert list(requests.map(resolver.get, [[email]] * 3)) == [{}, {}, {}]
        assert calls == [email]
        future = resolver._pending[email]
    finally:
        release.set()
    future.result(timeout=1)
    assert resolver.get([email]) == {email: "new.id"}
