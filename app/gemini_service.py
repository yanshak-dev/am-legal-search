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
    """Detect query language, identify primary Armenian governing laws/codes, and extract precise search terms."""
    local_lang = detect_language_local(query)
    year_m = re.search(r"\b(199\d|20[0-2]\d)\b", query)
    case_m = re.search(r"[\u0530-\u058FA-Za-z]{2,5}\d?/\d{2,6}/\d{2}/\d{2}", query)
    act_m = re.search(r"(?:N|№|ՀՕ-)\s*[\d\-Ա-Ֆա-ֆA-Za-z]+", query)

    fallback = {
        "detected_language": local_lang,
        "armenian_query": query,
        "primary_laws": [],
        "alt_queries": [],
        "topic_keywords": [w for w in re.split(r"[\s,.;:()«»\"']+", query) if len(w) >= 3],
        "act_number": act_m.group(0) if act_m else "",
        "case_number": case_m.group(0) if case_m else "",
        "year": year_m.group(1) if year_m else "",
    }
    if not api_key:
        return fallback

    prompt = f"""You are an expert Armenian legal research planner.
Analyze the user's legal query and return ONLY a JSON object with these exact fields:
- "detected_language": ISO 639-1 code of the user's query ("ru", "hy", or "en").
- "armenian_query": concise 2-5 word Armenian legal phrase capturing the exact topic (e.g. "աշխատանքային պայմանագրի լուծում", "հայցային վաղեմություն", "վարձակալության տույժ").
- "primary_laws": array of 1-2 exact official Armenian titles of the main Republic of Armenia Codes or Laws governing this topic on arlis.am (e.g. ["ՀՀ աշխատանքային օրենսգիրք"], ["ՀՀ քաղաքացիական օրենսգիրք"], ["ՀՀ հարկային օրենսգիրք"], ["ՀՀ վարչական դատավարության օրենսգիրք"]). Empty array [] if no specific code applies.
- "alt_queries": array of 2 precise Armenian legal search phrases (2-4 words each) useful for searching court decisions and government decrees on this topic.
- "topic_keywords": array of 3-6 specific Armenian topic words (excluding generic words like "օրենք", "որոշում", "մասին", "հայաստանի").
- "act_number": law/decree number if mentioned, else "".
- "case_number": Armenian court case number if mentioned, else "".
- "year": 4-digit year if mentioned, else "".

User query: {query}"""

    def _call(use_model: str) -> dict:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=use_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.1,
                response_mime_type="application/json",
            ),
        )
        return _parse_json_loose(resp.text or "")

    try:
        try:
            data = await asyncio.to_thread(_call, model)
        except Exception:
            data = await asyncio.to_thread(_call, DEFAULT_MODEL) if model != DEFAULT_MODEL else {}
        if not data:
            return fallback
        return {
            "detected_language": data.get("detected_language") or local_lang,
            "armenian_query": clean_whitespace(str(data.get("armenian_query") or query)),
            "primary_laws": [
                clean_whitespace(str(x))
                for x in (data.get("primary_laws") or [])
                if clean_whitespace(str(x))
            ][:2],
            "alt_queries": [
                clean_whitespace(str(q))
                for q in (data.get("alt_queries") or [])
                if clean_whitespace(str(q))
            ][:2],
            "topic_keywords": [
                clean_whitespace(str(w))
                for w in (data.get("topic_keywords") or [])
                if len(clean_whitespace(str(w))) >= 3
            ][:6] or fallback["topic_keywords"],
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
        return extract_relevant_excerpt(text, keywords, max_chars=3400)
    except Exception:
        return ""


async def _grounding_single_site(
    site: SourceId,
    query: str,
    armenian_query: str,
    primary_laws: list[str],
    api_key: str,
    model: str,
    max_results: int,
    keywords: list[str],
) -> tuple[list[RawDocument], str]:
    """Run a dedicated Gemini Google Search Grounding query for ONE specific Armenian portal."""
    hints = {
        "arlis.am": "official Armenian codes, laws, or normative legal acts (/hy/acts/ or DocumentView)",
        "datalex.am": "Armenian court cases or judicial decisions matching this exact legal issue",
        "e-gov.am": "Armenian Government or Prime Minister decrees (/gov-decrees/item/ or /decrees/item/) specifically regulating this topic",
        "cassationcourt.am": "Armenian Court of Cassation precedent decisions (/precedent/precedent-single-decision/ or /decisions/) specifically addressing this legal issue",
    }[site]

    laws_hint = f"\nLikely governing law(s): {', '.join(primary_laws)}" if primary_laws and site == "arlis.am" else ""
    prompt = f"""Search ONLY within site:{site} for {hints} that DIRECTLY address this exact topic:
Topic: {query}
Armenian search terms: {armenian_query}{laws_hint}

Run targeted Google searches using `site:{site}` with the Armenian legal terms.
Only cite specific document pages from {site} that are genuinely about this exact topic — skip homepages, generic category pages, and unrelated documents.
Briefly list the exact relevant documents found on {site} with their titles, numbers, dates, and key legal rules."""

    def _call(use_model: str):
        client = genai.Client(api_key=api_key)
        return client.models.generate_content(
            model=use_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.1,
                tools=[types.Tool(google_search=types.GoogleSearch())],
            ),
        )

    try:
        try:
            resp = await asyncio.to_thread(_call, model)
        except Exception:
            if model != DEFAULT_MODEL:
                resp = await asyncio.to_thread(_call, DEFAULT_MODEL)
            else:
                return [], ""
    except Exception:
        return [], ""

    note_text = clean_whitespace(resp.text or "")[:1200]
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
        return [], note_text

    async with make_client(verify=False, timeout=14.0) as client:
        resolved_urls = await asyncio.gather(
            *[resolve_redirect_url(client, uri) for uri, _ in raw_chunks[:10]],
            return_exceptions=True,
        )

        valid_items: list[tuple[str, str]] = []
        seen_urls: set[str] = set()

        for (orig_uri, chunk_title), resolved in zip(raw_chunks[:10], resolved_urls):
            final_url = resolved if isinstance(resolved, str) else orig_uri
            if _domain_to_source(final_url) != site:
                continue
            clean_url = final_url.split("#")[0]
            parsed = urlparse(clean_url)
            # Reject generic homepages or bare listing pages
            if parsed.path in (
                "", "/", "/hy", "/hy/", "/ru", "/ru/", "/en", "/en/",
                "/gov-decrees/", "/decrees/", "/decisions/",
            ) and not parsed.query:
                continue
            if clean_url.lower() in seen_urls:
                continue
            seen_urls.add(clean_url.lower())
            valid_items.append((clean_url, clean_whitespace(chunk_title)))
            if len(valid_items) >= max_results:
                break

        if not valid_items:
            return [], note_text

        async def _hydrate(url: str, fallback_title: str) -> RawDocument:
            title = fallback_title
            date = ""
            content = ""
            if site == "e-gov.am":
                ft, fd, fc = await fetch_egov_document(client, url, keywords)
                title = ft or title
                date = fd
                content = fc
            elif site == "cassationcourt.am":
                ft, fd, fc = await fetch_cassation_document(client, url, keywords)
                title = ft or title
                date = fd
                content = fc
            else:
                content = await _fetch_generic_page(client, url, keywords)
                if not title or title.lower() in (site, f"www.{site}"):
                    title = content[:110] if content else url

            return RawDocument(
                source=site,
                title=title or url,
                url=url,
                date=date,
                snippet=content[:350] if content else "",
                content=content,
                via="grounding",
            )

        docs = await asyncio.gather(
            *[_hydrate(url, title) for url, title in valid_items],
            return_exceptions=True,
        )
        return [d for d in docs if isinstance(d, RawDocument)], note_text


