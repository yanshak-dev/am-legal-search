from __future__ import annotations

import asyncio
import os
import time

from app.models import (
    ALL_SOURCES,
    RawDocument,
    SearchRequest,
    SearchResponse,
    SourceId,
    SourceStatus,
)
from app.connectors.arlis import search_arlis
from app.connectors.datalex import search_datalex
from app.connectors.egov import search_egov_recent
from app.connectors.cassation import search_cassation_direct
from app.gemini_service import (
    DEFAULT_MODEL,
    analyze_query,
    grounding_search_sites,
    normalize_model,
    summarize_documents,
)


async def run_search_pipeline(req: SearchRequest) -> SearchResponse:
    t0 = time.perf_counter()

    api_key = (req.gemini_api_key or os.getenv("GEMINI_API_KEY") or "").strip() or None
    model = normalize_model(req.gemini_model or os.getenv("GEMINI_MODEL") or DEFAULT_MODEL)
    selected_sources: list[SourceId] = list(dict.fromkeys(req.sources or ALL_SOURCES))

    # 1. Analyze query & produce Armenian legal search terms
    plan = await analyze_query(req.query, api_key=api_key, model=model)
    detected_lang = plan["detected_language"]
    hy_query = plan["armenian_query"]
    alt_queries = plan["alt_queries"]
    act_number = plan["act_number"]
    case_number = plan["case_number"]
    year = plan["year"]

    # 2. Fan out direct site connectors + Gemini Google Search Grounding in parallel
    tasks: dict[str, asyncio.Task] = {}

    if "arlis.am" in selected_sources:
        tasks["arlis.am"] = asyncio.create_task(
            search_arlis(
                armenian_query=hy_query,
                alt_queries=alt_queries,
                act_number=act_number,
                year=year,
                max_results=req.max_results_per_source,
            )
        )
    if "datalex.am" in selected_sources:
        tasks["datalex.am"] = asyncio.create_task(
            search_datalex(
                armenian_query=hy_query,
                alt_queries=alt_queries,
                case_number=case_number,
                max_results=req.max_results_per_source,
            )
        )
    if "e-gov.am" in selected_sources:
        tasks["e-gov.am"] = asyncio.create_task(
            search_egov_recent(
                armenian_query=hy_query,
                alt_queries=alt_queries,
                max_results=req.max_results_per_source,
            )
        )
    if "cassationcourt.am" in selected_sources:
        tasks["cassationcourt.am"] = asyncio.create_task(
            search_cassation_direct(
                armenian_query=hy_query,
                alt_queries=alt_queries,
                max_results=req.max_results_per_source,
            )
        )

    grounding_task: asyncio.Task | None = None
    if api_key and req.use_google_grounding and selected_sources:
        grounding_task = asyncio.create_task(
            grounding_search_sites(
                query=req.query,
                armenian_query=hy_query,
                target_sources=selected_sources,
                api_key=api_key,
                model=model,
                max_per_source=req.max_results_per_source,
            )
        )

    # Await all parallel tasks safely
    direct_results: dict[SourceId, list[RawDocument]] = {s: [] for s in ALL_SOURCES}
    direct_errors: dict[SourceId, str] = {}

    for src, task in tasks.items():
        try:
            direct_results[src] = await task
        except Exception as e:
            direct_errors[src] = str(e)[:140]

    grounding_docs: list[RawDocument] = []
    grounding_notes = ""
    if grounding_task is not None:
        try:
            grounding_docs, grounding_notes = await grounding_task
        except Exception:
            pass

    # 3. Merge & deduplicate documents per source (direct first, then grounding enrichment)
    merged_docs: list[RawDocument] = []
    seen_urls: set[str] = set()
    per_source_counts: dict[SourceId, int] = {s: 0 for s in ALL_SOURCES}

    def _add_doc(doc: RawDocument) -> None:
        norm_url = doc.url.rstrip("/").lower()
        if norm_url in seen_urls:
            return
        if per_source_counts[doc.source] >= req.max_results_per_source + 1:
            return
        seen_urls.add(norm_url)
        per_source_counts[doc.source] += 1
        merged_docs.append(doc)

    # Round-robin across sources so every portal gets fair representation
    for i in range(req.max_results_per_source):
        for src in selected_sources:
            lst = direct_results[src]
            if i < len(lst):
                _add_doc(lst[i])

    for gdoc in grounding_docs:
        if gdoc.source in selected_sources:
            _add_doc(gdoc)

    # 4. Summarize & translate into user's language with Gemini
    overview, summarized_docs = await summarize_documents(
        query=req.query,
        detected_language=detected_lang,
        raw_docs=merged_docs[:16],
        grounding_notes=grounding_notes,
        api_key=api_key,
        model=model,
    )

    # 5. Build source statuses from the ACTUAL returned documents so counts always match the UI
    shown_counts: dict[SourceId, int] = {s: 0 for s in ALL_SOURCES}
    for doc in summarized_docs:
        shown_counts[doc.source] = shown_counts.get(doc.source, 0) + 1

    statuses: list[SourceStatus] = []
    for src in ALL_SOURCES:
        if src not in selected_sources:
            statuses.append(SourceStatus(source=src, found=0, status="skipped"))
            continue
        cnt = shown_counts[src]
        if cnt > 0:
            statuses.append(SourceStatus(source=src, found=cnt, status="ok"))
        elif src in direct_errors:
            statuses.append(
                SourceStatus(
                    source=src,
                    found=0,
                    status="error",
                    note=direct_errors[src],
                )
            )
        else:
            note = (
                "Добавьте Gemini API ключ для глубокого архивного поиска"
                if not api_key and src in ("e-gov.am", "cassationcourt.am")
                else ""
            )
            statuses.append(SourceStatus(source=src, found=0, status="empty", note=note))

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return SearchResponse(
        query=req.query,
        detected_language=detected_lang,
        armenian_query=hy_query,
        overview=overview,
        documents=summarized_docs,
        source_statuses=statuses,
        ai_enabled=bool(api_key),
        model_used=model if api_key else "",
        elapsed_ms=elapsed_ms,
    )
