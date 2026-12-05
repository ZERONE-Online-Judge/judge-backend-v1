"""Normalize old checker configuration without relabeling submission history."""
from .judge_catalog import ACTIVE_LANGUAGES, canonical_language, runtime_profile_id


def checker_metadata(filename, language=None):
    language = canonical_language(language) if language else None
    if language is None:
        language = next((lang for suffix,lang in ((".cpp","cpp17"),(".cc","cpp17"),(".cxx","cpp17"),(".c++","cpp17"),(".c","c99"),(".py","python311"),(".java","java8")) if filename.lower().endswith(suffix)), None)
    if language not in ACTIVE_LANGUAGES:
        raise ValueError("Checker needs an explicit current source language")
    return {"source_language": language, "runtime_profile_id": runtime_profile_id(language)}
