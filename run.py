from __future__ import annotations

import os
import socket
from pathlib import Path
from dotenv import load_dotenv
import uvicorn

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    lan_ip = get_lan_ip()
    print("=" * 62)
    print("  AM Legal Search запущен!")
    print(f"  На этом ПК:          http://localhost:{port}")
    print(f"  С телефона (Wi-Fi):  http://{lan_ip}:{port}")
    print("=" * 62)
    uvicorn.run("app.main:app", host=host, port=port, reload=False)
