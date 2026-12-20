"""Shared, stateless public-example runner. Vendored by Contest and Problems."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from threading import Lock

from .judge_catalog import assignment_profile

ACTIVE = {"waiting", "preparing", "judging"}
VERDICTS = {
    "accepted", "wrong_answer", "runtime_error", "time_limit_exceeded",
    "memory_limit_exceeded", "output_limit_exceeded", "compile_error", "system_error",
}
_starts = {}
_lock = Lock()


def throttle(actor):
    # Bound repeated clicks even if a user closes and reopens the dialog.
    with _lock:
        now = time.monotonic()
        if _starts.get(actor, 0) > now:
            return True
        if len(_starts) >= 4096:
            for old in [k for k, end in _starts.items() if end <= now]:
                del _starts[old]
            if len(_starts) >= 4096:
                return True
        _starts[actor] = now + 3
        return False


def ticket(secret, scope, token=None):
    """Bind a random job to the authenticated viewer and problem across replicas."""
    now = int(time.time())
    if token is None:
        key = f"{now}.{secrets.token_hex(16)}"
    elif re.fullmatch(r"[0-9]{10}\.[0-9a-f]{32}\.[0-9a-f]{64}", token):
        key = token.rsplit(".", 1)[0]
        if not -30 <= now - int(key.split(".")[0]) <= 3600:
            raise ValueError("expired")
    else:
        raise ValueError("invalid")
    raw = json.dumps(["zoj-sample-run-v1", scope, key], separators=(",", ":"))
    signature = hmac.digest(secret.encode(), raw.encode(), "sha256").hex()
    signed = key + "." + signature
    if token is not None and not hmac.compare_digest(token, signed):
        raise ValueError("invalid")
    return signed, "sample-" + hashlib.sha256(key.encode()).hexdigest()[:32]


def examples(statement, fallback=""):
    for source in (statement, fallback):
        match = re.match(r"^\s*<!--ZOJ_META:(.*?)-->", source or "", re.S)
        if not match:
            continue
        try:
            meta = json.loads(match[1])
        except ValueError:
            continue
        rows = meta.get("examples") if isinstance(meta, dict) else None
        if not isinstance(rows, list):
            continue
        pairs = [
            {name: str(item.get(name) or "") for name in ("input", "output")}
            for item in rows if isinstance(item, dict) and ("input" in item or "output" in item)
        ]
        if pairs:
            return pairs
    return []


def job(job_id, language, source, problem, pairs):
    return {
        "id": job_id,
        "required_capabilities": ["judge-zoj-runtime-v1", "editor-judge-full-v1"],
        "assignment": {
            **assignment_profile(language),
            "submission": {"submission_id": job_id, "submission_kind": "operator_test",
                           "language": language, "source_code": source},
            "problem": problem, "scoring_mode": "icpc", "collect_all_results": True,
            "package_files": [],
            "testcases": [
                {"display_order": i, "input_text": item["input"], "output_text": item["output"]}
                for i, item in enumerate(pairs, 1)
            ],
        },
    }


def _diagnostic(text):
    return re.sub(r"/var/lib/zerone-judge/[a-zA-Z0-9_-]+/(?:cases/[0-9]+/)?", "", text or "")


def _case(item):
    status = item.get("final_status")
    if status not in VERDICTS:
        status = "system_error"
    try:
        raw = base64.b64decode(item.get("output_base64") or "", validate=True)
    except (TypeError, ValueError):
        raw, status = b"", "system_error"
    return {
        "index": item["index"], "status": status,
        "runtime_ms": item.get("runtime_ms"), "memory_kb": item.get("memory_kb"),
        "output": raw[:65536].decode("utf-8", "replace"),
        "truncated": bool(item.get("output_truncated") or len(raw) > 65536),
        "error": _diagnostic(item.get("judge_message"))[-8192:] if status == "runtime_error" else "",
    }


def progress(job_id, run, fetch_result):
    if not run or run.get("id") != job_id:
        raise LookupError()
    status = run.get("status")
    result = run.get("result")
    if status == "completed" and not result and run.get("result_available"):
        result = (fetch_result() or {}).get("result")
    result = result or {}
    if status not in ACTIVE:
        status = result.get("final_status") if status == "completed" else None
        if status not in VERDICTS:
            status = "system_error"
    cases = result.get("testcase_results") or run.get("testcase_results") or []
    return {
        "status": status, "done": status not in ACTIVE,
        "current": run.get("progress_current") or len(cases),
        "cases": [_case(c) for c in sorted(cases, key=lambda c: c["index"])],
        "error": _diagnostic(result.get("compile_message") or result.get("judge_message"))[-16384:]
                 if status == "compile_error" else "",
    }
