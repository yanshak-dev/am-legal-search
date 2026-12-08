from __future__ import annotations

import re
import httpx
from bs4 import BeautifulSoup

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "hy,ru;q=0.9,en;q=0.8",
}


def make_client(verify: bool = True, timeout: float = 20.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers=DEFAULT_HEADERS,
        verify=verify,
        timeout=httpx.Timeout(timeout, connect=10.0),
        follow_redirects=True,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    )


def clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def extract_relevant_excerpt(
    full_text: str,
    keywords: list[str],
    max_chars: int = 3500,
) -> str:
    """Extract the beginning + most keyword-dense passages from a long legal document."""
    text = clean_whitespace(full_text)
    if len(text) <= max_chars:
        return text

    # Keep the header / preamble (first ~800 chars)
    head = text[:800]
    rest = text[800:]

    kws = [k.lower() for k in keywords if len(k) >= 3]
    if not kws:
        return text[:max_chars]

    # Split rest into chunks of ~600 chars and score by keyword matches
    chunk_size = 600
    step = 450
    chunks: list[tuple[int, int, str]] = []
    for pos in range(0, len(rest), step):
        seg = rest[pos : pos + chunk_size]
        low = seg.lower()
        score = sum(low.count(kw) * (2 if len(kw) >= 6 else 1) for kw in kws)
        if score > 0:
            chunks.append((score, pos, seg))

    if not chunks:
        return text[:max_chars]

    # Pick top non-overlapping chunks in document order
    chunks.sort(key=lambda x: (-x[0], x[1]))
    chosen: list[tuple[int, str]] = []
    used_positions: list[int] = []
    budget = max_chars - len(head) - 60

    for _score, pos, seg in chunks:
        if any(abs(pos - up) < 400 for up in used_positions):
            continue
        if budget < 200:
            break
        piece = seg[:budget]
        chosen.append((pos, piece))
        used_positions.append(pos)
        budget -= len(piece) + 10

    chosen.sort(key=lambda x: x[0])
    return head + " [...] " + " [...] ".join(seg for _, seg in chosen)


def html_to_clean_text(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "nav", "header", "footer", "noscript", "iframe"]):
        tag.decompose()
    return clean_whitespace(soup.get_text(" ", strip=True))


async def resolve_redirect_url(client: httpx.AsyncClient, url: str) -> str:
    """Resolve Google grounding redirect URLs to their real destination URL."""
    if "vertexaisearch.cloud.google.com/grounding-api-redirect" not in url:
        return url
    try:
        r = await client.head(url, timeout=8.0, follow_redirects=True)
        final_url = str(r.url)
        if "vertexaisearch.cloud.google.com" not in final_url:
            return final_url
    except Exception:
        pass
    try:
        async with client.stream("GET", url, timeout=8.0, follow_redirects=True) as r:
            final_url = str(r.url)
            if "vertexaisearch.cloud.google.com" not in final_url:
                return final_url
    except Exception:
        pass
    return url
