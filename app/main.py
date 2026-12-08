from __future__ import annotations

import io
import os
import socket
from pathlib import Path

import segno
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.models import ALL_SOURCES, SearchRequest, SearchResponse
from app.search_pipeline import run_search_pipeline
from app.gemini_service import DEFAULT_MODEL

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

load_dotenv(BASE_DIR / ".env")

app = FastAPI(
    title="AM Legal Search",
    description="Поиск и ИИ-резюме по правовым порталам Армении (arlis.am, datalex.am, e-gov.am, cassationcourt.am)",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _get_lan_ip() -> str:
    """Detect local Wi-Fi/LAN IPv4 address so users can open the app from their phone."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


@app.get("/api/health")
async def health():
    port = int(os.getenv("PORT", "8000"))
    lan_ip = _get_lan_ip()
    has_env_key = bool((os.getenv("GEMINI_API_KEY") or "").strip())
    return {
        "status": "ok",
        "sources": ALL_SOURCES,
        "has_server_api_key": has_env_key,
        "default_model": os.getenv("GEMINI_MODEL") or DEFAULT_MODEL,
        "lan_ip": lan_ip,
        "lan_url": f"http://{lan_ip}:{port}",
        "port": port,
    }


@app.get("/api/qr.svg")
async def qr_svg(url: str | None = Query(default=None, max_length=500)):
    port = int(os.getenv("PORT", "8000"))
    target = (url or "").strip() or f"http://{_get_lan_ip()}:{port}"
    qr = segno.make(target, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=6, border=2, dark="#162033", light="#ffffff")
    return Response(content=buf.getvalue(), media_type="image/svg+xml")


@app.post("/api/search", response_model=SearchResponse)
async def search(req: SearchRequest):
    query = req.query.strip()
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="Запрос слишком короткий.")
    return await run_search_pipeline(req)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/manifest.json")
async def manifest():
    return FileResponse(str(STATIC_DIR / "manifest.json"))
