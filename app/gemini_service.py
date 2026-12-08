from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlparse

from google import genai
from google.genai import types

from app.models import RawDocument, SourceId, SummarizedDocument
from app.connectors.common import (
    clean_whitespace,
    extract_relevant_excerpt,
    html_to_clean_text,
    make_client,
    resolve_redirect_url,
)
from app.connectors.cassation import fetch_cassation_document
from app.connectors.egov import fetch_egov_document

DEFAULT_MODEL = "gemini-3.5-flash-lite"

DEPRECATED_MODELS = {
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
}


def normalize_model(model: str | None) -> str:
    m = (model or "").strip()
    if m.startswith("models/"):
        m = m[len("models/") :]
    if not m or m in DEPRECATED_MODELS:
        return DEFAULT_MODEL
    return m


def detect_language_local(text: str) -> str:
    hy = len(re.findall(r"[\u0530-\u058F]", text))
    ru = len(re.findall(r"[\u0400-\u04FF]", text))
    if hy > ru and hy >= 2:
        return "hy"
    if ru >= 2:
        return "ru"
    return "en" if re.search(r"[A-Za-z]{2,}", text) else "ru"


def _domain_to_source(url: str) -> SourceId | None:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return None
    if host == "arlis.am" or host.endswith(".arlis.am"):
        return "arlis.am"
    if host == "datalex.am" or host.endswith(".datalex.am"):
        return "datalex.am"
    if host == "e-gov.am" or host.endswith(".e-gov.am"):
        return "e-gov.am"
    if host == "cassationcourt.am" or host.endswith(".cassationcourt.am"):
        return "cassationcourt.am"
    return None


def _parse_json_loose(text: str) -> dict:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        return json.loads(raw)
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
    return {}


async def analyze_query(
    query: str,
    api_key: str | None,
    model: str = DEFAULT_MODEL,
) -> dict:
    """Detect query language and produce optimal Armenian legal search keywords."""
    local_lang = detect_language_local(query)
    year_m = re.search(r"\b(199\d|20[0-2]\d)\b", query)
    case_m = re.search(r"[\u0530-\u058FA-Za-z]{2,5}\d?/\d{2,6}/\d{2}/\d{2}", query)
    act_m = re.search(r"(?:N|№|ՀՕ-)\s*[\d\-Ա-Ֆա-ֆA-Za-z]+", query)

    fallback = {
        "detected_language": local_lang,
        "armenian_query": query,
        "alt_queries": [],
        "act_number": act_m.group(0) if act_m else "",
        "case_number": case_m.group(0) if case_m else "",
        "year": year_m.group(1) if year_m else "",
    }
    if not api_key:
        return fallback

    prompt = f"""You are an Armenian legal search query planner.
Analyze the user's legal search query and return ONLY a JSON object with these fields:
- "detected_language": ISO 639-1 code of the user's query ("ru", "hy", or "en").
- "armenian_query": concise 1-4 word Armenian legal search phrase (exact Armenian statutory/judicial terminology, e.g. "աշխատանքային պայմանագրի լուծում" or "Հարկային օրենսգիրք ԱԱՀ") optimized for searching arlis.am and datalex.am.
- "alt_queries": array of 2 shorter/broader Armenian legal search phrases or synonyms (1-3 words each).
- "act_number": law/decree number if mentioned in the query, else "".
- "case_number": Armenian court case number if mentioned, else "".
- "year": 4-digit year if mentioned, else "".

User query: {query}"""

    def _call() -> dict:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.1,
                response_mime_type="application/json",
            ),
        )
        return _parse_json_loose(resp.text or "")

    try:
        data = await asyncio.to_thread(_call)
        if not data:
            return fallback
        return {
            "detected_language": data.get("detected_language") or local_lang,
            "armenian_query": clean_whitespace(str(data.get("armenian_query") or query)),
            "alt_queries": [
                clean_whitespace(str(q))
                for q in (data.get("alt_queries") or [])
                if clean_whitespace(str(q))
            ][:3],
            "act_number": clean_whitespace(str(data.get("act_number") or fallback["act_number"])),
            "case_number": clean_whitespace(str(data.get("case_number") or fallback["case_number"])),
            "year": clean_whitespace(str(data.get("year") or fallback["year"])),
        }
    except Exception:
        return fallback