async def grounding_search_sites(
    query: str,
    armenian_query: str,
    primary_laws: list[str],
    topic_keywords: list[str],
    target_sources: list[SourceId],
    api_key: str,
    model: str = DEFAULT_MODEL,
    max_per_source: int = 4,
) -> tuple[list[RawDocument], str]:
    """Run dedicated per-site Google Search Grounding in parallel across all selected portals."""
    if not api_key or not target_sources:
        return [], ""

    results = await asyncio.gather(
        *[
            _grounding_single_site(
                site=src,
                query=query,
                armenian_query=armenian_query,
                primary_laws=primary_laws,
                api_key=api_key,
                model=model,
                max_results=max_per_source,
                keywords=topic_keywords,
            )
            for src in target_sources
        ],
        return_exceptions=True,
    )

    all_docs: list[RawDocument] = []
    notes: list[str] = []
    for src, res in zip(target_sources, results):
        if isinstance(res, tuple):
            docs, note = res
            all_docs.extend(docs)
            if note:
                notes.append(f"[{src}] {note}")

    return all_docs, "\n".join(notes)[:3500]


async def summarize_documents(
    query: str,
    detected_language: str,
    raw_docs: list[RawDocument],
    grounding_notes: str,
    api_key: str | None,
    model: str = DEFAULT_MODEL,
) -> tuple[str, list[SummarizedDocument]]:
    """Strictly filter off-topic links and summarize only genuinely relevant official documents."""
    lang_names = {
        "ru": "Russian (русский язык)",
        "hy": "Armenian (հայերեն)",
        "en": "English",
    }
    target_lang_label = lang_names.get(detected_language, "Russian (русский язык)")

    if not api_key:
        if detected_language == "hy":
            overview = (
                f"Գտնվել է {len(raw_docs)} փաստաթուղթ։ Ամփոփագիր, թարգմանություն և ճշգրիտ ֆիլտրում ստանալու համար "
                "կարգավորումներում ավելացրեք Gemini API բանալին։"
            )
        else:
            overview = (
                f"Найдено документов: {len(raw_docs)}. Чтобы получать умное ИИ-резюме, перевод с армянского "
                "и точную фильтрацию по теме, укажите ваш Gemini API ключ в настройках."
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
                "Նշված թեմայով ընտրված պաշտոնական կայքերում համապատասխան փաստաթղթեր չեն գտնվել։ Փորձեք վերաձևակերպել հարցումը։",
                [],
            )
        return (
            "По этой теме релевантные документы на выбранных порталах не найдены. Попробуйте уточнить или переформулировать запрос.",
            [],
        )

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

    prompt = f"""You are a strict, high-precision Armenian legal research assistant.
The user asked a legal question, and we retrieved candidate documents from official Armenian portals (arlis.am, datalex.am, e-gov.am, cassationcourt.am).

USER QUERY: {query}
REQUIRED OUTPUT LANGUAGE: {target_lang_label}

ADDITIONAL WEB GROUNDING CONTEXT:
{grounding_notes[:2500] if grounding_notes else "None"}

CANDIDATE OFFICIAL DOCUMENTS (JSON):
{json.dumps(doc_payload, ensure_ascii=False)}

TASK:
Evaluate EVERY candidate document for strict topical relevance to the USER QUERY and return ONLY valid JSON:
{{
  "overview": "A clear 2-4 sentence executive answer to the user's question in {target_lang_label}, based strictly on the RELEVANT retrieved documents.",
  "documents": [
    {{
      "id": 0,
      "relevance": "high" | "medium" | "low" | "irrelevant",
      "title": "Clear, readable document title in {target_lang_label}",
      "doc_number": "Document/act/case number if identifiable, else ''",
      "date": "Date if identifiable, else ''",
      "meta": "Short tag like 'Кодекс РА', 'Закон РА', 'Постановление Правительства', 'Судебное дело', 'Прецедент Кассационного суда' in {target_lang_label}",
      "summary": "2-4 crisp, factual sentences in {target_lang_label} explaining specifically what this document says about the user's topic.",
      "key_points": ["Up to 3 concise bullet points (articles, deadlines, rules, court holding) in {target_lang_label}"]
    }}
  ]
}}

STRICT RELEVANCE RULES (VERY IMPORTANT):
1. Write ALL output fields strictly in {target_lang_label}.
2. ONLY use "id" values from CANDIDATE OFFICIAL DOCUMENTS above. NEVER invent documents or URLs.
3. Mark a document as "irrelevant" if it is NOT actually about the user's topic! Examples of "irrelevant":
   - An unrelated law (e.g. Preschool Education, Libraries, Space Treaty, Extradition Treaty) that merely contains one generic word in passing.
   - An individual PM personnel appointment/dismissal/business-trip order for a random person when the user asks a general legal question.
   - A court case or criminal verdict about a completely different dispute/crime.
   - A generic homepage or news announcement without substantive legal rules on the topic.
4. KEEP every genuinely relevant ("high" or "medium") document across ALL portals (arlis.am, datalex.am, e-gov.am, cassationcourt.am) — do NOT drop a relevant datalex.am, e-gov.am, or cassationcourt.am document just because arlis.am already has matches!
5. Be honest: if only 2 or 3 documents are truly on topic, return only those as high/medium and mark the rest as "irrelevant". Quality and accuracy matter far more than quantity."""

    def _call(use_model: str) -> dict:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=use_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.15,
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
    high_med: list[SummarizedDocument] = []
    low_docs: list[SummarizedDocument] = []
    used_ids: set[int] = set()

    for item in parsed.get("documents") or []:
        try:
            idx = int(item.get("id"))
        except Exception:
            continue
        if idx < 0 or idx >= len(raw_docs) or idx in used_ids:
            continue
        used_ids.add(idx)

        rel = str(item.get("relevance") or "irrelevant").lower().strip()
        if rel == "irrelevant":
            continue
        if rel not in ("high", "medium", "low"):
            rel = "medium"

        orig = raw_docs[idx]
        doc = SummarizedDocument(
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
        if rel in ("high", "medium"):
            high_med.append(doc)
        else:
            low_docs.append(doc)

    # Keep all high & medium docs; only include low-relevance docs if very few strong hits exist
    summarized = list(high_med)
    if len(summarized) < 3 and low_docs:
        summarized.extend(low_docs[: max(0, 3 - len(summarized))])

    order_map = {"high": 0, "medium": 1, "low": 2}
    summarized.sort(key=lambda d: order_map.get(d.relevance, 1))

    if not overview:
        if summarized:
            overview = (
                f"Найдено релевантных документов по теме: {len(summarized)}."
                if detected_language != "hy"
                else f"Թեմային համապատասխան գտնվել է {len(summarized)} փաստաթուղթ։"
            )
        else:
            overview = (
                "Точных совпадений по вашему запросу на выбранных порталах не найдено. Попробуйте уточнить формулировку или ключевые юридические термины."
                if detected_language != "hy"
                else "Ձեր հարցմանը համապատասխան փաստաթղթեր չեն գտնվել։ Փորձեք վերաձևակերպել հարցումը։"
            )

    return overview, summarized
