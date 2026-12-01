"""Entry point: python main.py [--port 8765] [--no-browser]"""
import argparse
import os
import sys
from app.server import serve

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Local Bulk Video Production Studio")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    open_browser = not a.no_browser

    while serve(a.port, open_browser):
        # Replace the Python process completely. Startup then runs the same
        # recovery path used after a manual restart, re-queuing any interrupted
        # 'processing' row before the next batch worker is started.
        args = [sys.executable, *sys.argv]
        if "--no-browser" not in args:
            args.append("--no-browser")
        os.execv(sys.executable, args)