async def _fetch_generic_page(client, url: str, keywords: list[str]) -> str:
    try:
        r = await client.get(url, timeout=12.0)
        if r.status_code != 200:
            return ""
        ct = (r.headers.get("content-type") or "").lower()
        if "pdf" in ct or "octet-stream" in ct:
            return ""
        text = html_to_clean_text(r.text)
        return extract_relevant_excerpt(text, keywords, max_chars=3200)
    except Exception:
        return ""


async def grounding_search_sites(
    query: str,
    armenian_query: str,
    target_sources: list[SourceId],
    api_key: str,
    model: str = DEFAULT_MODEL,
    max_per_source: int = 4,
) -> tuple[list[RawDocument], str]:
    """Use Gemini Google Search Grounding scoped to the selected Armenian legal portals."""
    if not api_key or not target_sources:
        return [], ""

    site_expr = " OR ".join(f"site:{s}" for s in target_sources)
    prompt = f"""Find official Armenian legal documents, laws, government decrees, or court decisions relevant to the topic below.
Search ONLY within these official websites: {site_expr}

User topic: {query}
Armenian legal keywords: {armenian_query}

Search across ALL requested websites ({', '.join(target_sources)}) using targeted site: queries in Armenian.
Return a brief structured factual summary of the specific official laws, decrees, and court decisions found on these sites, citing exact titles, document/case numbers, dates, and key legal provisions."""

    def _call():
        client = genai.Client(api_key=api_key)
        return client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.1,
                tools=[types.Tool(google_search=types.GoogleSearch())],
            ),
        )

    try:
        resp = await asyncio.to_thread(_call)
    except Exception:
        return [], ""

    grounding_notes = clean_whitespace(resp.text or "")[:3000]
    raw_chunks: list[tuple[str, str]] = []

    try:
        cand = (resp.candidates or [None])[0]
        gm = getattr(cand, "grounding_metadata", None) if cand else None
        chunks = getattr(gm, "grounding_chunks", None) or []
        for ch in chunks:
            web = getattr(ch, "web", None)
            if not web:
                continue
            uri = getattr(web, "uri", None) or ""
            title = getattr(web, "title", None) or ""
            if uri:
                raw_chunks.append((uri, title))
    except Exception:
        pass

    if not raw_chunks:
        return [], grounding_notes

    keywords = [w for w in re.split(r"[\s,.;:()«»\"']+", armenian_query) if len(w) >= 3]
    allowed = set(target_sources)

    async with make_client(verify=False, timeout=14.0) as client:
        resolved_urls = await asyncio.gather(
            *[resolve_redirect_url(client, uri) for uri, _ in raw_chunks[:18]],
            return_exceptions=True,
        )

        # Keep only resolved URLs belonging to requested target portals
        valid_items: list[tuple[SourceId, str, str]] = []
        seen_urls: set[str] = set()
        per_source_count: dict[SourceId, int] = {s: 0 for s in target_sources}

        for (orig_uri, chunk_title), resolved in zip(raw_chunks[:18], resolved_urls):
            final_url = resolved if isinstance(resolved, str) else orig_uri
            src = _domain_to_source(final_url)
            if not src or src not in allowed:
                continue
            # Normalize trailing fragments
            clean_url = final_url.split("#")[0]
            # Skip generic homepages without document paths
            parsed = urlparse(clean_url)
            if parsed.path in ("", "/", "/hy", "/hy/", "/ru", "/ru/", "/en", "/en/") and not parsed.query:
                continue
            if clean_url in seen_urls:
                continue
            if per_source_count[src] >= max_per_source:
                continue
            seen_urls.add(clean_url)
            per_source_count[src] += 1
            valid_items.append((src, clean_url, clean_whitespace(chunk_title)))

        if not valid_items:
            return [], grounding_notes

        async def _hydrate(src: SourceId, url: str, fallback_title: str) -> RawDocument:
            title = fallback_title
            date = ""
            content = ""
            if src == "e-gov.am":
                ft, fd, fc = await fetch_egov_document(client, url, keywords)
                title = ft or title
                date = fd
                content = fc
            elif src == "cassationcourt.am":
                ft, fd, fc = await fetch_cassation_document(client, url, keywords)
                title = ft or title
                date = fd
                content = fc
            else:
                content = await _fetch_generic_page(client, url, keywords)
                if not title or title.lower() in ("arlis.am", "datalex.am", "www.arlis.am"):
                    # Try grabbing first sentence as title hint
                    title = content[:110] if content else url

            return RawDocument(
                source=src,
                title=title or url,
                url=url,
                date=date,
                snippet=content[:350] if content else "",
                content=content,
                via="grounding",
            )

        docs = await asyncio.gather(
            *[_hydrate(src, url, title) for src, url, title in valid_items],
            return_exceptions=True,
        )
        return [d for d in docs if isinstance(d, RawDocument)], grounding_notes


