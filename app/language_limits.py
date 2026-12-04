"""Language limits: explicit value, disabled correction, then automatic policy."""
from .judge_catalog import TIME, MEMORY, effective_limits, migrate_limit_keys, MIGRATION_MAP

EDITOR_LANGUAGES = MIGRATION_MAP


def exported_limits(limits):
    return {key: dict(value) for key,value in migrate_limit_keys(limits or {}).items()}


def agent_problem(problem):
    # Existing agents already honor explicit values. Resolve the new checkbox
    # before dispatch so mixed-version fleets cannot silently re-enable it.
    limits = {}
    for language, value in (problem.get("language_resource_limits") or {}).items():
        value = value.model_dump(exclude_none=True) if hasattr(value, "model_dump") else dict(value)
        if value.get("disable_auto_adjustment") is True:
            value = effective_limits(problem["time_limit_ms"], problem["memory_limit_mb"], language, value)
        else:
            value.pop("disable_auto_adjustment", None)
        limits[language] = value
    return {**problem, "language_resource_limits": limits}
