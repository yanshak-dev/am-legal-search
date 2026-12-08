from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
import httpx
from bs4 import BeautifulSoup

from app.models import RawDocument
from app.connectors.common import (
    clean_whitespace,
    extract_relevant_excerpt,
    html_to_clean_text,
    make_client,
)

BASE_URL = "https://www.arlis.am"

# Titles that are usually noise for general legal questions unless user asks for them
_NOISE_TITLE_MARKERS = (
    "վավերացնելու մասին",          # international treaty ratification
    "փոփոխություններ և լրացումներ կատարելու մասին",
    "փոփոխություն կատարելու մասին",
    "լրացում կատարելու մասին",
    "լրացումներ կատարելու մասին",
    "փոփոխություններ կատարելու մասին",
    "ազատելու մասին",               # individual dismissal/appointment order
    "նշանակելու մասին",             # individual appointment order
    "գործուղելու մասին",            # business trip order
    "պարգևատրելու մասին",           # award order
)


async def _fetch_act_content(
    client: httpx.AsyncClient, url: str, keywords: list[str]
) -> str:
    try:
        r = await client.get(url, timeout=15.0)
        if r.status_code != 200:
            return ""
        soup = BeautifulSoup(r.text, "lxml")
        body = (
            soup.select_one(".act-content")
            or soup.select_one(".act-body")
            or soup.select_one("#act_text")
            or soup.select_one("main")
            or soup.body
        )
        if body:
            for tag in body(["script", "style", "nav", "header", "footer"]):
                tag.decompose()
            text = clean_whitespace(body.get_text(" ", strip=True))
        else:
            text = html_to_clean_text(r.text)
        return extract_relevant_excerpt(text, keywords, max_chars=4000)
    except Exception:
        return ""


async def _query_arlis_once(
    client: httpx.AsyncClient,
    query_text: str,
    text_filter: str = "1",
    active_only: bool = True,
    act_number: str = "",
    year: str = "",
) -> list[dict]:
    payload: dict[str, str] = {}
    if query_text:
        payload["simple_text"] = query_text[:195]
    if text_filter:
        payload["text_filter"] = text_filter
    if active_only:
        payload["status"] = "1"
        payload["exclude_changing_acts"] = "1"
    if act_number:
        payload["number"] = act_number[:20]
    if year and len(year) == 4 and year.isdigit():
        payload["year"] = year

    if not payload.get("simple_text") and not payload.get("number"):
        return []

    encoded = urllib.parse.quote(json.dumps(payload, ensure_ascii=False))
    url = f"{BASE_URL}/hy/search/page/1?{encoded}&order_by="
    r = await client.get(
        url,
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json",
            "Referer": f"{BASE_URL}/hy/search",
        },
        timeout=18.0,
    )
    if r.status_code != 200:
        return []

    data = r.json()
    html = data.get("html") or ""
    if not html:
        return []

    soup = BeautifulSoup(html, "lxml")
    results: list[dict] = []
    seen_hrefs: set[str] = set()

    for link in soup.select('a[href*="/acts/"]'):
        href = link.get("href", "").strip()
        if not href or href in seen_hrefs or "/acts/links" in href:
            continue
        title = clean_whitespace(link.get_text(" ", strip=True))
        if len(title) < 5:
            continue
        seen_hrefs.add(href)

        full_url = href if href.startswith("http") else f"{BASE_URL}{href}"
        card = link.find_parent(["div", "li", "tr", "article"])
        card_text = clean_whitespace(card.get_text(" ", strip=True)) if card else ""
        date_m = re.search(r"\b(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})\b", card_text)
        num_m = re.search(r"(?:N|№|ՀՕ-)\s*[\w\-/]+", card_text)
        snippet = card_text.replace(title, "").strip()[:350]

        results.append(
            {
                "title": title,
                "url": full_url,
                "date": date_m.group(1) if date_m else "",
                "doc_number": num_m.group(0).strip() if num_m else "",
                "snippet": snippet,
            }
        )
    return results


