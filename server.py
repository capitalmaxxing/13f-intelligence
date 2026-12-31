#!/usr/bin/env python3
"""Local preview of the same verified static dashboard used by GitHub Pages."""
import os
from functools import partial
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    directory = Path(__file__).resolve().parent / "docs"
    print(f"13F Intelligence: http://localhost:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), partial(SimpleHTTPRequestHandler, directory=str(directory))).serve_forever()
