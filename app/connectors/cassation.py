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

BASE_URL = "https://www.cassationcourt.am"


async def fetch_cassation_document(
    client: httpx.AsyncClient, url: str, keywords: list[str]
) -> tuple[str, str, str]:
    """Fetch a cassationcourt.am decision page (or API JSON) and return (title, date, excerpt)."""
    try:
        # Check if URL matches /precedent/precedent-single-decision/{chamber}/{id}
        m = re.search(r"/precedent/precedent-single-decision/([^/]+)/(\d+)", url)
        if m:
            chamber, doc_id = m.group(1), m.group(2)
            r_api = await client.get(
                f"{BASE_URL}/api/precedent-single-decision/{chamber}/{doc_id}",
                timeout=14.0,
            )
            if r_api.status_code == 200:
                try:
                    j = r_api.json()
                    html_body = j.get("content") or ""
                    if html_body:
                        text = html_to_clean_text(html_body)
                        date_m = re.search(r"\b(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})\b", text)
                        return (
                            clean_whitespace(j.get("title") or ""),
                            date_m.group(1) if date_m else "",
                            extract_relevant_excerpt(text, keywords, max_chars=3600),
                        )
                except Exception:
                    pass

        r = await client.get(url, timeout=14.0)
        if r.status_code != 200:
            return "", "", ""
        soup = BeautifulSoup(r.text, "lxml")
        title = clean_whitespace(soup.title.get_text(strip=True)) if soup.title else ""
        main = (
            soup.select_one(".moreDecision")
            or soup.select_one("main")
            or soup.body
        )
        if main:
            for t in main(["script", "style", "nav", "header", "footer"]):
                t.decompose()
            full_text = clean_whitespace(main.get_text(" ", strip=True))
        else:
            full_text = html_to_clean_text(r.text)
        date_m = re.search(r"\b(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})\b", full_text)
        return (
            title,
            date_m.group(1) if date_m else "",
            extract_relevant_excerpt(full_text, keywords, max_chars=3600),
        )
    except Exception:
        return "", "", ""


async def search_cassation_direct(
    armenian_query: str,
    alt_queries: list[str] | None = None,
    max_results: int = 4,
) -> list[RawDocument]:
    """Search cassationcourt.am site search & recent precedent decisions directly.
    (Deep precedent full-text search across all chambers is also enhanced by Google Search Grounding.)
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

    async with make_client(verify=True, timeout=18.0) as client:
        docs: list[RawDocument] = []
        seen_urls: set[str] = set()

        # 1. Try cassationcourt.am site-wide search with CSRF token
        try:
            r0 = await client.get(f"{BASE_URL}/", timeout=14.0)
            if r0.status_code == 200:
                soup0 = BeautifulSoup(r0.text, "lxml")
                tok_el = soup0.find("input", {"name": "search[_token]"})
                token = tok_el["value"] if tok_el else ""

                # Try query and shortest key phrase
                try_terms = [armenian_query]
                if keywords:
                    try_terms.append(max(keywords, key=len))
                for q_term in dict.fromkeys(t for t in try_terms if len(t) >= 3):
                    r1 = await client.get(
                        f"{BASE_URL}/search-result",
                        params={"search[search]": q_term, "search[_token]": token},
                        timeout=14.0,
                    )
                    if r1.status_code != 200:
                        continue
                    soup1 = BeautifulSoup(r1.text, "lxml")
                    for tag in soup1(["header", "footer", "nav"]):
                        tag.decompose()
                    for a in soup1.find_all("a", href=True):
                        href = a["href"].strip()
                        if not any(
                            k in href
                            for k in [
                                "precedent-single-decision",
                                "/decisions/",
                                "/news/",
                                ".pdf",
                            ]
                        ):
                            continue
                        if href in ("/decisions/", "/news/"):
                            continue
                        full_url = href if href.startswith("http") else f"{BASE_URL}{href}"
                        if full_url in seen_urls:
                            continue
                        title = clean_whitespace(a.get_text(" ", strip=True))
                        if len(title) < 5:
                            continue
                        seen_urls.add(full_url)
                        docs.append(
                            RawDocument(
                                source="cassationcourt.am",
                                title=title,
                                url=full_url,
                                via="direct",
                            )
                        )
                        if len(docs) >= max_results:
                            break
                    if docs:
                        break

                # 2. Check latest precedent decisions on homepage for keyword relevance
                if len(docs) < max_results:
                    p_links = []
                    for a in soup0.find_all("a", href=True):
                        href = a["href"].strip()
                        if "precedent-single-decision" in href:
                            full_url = href if href.startswith("http") else f"{BASE_URL}{href}"
                            if full_url not in seen_urls:
                                seen_urls.add(full_url)
                                p_links.append((full_url, clean_whitespace(a.get_text(" ", strip=True))))

                    # Fetch up to 6 recent precedent decisions and keep matching ones
                    fetched_recent = await asyncio.gather(
                        *[fetch_cassation_document(client, u, keywords) for u, _ in p_links[:6]],
                        return_exceptions=True,
                    )
                    for (u, link_title), res in zip(p_links[:6], fetched_recent):
                        if not isinstance(res, tuple):
                            continue
                        ftitle, fdate, ftext = res
                        low = (ftitle + " " + ftext).lower()
                        hits = sum(1 for kw in keywords if (kw[:5] if len(kw) >= 5 else kw) in low)
                        if hits > 0:
                            docs.append(
                                RawDocument(
                                    source="cassationcourt.am",
                                    title=ftitle or link_title or "Վճռաբեկ դատարանի որոշում",
                                    url=u,
                                    date=fdate,
                                    meta="Վճռաբեկ դատարանի նախադեպային որոշում",
                                    snippet=ftext[:350],
                                    content=ftext,
                                    via="direct",
                                )
                            )
                            if len(docs) >= max_results:
                                break
        except Exception:
            pass

        # Enrich any docs that don't yet have content
        to_fetch = [d for d in docs if not d.content and not d.url.lower().endswith(".pdf")]
        if to_fetch:
            fetched = await asyncio.gather(
                *[fetch_cassation_document(client, d.url, keywords) for d in to_fetch],
                return_exceptions=True,
            )
            for doc, res in zip(to_fetch, fetched):
                if isinstance(res, tuple):
                    ftitle, fdate, ftext = res
                    if ftitle and len(ftitle) > len(doc.title):
                        doc.title = ftitle
                    if fdate:
                        doc.date = fdate
                    if ftext:
                        doc.content = ftext
                        doc.snippet = ftext[:350]

        return docs[:max_results]
