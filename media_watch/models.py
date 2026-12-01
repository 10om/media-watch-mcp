"""Explicit import format. Unknown fields are rejected rather than silently discarded."""
from typing import Literal, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Section = Literal["body", "platform_fields", "attachments", "transcript", "image_text",
                  "visual", "comments", "danmaku", "metrics"]
SECTIONS = Section.__args__


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(Record):
    id: str = Field(min_length=1, max_length=200)
    text: str = Field(max_length=32000)
    origin: Literal["source", "caption", "asr", "ocr", "vision", "translation"]
    parent_id: Optional[str] = Field(None, max_length=200)
    asset_id: Optional[str] = Field(None, max_length=200)
    image_number: Optional[int] = Field(None, ge=1)
    start_ms: Optional[int] = Field(None, ge=0)
    end_ms: Optional[int] = Field(None, ge=0)
    author: Optional[str] = Field(None, max_length=200)
    author_id: Optional[str] = Field(None, max_length=200)
    is_creator: Optional[bool] = None
    url: Optional[str] = Field(None, max_length=2048)
    published_at: Optional[str] = Field(None, max_length=80)
    field_name: Optional[str] = Field(None, max_length=200)
    value: Optional[object] = None

    @field_validator("url")
    @classmethod
    def valid_url(cls, value):
        if value is not None:
            parsed = urlsplit(value)
            if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None:
                raise ValueError("expected an HTTP(S) source reference without credentials")
        return value

    @model_validator(mode="after")
    def time_range(self):
        if self.end_ms is not None and (self.start_ms is None or self.end_ms < self.start_ms):
            raise ValueError("invalid evidence time range")
        return self


class Coverage(Record):
    state: Literal["complete", "sampled", "pending", "unavailable", "failed", "not_applicable", "unknown"]
    platform_reported_count: Optional[int] = Field(None, ge=0)
    reason: Optional[str] = Field(None, max_length=400)
    selection: Optional[str] = Field(None, max_length=200)
    ranges_ms: list[tuple[int, int]] = Field(default_factory=list, max_length=100)


class Item(Record):
    id: str = Field(min_length=1, max_length=200)
    title: str = Field(max_length=1000)
    url: str = Field(max_length=2048)
    author_id: Optional[str] = Field(None, min_length=1, max_length=200)
    author_name: Optional[str] = Field(None, max_length=200)
    published_at: Optional[str] = Field(None, max_length=80)
    edited_at: Optional[str] = Field(None, max_length=80)
    duration_s: Optional[float] = Field(None, ge=0, le=864000)
    sections: dict[Section, list[Evidence]] = Field(default_factory=dict)
    coverage: dict[Section, Coverage] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def valid_url(cls, value):
        return Evidence.valid_url(value)

    @model_validator(mode="after")
    def consistent_evidence(self):
        for section, rows in self.sections.items():
            if section not in self.coverage:
                raise ValueError(f"missing coverage for {section}")
            if len(rows) > 5000 or len({row.id for row in rows}) != len(rows):
                raise ValueError(f"too many or duplicate evidence IDs in {section}")
            if self.coverage[section].state == "not_applicable" and rows:
                raise ValueError(f"not_applicable section contains evidence: {section}")
        return self


class Batch(Record):
    source: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    items: list[Item] = Field(max_length=1000)
    query_provenance: dict[str, list[str]] = Field(default_factory=dict, max_length=1000)
    withdrawn_ids: list[str] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def unique(self):
        ids = {x.id for x in self.items}
        if len(ids) != len(self.items) or ids.intersection(self.withdrawn_ids):
            raise ValueError("batch has duplicate or conflicting item IDs")
        if any(i not in ids or len(queries)>12 or any(not q.strip() or len(q)>1200 or
                  any(ord(c)<32 for c in q) for q in queries) for i,queries in self.query_provenance.items()):
            raise ValueError("invalid query provenance")
        if any(not i or len(i) > 200 for i in self.withdrawn_ids):
            raise ValueError("invalid withdrawal ID")
        return self
