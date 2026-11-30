"""Look up registered SSO handles for public contest credits."""

from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, wait
import re
from threading import Lock
from time import monotonic

from app.services import sso_client
from app.services.errors import AppError


# Core can still hold legitimate handles registered under its previous rules.
_HANDLE = re.compile(r"[a-z0-9_.]{4,16}|[a-z0-9][a-z0-9_]{2,23}")
_CACHE_SIZE = 2048
_CACHE_SECONDS = 60
_RETRY_SECONDS = 5
_MAX_PENDING = 32
_REQUEST_TIMEOUT = 1.0
_RESPONSE_BUDGET = 1.25


class CreditHandleLookup:
    def __init__(self):
        self._lock = Lock()
        self._cache: OrderedDict[str, tuple[str | None, float]] = OrderedDict()
        self._pending: dict[str, Future] = {}
        self._workers = ThreadPoolExecutor(max_workers=8, thread_name_prefix="credit-handle")

    def _refresh(self, email: str) -> None:
        handle = None
        ttl = _RETRY_SECONDS
        try:
            data = sso_client.call("accounts/by-email", {"email": email}, timeout=_REQUEST_TIMEOUT)
            if data.get("email") == email:
                proposed = data.get("handle")
                if isinstance(proposed, str) and _HANDLE.fullmatch(proposed):
                    handle = proposed
                ttl = _CACHE_SECONDS
        except AppError as error:
            if error.code == "account_not_found":
                ttl = _CACHE_SECONDS
        finally:
            with self._lock:
                self._cache[email] = handle, monotonic() + ttl
                self._cache.move_to_end(email)
                if len(self._cache) > _CACHE_SIZE:
                    self._cache.popitem(last=False)
                del self._pending[email]

    def get(self, emails: list[str]) -> dict[str, str]:
        if not emails or not sso_client.enabled():
            return {}

        waiting = []
        with self._lock:
            now = monotonic()
            for email in dict.fromkeys(emails):
                entry = self._cache.get(email)
                if entry and now < entry[1]:
                    self._cache.move_to_end(email)
                    continue
                if email not in self._pending and len(self._pending) < _MAX_PENDING:
                    self._pending[email] = self._workers.submit(self._refresh, email)
                if email in self._pending:
                    waiting.append(self._pending[email])

        if waiting:
            wait(waiting, timeout=_RESPONSE_BUDGET)

        with self._lock:
            now = monotonic()
            return {
                email: handle for email in emails
                if (entry := self._cache.get(email)) and (handle := entry[0]) and now < entry[1]
            }


lookup = CreditHandleLookup()
