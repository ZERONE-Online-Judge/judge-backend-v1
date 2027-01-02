"""Shared wire contract. Canonical source: core_services_v1/packages/statement-notes."""
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

Locale = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")]


class Entry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    start: int = Field(ge=0, le=10_000_000)
    quote: str = Field(min_length=1, max_length=4000)
    prefix: str = Field(max_length=48)
    suffix: str = Field(max_length=48)
    color: str | None = Field(pattern=r"^#[a-fA-F0-9]{6}$")
    memo: str = Field(max_length=2000)

    @model_validator(mode="after")
    def content(self):
        if not self.quote.strip() or (not self.color and not self.memo.strip()):
            raise ValueError("Empty annotation")
        for text in [self.quote, self.prefix, self.suffix, self.memo]:
            if "\x00" in text:
                raise ValueError("Invalid text")
            text.encode()
        return self


class Notebook(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: int = Field(ge=0, lt=2**53-1)
    entries: list[Entry] = Field(max_length=100)

    @model_validator(mode="after")
    def unique(self):
        if len({e.id for e in self.entries}) != len(self.entries):
            raise ValueError("Duplicate annotation")
        if sum(len(e.quote) + len(e.memo) for e in self.entries) > 60000:
            raise ValueError("Too much text")
        return self
