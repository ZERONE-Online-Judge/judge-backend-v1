"""Bounded internal timing evidence; absent values remain absent for old agents."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TimeoutOrigin = Literal["cpu", "wall", "watchdog", "unknown"]


class AttemptMeasurement(BaseModel):
    """Private measurements emitted by the agent's serial TLE confirmation."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["accepted", "wrong_answer", "time_limit_exceeded", "memory_limit_exceeded",
                    "runtime_error", "output_limit_exceeded", "compile_error", "system_error"]
    runtime_ms: int | None = Field(default=None, ge=0, le=86400000, strict=True)
    memory_kb: int | None = Field(default=None, ge=0, le=2**53 - 1, strict=True)
    guest_cpu: int | None = Field(default=None, ge=0, le=2**31 - 1, strict=True)
    isolate_box_id: int | None = Field(default=None, ge=0, le=2**31 - 1, strict=True)
    timing_source: Literal["isolate"] | None = None
    timing_status: Literal["OK", "TO", "RE", "SG", "XX"] | None = None
    timeout_origin: TimeoutOrigin | None = None
    cpu_seconds: float | None = Field(default=None, ge=0, le=86400, strict=True, allow_inf_nan=False)
    wall_seconds: float | None = Field(default=None, ge=0, le=86400, strict=True, allow_inf_nan=False)
    cpu_limit_seconds: float | None = Field(default=None, ge=0, le=86400, strict=True, allow_inf_nan=False)
    wall_limit_seconds: float | None = Field(default=None, ge=0, le=86400, strict=True, allow_inf_nan=False)
    cpu_runtime_ms: int | None = Field(default=None, ge=0, le=86400000, strict=True)
    wall_runtime_ms: int | None = Field(default=None, ge=0, le=86400000, strict=True)
    cpu_limit_ms: int | None = Field(default=None, ge=0, le=86400000, strict=True)
    wall_limit_ms: int | None = Field(default=None, ge=0, le=86400000, strict=True)


class TimingEvidence(BaseModel):
    timeout_origin: TimeoutOrigin | None = None
    retry_reason: TimeoutOrigin | None = None
    cpu_runtime_ms: int | None = Field(default=None, ge=0, le=86400000, strict=True)
    wall_runtime_ms: int | None = Field(default=None, ge=0, le=86400000, strict=True)
    cpu_limit_ms: int | None = Field(default=None, ge=0, le=86400000, strict=True)
    wall_limit_ms: int | None = Field(default=None, ge=0, le=86400000, strict=True)
    attempts: int | None = Field(default=None, ge=1, le=2, strict=True)
    initial_attempt: AttemptMeasurement | None = None
    confirmation_attempt: AttemptMeasurement | None = None
    confirmation_affinity: Literal["same_guest_cpu", "legacy_serial", "unknown"] | None = None


TIMING_FIELDS = tuple(TimingEvidence.model_fields)


def timing_evidence(value):
    return TimingEvidence.model_validate(value).model_dump(exclude_none=True)
