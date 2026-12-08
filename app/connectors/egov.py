from __future__ import annotations

import asyncio
import re
import httpx
from bs4 import BeautifulSoup

from app.models import RawDocument
from app.connectors.common import (
    clean_whitespace,
    extract_relevant_excerpt,
    html_to_clean_text,
    make_client,
)

BASE_URL = "https://www.e-gov.am"

SECTIONS = [
    ("/gov-decrees/", "Կառավարության որոշում"),
    ("/decrees/", "Վարչապետի որոշում"),
    ("/deputy-pm-decrees/", "Փոխվարչապետի որոշում"),
]


async def fetch_egov_document(
    client: httpx.AsyncClient, url: str, keywords: list[str]
) -> tuple[str, str, str]:
    """Fetch an e-gov.am item page and return (title, date, excerpt)."""
    try:
        r = await client.get(url, timeout=14.0)
        if r.status_code != 200:
            return "", "", ""
        soup = BeautifulSoup(r.text, "lxml")
        # Try main content block
        content_el = (
            soup.select_one("#content")
            or soup.select_one(".content")
            or soup.select_one("#main-content")
            or soup.body
        )
        title_el = (
            (content_el.find(["h1", "h2", "h3"]) if content_el else None)
            or soup.title
        )
        title = clean_whitespace(title_el.get_text(" ", strip=True)) if title_el else ""
        if content_el:
            for t in content_el(["script", "style", "nav"]):
                t.decompose()
            full_text = clean_whitespace(content_el.get_text(" ", strip=True))
        else:
            full_text = html_to_clean_text(r.text)

        date_m = re.search(r"\b(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})\b", full_text)
        date = date_m.group(1) if date_m else ""
        excerpt = extract_relevant_excerpt(full_text, keywords, max_chars=3200)
        return title, date, excerpt
    except Exception:
        return "", "", ""


async def search_egov_recent(
    armenian_query: str,
    alt_queries: list[str] | None = None,
    max_results: int = 4,
) -> list[RawDocument]:
    """Scan recent pages of e-gov.am decree sections for keyword matches.
    (Historical decrees across the whole e-gov.am archive are covered by Google Search Grounding.)
    """
    terms_raw = [armenian_query] + (alt_queries or [])
    keywords = list(
        dict.fromkeys(
            w.lower()
            for q in terms_raw
            for w in re.split(r"[\s,.;:()«»\"']+", q)
            if len(w) >= 3
        )
    )
    if not keywords:
        return []

    async with make_client(verify=True, timeout=16.0) as client:
        pages = await asyncio.gather(
            *[client.get(f"{BASE_URL}{path}", timeout=12.0) for path, _ in SECTIONS],
            return_exceptions=True,
        )

        candidates: list[tuple[int, str, str, str]] = []
        seen_urls: set[str] = set()

        for (path, label), resp in zip(SECTIONS, pages):
            if not isinstance(resp, httpx.Response) or resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "lxml")
            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if "/item/" not in href:
                    continue
                full_url = href if href.startswith("http") else f"{BASE_URL}{href}"
                if full_url in seen_urls:
                    continue
                title = clean_whitespace(a.get_text(" ", strip=True))
                if len(title) < 8:
                    continue
                low = title.lower()
                # Check stem prefix match (Armenian inflections share first 5-6 chars)
                score = 0
                for kw in keywords:
                    stem = kw[: min(len(kw), 6)] if len(kw) >= 5 else kw
                    if kw in low:
                        score += 3
                    elif len(stem) >= 4 and stem in low:
                        score += 2
                if score > 0:
                    seen_urls.add(full_url)
                    candidates.append((score, title, full_url, label))

        candidates.sort(key=lambda x: -x[0])
        top = candidates[:max_results]
        if not top:
            return []

        fetched = await asyncio.gather(
            *[fetch_egov_document(client, url, keywords) for _, _, url, _ in top],
            return_exceptions=True,
        )

        docs: list[RawDocument] = []
        for (_score, title, url, label), res in zip(top, fetched):
            f_title, f_date, f_text = res if isinstance(res, tuple) else ("", "", "")
            num_m = re.search(r"(?:N|№)\s*[\d\-Ա-Ֆա-ֆA-Za-z]+", title)
            docs.append(
                RawDocument(
                    source="e-gov.am",
                    title=title or f_title,
                    url=url,
                    date=f_date,
                    doc_number=num_m.group(0) if num_m else "",
                    meta=label,
                    snippet=(f_text or title)[:350],
                    content=f_text or title,
                    via="direct",
                )
            )
        return docs