async def summarize_documents(
    query: str,
    detected_language: str,
    raw_docs: list[RawDocument],
    grounding_notes: str,
    api_key: str | None,
    model: str = DEFAULT_MODEL,
) -> tuple[str, list[SummarizedDocument]]:
    """Use Gemini to rank, translate, and summarize found official documents in the user's language."""
    lang_names = {
        "ru": "Russian (русский язык)",
        "hy": "Armenian (հայերեն)",
        "en": "English",
    }
    target_lang_label = lang_names.get(detected_language, "Russian (русский язык)")

    # Fallback when no API key is configured
    if not api_key:
        if detected_language == "hy":
            overview = (
                f"Գտնվել է {len(raw_docs)} փաստաթուղթ։ Ամփոփագիր և թարգմանություն ստանալու համար "
                "կարգավորումներում ավելացրեք Gemini API բանալին։"
            )
        else:
            overview = (
                f"Найдено документов: {len(raw_docs)}. Чтобы получать умное ИИ-резюме "
                "и перевод с армянского, укажите ваш Gemini API ключ в настройках (значок шестерёнки)."
            )
        fallback_docs = [
            SummarizedDocument(
                source=d.source,
                title=d.title,
                original_title=d.title,
                url=d.url,
                date=d.date,
                doc_number=d.doc_number,
                meta=d.meta,
                summary=d.snippet or d.content[:280] or "Откройте документ по ссылке для просмотра полного текста.",
                key_points=[],
                relevance="medium",
                via=d.via,
            )
            for d in raw_docs
        ]
        return overview, fallback_docs

    if not raw_docs:
        if detected_language == "hy":
            return (
                "Նշված հարցմամբ պաշտոնական կայքերում փաստաթղթեր չեն գտնվել։ Փորձեք ավելի կարճ կամ ընդհանուր բանալի բառեր։",
                [],
            )
        return (
            "По этому запросу документы на выбранных порталах не найдены. Попробуйте сократить запрос или использовать более общие юридические термины.",
            [],
        )

    # Prepare compact, indexed payload so Gemini can only reference real documents
    doc_payload = []
    for idx, d in enumerate(raw_docs):
        doc_payload.append(
            {
                "id": idx,
                "source": d.source,
                "title": d.title[:300],
                "url": d.url,
                "date": d.date,
                "doc_number": d.doc_number,
                "meta": d.meta[:200],
                "text": (d.content or d.snippet)[:2400],
            }
        )

    prompt = f"""You are an expert Armenian legal research assistant.
The user asked a question and we retrieved real documents from official Armenian portals (arlis.am, datalex.am, e-gov.am, cassationcourt.am).

USER QUERY: {query}
REQUIRED OUTPUT LANGUAGE: {target_lang_label}

ADDITIONAL WEB GROUNDING CONTEXT (for background accuracy only):
{grounding_notes[:2000] if grounding_notes else "None"}

RETRIEVED OFFICIAL DOCUMENTS (JSON):
{json.dumps(doc_payload, ensure_ascii=False)}

TASK:
Return ONLY valid JSON with this exact schema:
{{
  "overview": "A concise 2-4 sentence executive answer to the user's question in {target_lang_label}, synthesizing the most relevant retrieved documents.",
  "documents": [
    {{
      "id": 0,
      "title": "Clear, readable document title in {target_lang_label}",
      "doc_number": "Document/act/case number if identifiable, else ''",
      "date": "Date if identifiable, else ''",
      "meta": "Short tag like 'Закон РА', 'Постановление Правительства', 'Гражданское дело', 'Прецедент Кассационного суда' in {target_lang_label}",
      "summary": "2-4 crisp, informative sentences in {target_lang_label} explaining what this specific document contains regarding the user's topic.",
      "key_points": ["Up to 3 concise bullet points (articles, deadlines, rules, court holding) in {target_lang_label}"],
      "relevance": "high" | "medium" | "low"
    }}
  ]
}}

STRICT RULES:
1. Write ALL output fields ("overview", "title", "meta", "summary", "key_points") strictly in {target_lang_label}.
2. ONLY use "id" values that exist in the RETRIEVED OFFICIAL DOCUMENTS list above. NEVER invent documents or URLs.
3. INCLUDE EVERY SINGLE document from RETRIEVED OFFICIAL DOCUMENTS in the "documents" array (all portals: arlis.am, datalex.am, e-gov.am, cassationcourt.am must be preserved — do NOT drop documents just because another portal already has matches). Instead, mark less directly relevant ones with "relevance": "low" and highly relevant ones with "high" or "medium".
4. Rank documents from most relevant to least relevant.
5. Be honest and accurate: if a document's text excerpt is brief, summarize only what is confirmed in the excerpt and grounding context without inventing article numbers."""

    def _call(use_model: str) -> dict:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=use_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.2,
                response_mime_type="application/json",
            ),
        )
        return _parse_json_loose(resp.text or "")

    try:
        try:
            parsed = await asyncio.to_thread(_call, model)
        except Exception as first_err:
            if model != DEFAULT_MODEL and (
                "no longer available" in str(first_err).lower()
                or "not_found" in str(first_err).lower()
                or "404" in str(first_err)
            ):
                parsed = await asyncio.to_thread(_call, DEFAULT_MODEL)
            else:
                raise
    except Exception as e:
        err_msg = str(e)
        overview = (
            f"Найдено документов: {len(raw_docs)}, но Gemini API вернул ошибку при формировании резюме: {err_msg[:220]}"
            if detected_language != "hy"
            else f"Գտնվել է {len(raw_docs)} փաստաթուղթ, սակայն Gemini API-ն վերադարձրել է սխալ՝ {err_msg[:220]}"
        )
        fallback_docs = [
            SummarizedDocument(
                source=d.source,
                title=d.title,
                original_title=d.title,
                url=d.url,
                date=d.date,
                doc_number=d.doc_number,
                meta=d.meta,
                summary=d.snippet or d.content[:280] or d.title,
                key_points=[],
                relevance="medium",
                via=d.via,
            )
            for d in raw_docs
        ]
        return overview, fallback_docs

    overview = clean_whitespace(str(parsed.get("overview") or ""))
    summarized: list[SummarizedDocument] = []
    used_ids: set[int] = set()

    for item in parsed.get("documents") or []:
        try:
            idx = int(item.get("id"))
        except Exception:
            continue
        if idx < 0 or idx >= len(raw_docs) or idx in used_ids:
            continue
        used_ids.add(idx)
        orig = raw_docs[idx]
        rel = item.get("relevance")
        if rel not in ("high", "medium", "low"):
            rel = "medium"
        summarized.append(
            SummarizedDocument(
                source=orig.source,
                title=clean_whitespace(str(item.get("title") or orig.title)),
                original_title=orig.title,
                url=orig.url,
                date=clean_whitespace(str(item.get("date") or orig.date)),
                doc_number=clean_whitespace(str(item.get("doc_number") or orig.doc_number)),
                meta=clean_whitespace(str(item.get("meta") or orig.meta)),
                summary=clean_whitespace(str(item.get("summary") or orig.snippet or orig.title)),
                key_points=[
                    clean_whitespace(str(kp))
                    for kp in (item.get("key_points") or [])
                    if clean_whitespace(str(kp))
                ][:4],
                relevance=rel,
                via=orig.via,
            )
        )

    # Ensure no retrieved document is silently dropped if Gemini omitted its id
    for idx, orig in enumerate(raw_docs):
        if idx in used_ids:
            continue
        summarized.append(
            SummarizedDocument(
                source=orig.source,
                title=orig.title,
                original_title=orig.title,
                url=orig.url,
                date=orig.date,
                doc_number=orig.doc_number,
                meta=orig.meta,
                summary=orig.snippet or (orig.content[:280] if orig.content else orig.title),
                key_points=[],
                relevance="low",
                via=orig.via,
            )
        )

    # Sort strictly high -> medium -> low while preserving relative order
    order_map = {"high": 0, "medium": 1, "low": 2}
    summarized.sort(key=lambda d: order_map.get(d.relevance, 1))

    if not overview:
        overview = (
            f"Найдено и обработано документов: {len(summarized)}."
            if detected_language != "hy"
            else f"Գտնվել և ամփոփվել է {len(summarized)} փաստաթուղթ։"
        )

    return overview, summarized
