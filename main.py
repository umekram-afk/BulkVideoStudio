"""Entry point: python main.py [--port 8765] [--no-browser]"""
import argparse
from app.server import serve

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Local Bulk Video Production Studio")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    open_browser = not a.no_browser
    while serve(a.port, open_browser):
        # A queued batch requested a controlled restart after a project finished.
        # Keep the existing browser tab; it reconnects to the same local URL.
        open_browser = False
