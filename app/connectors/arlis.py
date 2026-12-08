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


async def _fetch_act_content(
    client: httpx.AsyncClient, url: str, keywords: list[str]
) -> str:
    try:
        r = await client.get(url, timeout=14.0)
        if r.status_code != 200:
            return ""
        soup = BeautifulSoup(r.text, "lxml")
        # ARLIS act body is typically inside main / article / .act-content / #act_body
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
        return extract_relevant_excerpt(text, keywords, max_chars=3600)
    except Exception:
        return ""


async def _query_arlis_once(
    client: httpx.AsyncClient,
    query_text: str,
    act_number: str = "",
    year: str = "",
) -> list[dict]:
    payload: dict[str, str] = {}
    if query_text:
        payload["simple_text"] = query_text[:195]
    if act_number:
        payload["number"] = act_number[:20]
    if year and len(year) == 4 and year.isdigit():
        payload["year"] = year

    if not payload:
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

    # Parse act cards/items returned in HTML fragment
    for link in soup.select('a[href*="/acts/"]'):
        href = link.get("href", "").strip()
        if not href or href in seen_hrefs or "/acts/links" in href:
            continue
        title = clean_whitespace(link.get_text(" ", strip=True))
        if len(title) < 5:
            continue
        seen_hrefs.add(href)

        full_url = href if href.startswith("http") else f"{BASE_URL}{href}"
        # Try to extract metadata from surrounding card/row
        card = link.find_parent(["div", "li", "tr", "article"])
        card_text = clean_whitespace(card.get_text(" ", strip=True)) if card else ""
        # Pull date / number hints from card_text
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


async def search_arlis(
    armenian_query: str,
    alt_queries: list[str] | None = None,
    act_number: str = "",
    year: str = "",
    max_results: int = 4,
) -> list[RawDocument]:
    keywords = [w for w in re.split(r"[\s,.;:()«»\"']+", armenian_query) if len(w) >= 3]

    async with make_client(verify=True, timeout=20.0) as client:
        rows = await _query_arlis_once(
            client, armenian_query, act_number=act_number, year=year
        )

        # Fallback: try shorter/alternative queries if initial query was too specific
        if len(rows) < 2 and alt_queries:
            for alt in alt_queries[:2]:
                extra = await _query_arlis_once(client, alt)
                existing_urls = {x["url"] for x in rows}
                for item in extra:
                    if item["url"] not in existing_urls:
                        rows.append(item)
                        existing_urls.add(item["url"])
                if len(rows) >= max_results:
                    break

        # Final fallback: try top 2 longest words from armenian_query
        if not rows and len(keywords) > 2:
            short_q = " ".join(sorted(keywords, key=len, reverse=True)[:2])
            rows = await _query_arlis_once(client, short_q)

        selected = rows[:max_results]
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
        return docs
