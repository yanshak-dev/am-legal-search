from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field

SourceId = Literal["arlis.am", "datalex.am", "e-gov.am", "cassationcourt.am"]

ALL_SOURCES: list[SourceId] = [
    "arlis.am",
    "datalex.am",
    "e-gov.am",
    "cassationcourt.am",
]


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=2, max_length=500)
    sources: list[SourceId] = Field(default_factory=lambda: list(ALL_SOURCES))
    max_results_per_source: int = Field(default=4, ge=1, le=8)
    use_google_grounding: bool = Field(default=True)
    gemini_api_key: str | None = Field(default=None)
    gemini_model: str | None = Field(default=None)


class RawDocument(BaseModel):
    source: SourceId
    title: str
    url: str
    date: str = ""
    doc_number: str = ""
    meta: str = ""
    snippet: str = ""
    content: str = ""
    via: str = "direct"  # "direct" or "grounding"


class SummarizedDocument(BaseModel):
    source: SourceId
    title: str
    original_title: str = ""
    url: str
    date: str = ""
    doc_number: str = ""
    meta: str = ""
    summary: str
    key_points: list[str] = Field(default_factory=list)
    relevance: Literal["high", "medium", "low"] = "medium"
    via: str = "direct"


class SourceStatus(BaseModel):
    source: SourceId
    found: int = 0
    status: Literal["ok", "empty", "error", "skipped"] = "ok"
    note: str = ""


class SearchResponse(BaseModel):
    query: str
    detected_language: str
    armenian_query: str
    overview: str
    documents: list[SummarizedDocument]
    source_statuses: list[SourceStatus]
    ai_enabled: bool = True
    model_used: str = ""
    elapsed_ms: int = 0
