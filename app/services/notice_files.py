"""Store notice uploads only on publication. Never accept client-supplied object keys."""
import logging
import re
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from starlette.responses import Response, StreamingResponse

from app.services.errors import AppError
from app.services.storage import object_storage

MAX_SIZE = 50 * 1024 * 1024
MAX_COUNT = 10


def key(item):
    return "service-notices/" + item["id"]


def discard(items):
    for item in items:
        try:
            object_storage.delete(key(item))
        except Exception:
            logging.getLogger(__name__).exception("Notice attachment cleanup failed")


def media_type(name, head):
    ext = Path(name).suffix.lower()
    for suffixes, signature, mime in (
        ((".png",), b"\x89PNG\r\n\x1a\n", "image/png"),
        ((".jpg", ".jpeg"), b"\xff\xd8\xff", "image/jpeg"),
        ((".gif",), b"GIF8", "image/gif"),
        ((".webm",), b"\x1aE\xdf\xa3", "video/webm"),
    ):
        if ext in suffixes and head.startswith(signature):
            return mime
    if ext == ".webp" and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if ext == ".mp4" and head[4:8] == b"ftyp":
        return "video/mp4"
    # Documents, archives and unrecognized media are download-only.
    return "application/octet-stream"


@contextmanager
def uploading(files):
    if len(files) > MAX_COUNT or sum(f.size or 0 for f in files) > MAX_SIZE:
        raise AppError(413, "notice_limit", "첨부 파일은 최대 10개, 합계 50MB까지 가능합니다.")
    items = []
    try:
        for upload in files:
            name = (upload.filename or "").strip()
            if not upload.size or not name or len(name) > 180 or re.search(r"[\\/\x00-\x1f\x7f]", name):
                raise AppError(422, "notice_file", "파일 이름 또는 크기를 확인해 주세요.")
            mime = media_type(name, upload.file.read(32))
            upload.file.seek(0)
            item = dict(id=uuid4().hex, name=name, size=upload.size, type=mime)
            items.append(item)
            object_storage.write_stream(key(item), upload.file, upload.size, mime)
        yield items
    except Exception:
        discard(items)
        raise


def combine(existing, remove_ids, additions):
    remove = set(remove_ids)
    if remove.difference(item["id"] for item in existing):
        raise AppError(409, "notice_changed", "첨부 파일이 변경되었습니다. 다시 열어 주세요.")
    kept = [item for item in existing if item["id"] not in remove] + additions
    if len(kept) > MAX_COUNT or sum(item["size"] for item in kept) > MAX_SIZE:
        raise AppError(413, "notice_limit", "첨부 파일은 최대 10개, 합계 50MB까지 가능합니다.")
    return kept, [item for item in existing if item["id"] in remove]


def serve(item, byte_range, download):
    size = item["size"]
    start, end = 0, size - 1
    mode = "inline" if not download and item["type"].startswith(("image/", "video/")) else "attachment"
    headers = {
        "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox",
        "Accept-Ranges": "bytes", "Cache-Control": "no-cache",
        "Content-Disposition": f"{mode}; filename*=UTF-8''{quote(item['name'], safe='')}",
    }
    if byte_range:
        match = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", byte_range)
        if match and match[1]:
            start = int(match[1])
            end = min(end, int(match[2])) if match[2] else end
        elif match and match[2]:
            start = max(size - int(match[2]), 0)
        else:
            start = size
        if start > end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = end - start + 1
    headers["Content-Length"] = str(length)

    def chunks():
        remaining = length
        with object_storage.open_reader(key(item), offset=start, length=length) as stream:
            while remaining > 0:
                part = stream.read(min(256 * 1024, remaining))
                if not part:
                    break
                remaining -= len(part)
                yield part

    return StreamingResponse(chunks(), status_code=206 if byte_range else 200, headers=headers, media_type=item["type"])
