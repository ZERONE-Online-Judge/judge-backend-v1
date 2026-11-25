"""Problem-code policy for writes; existing records stay readable."""
import re

from app.services.errors import AppError


_CODE = re.compile(r"[A-Za-z0-9]{1,16}")
_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def normalize_problem_code(value: str) -> str:
    # Validate before normalization: Unicode upper() can turn non-ASCII text
    # such as ß or ı into otherwise valid ASCII identifiers.
    if not isinstance(value, str) or _CODE.fullmatch(value) is None:
        raise AppError(422, "validation_error", "문제 번호는 영문과 숫자만 1~16자로 입력해 주세요.")
    return value.translate(_ASCII_UPPER)
