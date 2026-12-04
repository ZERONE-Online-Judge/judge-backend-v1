"""Common new executable-source admission; stored receipts are unchanged."""
from typing import Annotated

from pydantic import BeforeValidator, Field

from app.services.errors import AppError

MAX_SOURCE_BYTES = 1024 * 1024


def require_source_size(value):
    # Character count short-circuits huge strings before allocating UTF-8.
    # A bounded multibyte string then needs at most 4 MiB for this check.
    if isinstance(value, str):
        if len(value) > MAX_SOURCE_BYTES:
            raise AppError(422, "source_code_too_large", "소스 코드는 UTF-8 기준 1 MiB 이하만 제출할 수 있습니다.")
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError:
            raise AppError(422, "source_code_encoding_invalid", "소스 코드는 올바른 UTF-8 문자열이어야 합니다.") from None
        if size > MAX_SOURCE_BYTES:
            raise AppError(422, "source_code_too_large", "소스 코드는 UTF-8 기준 1 MiB 이하만 제출할 수 있습니다.")
    return value


SourceCode = Annotated[str, Field(min_length=1, max_length=MAX_SOURCE_BYTES), BeforeValidator(require_source_size)]
