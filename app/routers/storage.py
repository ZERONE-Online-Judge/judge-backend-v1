import hashlib
import re
import tempfile
from urllib.parse import quote
import mimetypes

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse, Response
from starlette.concurrency import run_in_threadpool

from app.services import upload_limits
from app.services.authz import require_contest_staff
from app.services.errors import AppError, not_found, permission_denied
from app.services.responses import ok
from app.services.storage import object_storage
from app.services.store import store

router = APIRouter(tags=["storage"])
UPLOAD_SHA256_HEADER = "X-Content-SHA256"


def _authorize_object(
    request: Request, storage_key: str, expires: int, signature: str, *,
    participant_member_id: str | None = None,
) -> None:
    try:
        object_storage.validate_key(storage_key)
    except ValueError:
        raise AppError(422, "invalid_storage_key", "Invalid storage key.")
    parts = storage_key.split("/")
    if signature and object_storage.valid_signature(
        request.method, storage_key, expires, signature, participant_member_id=participant_member_id,
    ):
        if participant_member_id is not None:
            if request.method != "GET" or len(parts) < 3 or parts[0] != "contests":
                raise permission_denied("A valid storage URL is required.")
            store.require_participant_problem_asset_access(parts[1], participant_member_id)
        return
    # Editors can inspect testcase/source text with their current token. Images use
    # short-lived signed URLs because browser image requests carry no bearer token.
    if request.method == "GET" and len(parts) >= 3 and parts[0] == "contests":
        require_contest_staff(request, parts[1], "contest.problem.resource.view")
        return
    raise permission_denied("A valid storage URL is required.")


@router.get("/storage/download-url")
def storage_download_url(storage_key: str, request: Request):
    _authorize_object(request, storage_key, 0, "")
    if object_storage.size_bytes(storage_key) is None:
        raise not_found()
    return ok(request, {"download_url": object_storage.presigned_get_url(storage_key) + "&download=true"})


def _byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    if not header:
        return None
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not match or not size or not any(match.groups()):
        raise ValueError("Unsatisfiable range")
    left, right = match.groups()
    if not left:
        if not int(right):
            raise ValueError("Unsatisfiable range")
        return max(0, size - int(right)), size - 1
    start, end = int(left), min(size - 1, int(right)) if right else size - 1
    if start > end or start >= size:
        raise ValueError("Unsatisfiable range")
    return start, end


@router.get("/storage/objects/{storage_key:path}")
def get_storage_object(
    storage_key: str, request: Request, expires: int = 0, signature: str = "",
    download: bool = False, participant_member_id: str | None = None,
):
    _authorize_object(request, storage_key, expires, signature, participant_member_id=participant_member_id)
    size = object_storage.size_bytes(storage_key)
    if size is None:
        raise not_found()
    headers = {"Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff"}
    if participant_member_id is not None:
        headers["Cache-Control"] = "private, no-store"
    try:
        selected = _byte_range(request.headers.get("range"), size)
    except ValueError:
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
    start, end = selected if selected else (0, size - 1)
    length = max(0, end - start + 1)
    headers["Content-Length"] = str(length)
    if selected:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if download:
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(storage_key.rsplit("/", 1)[-1], safe="")

    def stream():
        with object_storage.open_reader(storage_key, offset=start, length=length) as source:
            remaining = length
            while remaining:
                chunk = source.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    media_type = mimetypes.guess_type(storage_key)[0] or "application/octet-stream"
    return StreamingResponse(stream(), status_code=206 if selected else 200, media_type=media_type, headers=headers)


@router.put("/storage/objects/{storage_key:path}")
async def put_storage_object(
    storage_key: str, request: Request, response: Response, expires: int = 0, signature: str = "",
):
    _authorize_object(request, storage_key, expires, signature)
    content_type = request.headers.get("content-type", "application/octet-stream")
    filename = storage_key.rsplit("/", 1)[-1]
    limit = upload_limits.problem_file_limit(storage_key, content_type)
    try:
        declared_length = int(request.headers.get("content-length", 0))
        if declared_length < 0:
            raise ValueError()
    except ValueError:
        raise AppError(422, "invalid_upload_length", "잘못된 업로드 크기입니다.")
    upload_limits.require_size_limit(declared_length, limit, filename)

    digest = hashlib.sha256()
    with tempfile.TemporaryFile("w+b") as uploaded:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            upload_limits.require_size_limit(size, limit, filename)
            digest.update(chunk)
            await run_in_threadpool(uploaded.write, chunk)
        uploaded.seek(0)
        await run_in_threadpool(object_storage.write_stream, storage_key, uploaded, size, content_type)
    response.headers[UPLOAD_SHA256_HEADER] = digest.hexdigest()
    return ok(request, {"storage_key": storage_key})