def _is_noise_title(title: str, query_low: str) -> bool:
    tlow = title.lower()
    # Allow amendments/treaties if user explicitly asked for them
    if any(w in query_low for w in ("վավերաց", "միջազգային", "փոփոխ", "լրացում")):
        return False
    return any(marker in tlow for marker in _NOISE_TITLE_MARKERS)


async def search_arlis(
    armenian_query: str,
    primary_laws: list[str] | None = None,
    alt_queries: list[str] | None = None,
    topic_keywords: list[str] | None = None,
    act_number: str = "",
    year: str = "",
    max_results: int = 4,
) -> list[RawDocument]:
    keywords = topic_keywords or [
        w for w in re.split(r"[\s,.;:()«»\"']+", armenian_query) if len(w) >= 3
    ]
    query_low = armenian_query.lower()

    async with make_client(verify=True, timeout=20.0) as client:
        rows: list[dict] = []
        seen_urls: set[str] = set()
        seen_titles: set[str] = set()

        def _add_rows(candidates: list[dict], allow_noise: bool = False, limit: int = 10):
            added = 0
            for item in candidates:
                if added >= limit:
                    break
                if item["url"] in seen_urls:
                    continue
                norm_title = item["title"].lower().strip()
                if norm_title in seen_titles:
                    continue
                if not allow_noise and _is_noise_title(item["title"], query_low):
                    continue
                seen_urls.add(item["url"])
                seen_titles.add(norm_title)
                rows.append(item)
                added += 1

        # 1. If user specified an exact act number, query by number first
        if act_number:
            num_rows = await _query_arlis_once(
                client, "", text_filter="1", active_only=False, act_number=act_number, year=year
            )
            _add_rows(num_rows, allow_noise=True, limit=max_results)

        # 2. Search exact primary governing Codes/Laws identified by Gemini (by title, active only!)
        if primary_laws:
            law_results = await asyncio.gather(
                *[
                    _query_arlis_once(client, law_name, text_filter="1", active_only=True)
                    for law_name in primary_laws[:2]
                ],
                return_exceptions=True,
            )
            for res in law_results:
                if isinstance(res, list):
                    # Prefer exact Code/Law titles (shortest cleanest match first)
                    res_sorted = sorted(res, key=lambda x: len(x["title"]))
                    _add_rows(res_sorted, allow_noise=False, limit=2)

        # 3. Title search on the Armenian query (active laws)
        if len(rows) < max_results:
            title_rows = await _query_arlis_once(
                client, armenian_query, text_filter="1", active_only=True, year=year
            )
            _add_rows(title_rows, allow_noise=False, limit=max_results)

        # 4. Full-text search (title + text, active laws) — catches laws whose body covers the topic
        if len(rows) < max_results:
            ft_rows = await _query_arlis_once(
                client, armenian_query, text_filter="2", active_only=True, year=year
            )
            _add_rows(ft_rows, allow_noise=False, limit=max_results)

        # 5. Alternative precise Armenian phrase (title first, then full-text)
        if len(rows) < 2 and alt_queries:
            for alt in alt_queries[:2]:
                extra = await _query_arlis_once(
                    client, alt, text_filter="1", active_only=True
                )
                _add_rows(extra, allow_noise=False, limit=2)
                if len(rows) >= max_results:
                    break

        selected = rows[: max_results + 2]
        if not selected:
            return []

        contents = await asyncio.gather(
            *[_fetch_act_content(client, item["url"], keywords) for item in selected],
            return_exceptions=True,
        )

        docs: list[RawDocument] = []
        for item, content in zip(selected, contents):
            text_content = content if isinstance(content, str) else ""
            docs.append(
                RawDocument(
                    source="arlis.am",
                    title=item["title"],
                    url=item["url"],
                    date=item["date"],
                    doc_number=item["doc_number"],
                    meta=item["snippet"][:180],
                    snippet=item["snippet"],
                    content=text_content or item["snippet"],
                    via="direct",
                )
            )
        return docs[:max_results]
