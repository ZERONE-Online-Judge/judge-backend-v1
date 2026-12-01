"""Stage paired testcase archives without retaining expanded files in memory."""
from contextlib import contextmanager
import hashlib
from pathlib import PurePosixPath
import re
import struct
import tempfile
from uuid import uuid4
import zipfile
import zlib

from app.services import upload_limits
from app.services.errors import AppError
from app.services.storage import object_storage
from app.services.testcase_verifier import UploadedTestcase


def _check_archive_directory(source) -> None:
    source.seek(0, 2)
    size = source.tell()
    if size > upload_limits.TESTCASE_ZIP_MAX_BYTES:
        limit = upload_limits.TESTCASE_ZIP_MAX_BYTES / upload_limits.MIB
        raise AppError(413, "archive_too_large", f"테스트케이스 ZIP은 {limit:g} MiB 이하여야 합니다.")
    # Bound the directory before ZipFile allocates an object for each entry.
    source.seek(max(0, size - 65_557))
    tail = source.read()
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < 22:
        raise zipfile.BadZipFile("Missing central directory")
    _, disk, directory_disk, disk_entries, count, size, _, comment = struct.unpack_from(
        "<4s4H2LH", tail, offset,
    )
    if (
        disk or directory_disk or disk_entries != count
        or count > upload_limits.TESTCASE_ZIP_MAX_ENTRIES
        or size > upload_limits.TESTCASE_ZIP_MAX_ENTRIES * 1024
        or len(tail) - offset != 22 + comment
    ):
        raise zipfile.BadZipFile("Invalid or oversized central directory")
    source.seek(0)


def _pairs(archive: zipfile.ZipFile) -> list[tuple[str, zipfile.ZipInfo, zipfile.ZipInfo]]:
    pairs: dict[str, dict[str, zipfile.ZipInfo]] = {}
    expanded_size = 0
    if len(archive.infolist()) > upload_limits.TESTCASE_ZIP_MAX_ENTRIES:
        raise zipfile.BadZipFile("Too many entries")
    for info in archive.infolist():
        path = PurePosixPath(info.filename.replace("\\", "/"))
        if info.is_dir() or path.name.startswith(".") or "__MACOSX" in path.parts:
            continue
        suffix = path.suffix.lower()
        if suffix not in {".in", ".out"}:
            continue
        upload_limits.require_size_limit(
            info.file_size, upload_limits.PROBLEM_FILE_MAX_BYTES, info.filename,
        )
        expanded_size += info.file_size
        if expanded_size > upload_limits.TESTCASE_ZIP_EXPANDED_MAX_BYTES:
            raise AppError(413, "archive_unpacked_too_large", "테스트케이스 ZIP을 푼 전체 크기가 한도를 초과했습니다.")
        stem = str(path.with_suffix(""))
        pair = pairs.setdefault(stem, {})
        if suffix in pair:
            raise AppError(422, "duplicate_testcase_file", f"같은 이름의 테스트케이스 파일이 있습니다: {info.filename}")
        pair[suffix] = info
    result = []
    missing = []
    for stem, pair in sorted(pairs.items()):
        if ".in" not in pair or ".out" not in pair:
            missing.append(stem)
            continue
        result.append((stem, pair[".in"], pair[".out"]))
    if missing:
        raise AppError(422, "testcase_pair_missing", f".in/.out 쌍이 맞지 않습니다: {', '.join(missing[:5])}")
    if not result:
        raise AppError(422, "testcase_pair_missing", "ZIP 안에 .in/.out 테스트케이스 쌍이 없습니다.")
    return result


def _write_entry(archive: zipfile.ZipFile, entry: zipfile.ZipInfo, key: str) -> str:
    digest = hashlib.sha256()
    size = 0
    with archive.open(entry) as reader, tempfile.TemporaryFile("w+b") as temporary:
        while chunk := reader.read(upload_limits.MIB):
            size += len(chunk)
            upload_limits.require_size_limit(size, upload_limits.PROBLEM_FILE_MAX_BYTES, entry.filename)
            if size > entry.file_size:
                raise zipfile.BadZipFile("Expanded file size does not match directory")
            digest.update(chunk)
            temporary.write(chunk)
        if size != entry.file_size:
            raise zipfile.BadZipFile("Expanded file size does not match directory")
        temporary.seek(0)
        object_storage.write_stream(key, temporary, size, "text/plain")
    return digest.hexdigest()


@contextmanager
def staged_testcase_zip(source, contest_id: str, problem_id: str):
    keys = []
    completed = False
    try:
        try:
            _check_archive_directory(source)
            cases = []
            with zipfile.ZipFile(source) as archive:
                batch_id = uuid4().hex
                prefix = f"contests/{contest_id}/problems/{problem_id}/testcases/imports/{batch_id}"
                for index, (stem, testcase_input, testcase_output) in enumerate(_pairs(archive), start=1):
                    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "-", stem).strip("-") or f"{index:03d}"
                    input_key = f"{prefix}/{index:03d}-{safe_stem}.in"
                    output_key = f"{prefix}/{index:03d}-{safe_stem}.out"
                    keys.extend((input_key, output_key))
                    cases.append(UploadedTestcase(
                        display_order=index, input_storage_key=input_key, output_storage_key=output_key,
                        input_sha256=_write_entry(archive, testcase_input, input_key),
                        output_sha256=_write_entry(archive, testcase_output, output_key),
                    ))
        except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError) as error:
            raise AppError(422, "invalid_archive", "테스트케이스 ZIP을 열거나 읽을 수 없습니다.") from error
        yield cases
        completed = True
    finally:
        if not completed:
            for key in keys:
                try:
                    object_storage.delete(key)
                except Exception:
                    pass
