"""Canonical submission languages and contest and problem admission policy."""
from pydantic import BaseModel, Field, field_validator
from app.services.errors import AppError

from app.judge_catalog import (ACTIVE_LANGUAGES, CATALOG_CAPABILITY, canonical_language)
from typing import Literal

DEFAULT_LANGUAGES = LANGUAGES = ACTIVE_LANGUAGES
JudgeLanguage = Literal[tuple(ACTIVE_LANGUAGES)]
NEW_LANGUAGES = set(ACTIVE_LANGUAGES)
RUNTIME_CAPABILITY = CATALOG_CAPABILITY


def validate_languages(value):
    if isinstance(value, list):
        value = [canonical_language(item) for item in value]
    if not isinstance(value, list) or not value or len(value) > len(LANGUAGES) or any(item not in LANGUAGES for item in value) or len(set(value)) != len(value):
        raise ValueError("제출 가능한 언어를 중복 없이 한 개 이상 선택하세요.")
    return list(dict.fromkeys(value))


class ProgrammingLanguages(BaseModel):
    allowed_languages: list[str] = Field(default_factory=lambda: list(DEFAULT_LANGUAGES))

    @field_validator("allowed_languages", mode="before")
    @classmethod
    def languages(cls, value):
        return validate_languages(value)


class ContestProgrammingLanguages(BaseModel):
    allowed_languages: list[str] | None = None

    @field_validator("allowed_languages", mode="before")
    @classmethod
    def languages(cls, value):
        return validate_languages(value) if value is not None else None


def require_problem_language_subset(problem_languages, contest_languages):
    if contest_languages is not None and any(canonical_language(language) not in contest_languages for language in problem_languages):
        raise AppError(422, "contest_language_not_allowed", "대회에서 허용한 제출 언어만 문제에 설정할 수 있습니다.")


def require_allowed(problem, language, contest_languages=None):
    if language not in LANGUAGES:
        raise AppError(422, "unsupported_language", "지원하지 않는 제출 언어입니다.")
    if contest_languages is not None and language not in contest_languages:
        raise AppError(422, "contest_language_not_allowed", "이 대회에서 허용하지 않는 제출 언어입니다.")
    problem_languages = problem.allowed_languages
    if language not in problem_languages:
        raise AppError(422, "language_not_allowed", "이 문제에서 허용하지 않는 제출 언어입니다.")
