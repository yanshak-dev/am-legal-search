from __future__ import annotations

import json
import re
import time
import httpx

from app.models import RawDocument
from app.connectors.common import clean_whitespace, make_client

BASE_URL = "https://www.datalex.am"

# Simple in-memory cache for BARL.MODULE_PARAMS per app so searches are fast
_PARAMS_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_TTL_SEC = 1800.0


async def _get_grid_params(client: httpx.AsyncClient, app_name: str) -> dict:
    now = time.time()
    cached = _PARAMS_CACHE.get(app_name)
    if cached and (now - cached[0]) < _CACHE_TTL_SEC:
        return cached[1]

    r = await client.get(f"{BASE_URL}/?app={app_name}", timeout=20.0)
    if r.status_code != 200:
        return {}
    m = re.search(r"BARL\.MODULE_PARAMS\s*=\s*(\{.*?\});", r.text, re.S)
    if not m:
        return {}
    mod_params = json.loads(m.group(1))
    grid_params = mod_params.get("Common/ModGrid", {})
    if grid_params:
        _PARAMS_CACHE[app_name] = (now, grid_params)
    return grid_params


async def _query_datalex_app(
    client: httpx.AsyncClient,
    app_name: str,
    filter_data: dict,
    rows_limit: int,
) -> list[dict]:
    grid_params = await _get_grid_params(client, app_name)
    if not grid_params:
        return []

    post_data = {
        "_search": False,
        "nd": int(time.time() * 1000),
        "rows": rows_limit,
        "page": 1,
        "sidx": "",
        "sord": "desc",
    }
    payload = {
        "appName": app_name,
        "appPage": "default",
        "moduleID": "Common/ModGrid",
        "class": "",
        "function": "getGridDataList",
        "name": "Common/ModGrid",
        "type": "modules",
        "dataType": "json",
        "arg": json.dumps(
            [
                filter_data,
                post_data,
                grid_params.get("gridSearchDescription", ""),
                grid_params.get("sortByPrecedent", False),
            ],
            ensure_ascii=False,
        ),
        "module_params": json.dumps(grid_params, ensure_ascii=False),
    }

    r = await client.post(
        f"{BASE_URL}/json.php",
        data=payload,
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{BASE_URL}/?app={app_name}",
        },
        timeout=20.0,
    )
    if r.status_code != 200 or not r.text.strip():
        return []
    data = r.json()
    return (data.get("result") or {}).get("data") or []


def _row_to_doc(row: dict) -> RawDocument | None:
    ext_id = str(row.get("case_external_id") or row.get("_id") or "").strip()
    case_number = clean_whitespace(str(row.get("case_number") or ""))
    if not ext_id and not case_number:
        return None

    url = (
        f"{BASE_URL}/?app=AppCaseSearch&case_id={ext_id}"
        if ext_id
        else f"{BASE_URL}/?app=AppCaseSearch"
    )
    claimant = clean_whitespace(
        str(row.get("claimant_full_name") or row.get("claimant_name") or "")
    )
    respondent = clean_whitespace(
        str(row.get("respondant_full_name") or row.get("respondant_name") or "")
    )
    judge = clean_whitespace(str(row.get("judge_name") or ""))
    claim_text = clean_whitespace(str(row.get("claim") or ""))
    verdict_text = clean_whitespace(str(row.get("verdict") or ""))
    created = clean_whitespace(str(row.get("creation_datetime") or ""))[:10]
    is_prec = row.get("is_precident") == 1

    parties = " — ".join(p for p in [claimant, respondent] if p)
    title_parts = [f"Գործ {case_number}" if case_number else "Դատական գործ"]
    if parties:
        title_parts.append(parties[:120])
    title = " | ".join(title_parts)

    meta_parts = []
    if is_prec:
        meta_parts.append("Նախադեպային")
    if judge:
        meta_parts.append(f"Դատավոր՝ {judge}")
    if created:
        meta_parts.append(created)
    meta = " · ".join(meta_parts)

    content_parts = []
    if case_number:
        content_parts.append(f"Գործի համար՝ {case_number}")
    if claimant:
        content_parts.append(f"Հայցվոր՝ {claimant}")
    if respondent:
        content_parts.append(f"Պատասխանող՝ {respondent}")
    if judge:
        content_parts.append(f"Դատավոր՝ {judge}")
    if claim_text:
        content_parts.append(f"Հայցապահանջ՝ {claim_text[:2400]}")
    if verdict_text:
        content_parts.append(f"Դատական ակտ՝ {verdict_text[:1200]}")

    content = "\n".join(content_parts)
    return RawDocument(
        source="datalex.am",
        title=title,
        url=url,
        date=created,
        doc_number=case_number,
        meta=meta,
        snippet=claim_text[:350] or verdict_text[:350],
        content=content,
        via="direct",
    )


async def search_datalex(
    armenian_query: str,
    alt_queries: list[str] | None = None,
    case_number: str = "",
    max_results: int = 4,
) -> list[RawDocument]:
    # Datalex's SSL certificate chain often fails strict verification on Windows
    async with make_client(verify=False, timeout=22.0) as client:
        rows: list[dict] = []

        # 1. If a specific court case number was detected, search by case_number directly
        if case_number and "/" in case_number:
            rows = await _query_datalex_app(
                client, "AppCaseSearch", {"case_number": case_number}, max_results
            )

        # 2. Search in general civil/admin cases by claim text
        if len(rows) < max_results and armenian_query:
            claim_rows = await _query_datalex_app(
                client, "AppCaseSearch", {"claim": armenian_query}, max_results
            )
            seen = {str(r.get("case_external_id") or r.get("_id")) for r in rows}
            for r in claim_rows:
                rid = str(r.get("case_external_id") or r.get("_id"))
                if rid not in seen:
                    rows.append(r)
                    seen.add(rid)

        # 3. Try alternative concise Armenian keyword if few matches
        if len(rows) < 2 and alt_queries:
            for alt in alt_queries[:2]:
                extra = await _query_datalex_app(
                    client, "AppCaseSearch", {"claim": alt}, max_results
                )
                seen = {str(r.get("case_external_id") or r.get("_id")) for r in rows}
                for r in extra:
                    rid = str(r.get("case_external_id") or r.get("_id"))
                    if rid not in seen:
                        rows.append(r)
                        seen.add(rid)
                if len(rows) >= max_results:
                    break

        # 4. Fallback: try longest single legal term in claim
        if not rows:
            words = [w for w in re.split(r"[\s,.;:()«»\"']+", armenian_query) if len(w) >= 4]
            if words:
                longest = max(words, key=len)
                rows = await _query_datalex_app(
                    client, "AppCaseSearch", {"claim": longest}, max_results
                )

        docs: list[RawDocument] = []
        for row in rows[:max_results]:
            doc = _row_to_doc(row)
            if doc:
                docs.append(doc)
        return docs
