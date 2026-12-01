from pathlib import PurePosixPath

from app.services.errors import AppError


MIB = 1024 * 1024
PROBLEM_FILE_MAX_BYTES = 128 * MIB
STATEMENT_IMAGE_MAX_BYTES = 16 * MIB
TESTCASE_ZIP_MAX_BYTES = 512 * MIB
TESTCASE_ZIP_EXPANDED_MAX_BYTES = 2 * 1024 * MIB
TESTCASE_ZIP_MAX_ENTRIES = 20_000

_STATEMENT_ASSET_CATEGORIES = {"assets", "problem-assets", "editorial-assets"}
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".avif"}


def problem_file_limit(storage_key: str, content_type: str) -> int:
    path = PurePosixPath(storage_key)
    category = path.parts[4:5] if path.parts[2:3] == ("problems",) else path.parts[2:3]
    if category and category[0] in _STATEMENT_ASSET_CATEGORIES and (
        content_type.lower().startswith("image/") or path.suffix.lower() in _IMAGE_SUFFIXES
    ):
        return STATEMENT_IMAGE_MAX_BYTES
    return PROBLEM_FILE_MAX_BYTES


def require_size_limit(size: int, limit: int, filename: str) -> None:
    if size > limit:
        raise AppError(413, "problem_file_too_large", f"{filename}: 개별 파일은 {limit / MIB:g} MiB 이하여야 합니다.")
