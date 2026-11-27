"""
ViralOS Studio — Standalone Runner & WSGI Entry Point
Usage:
  Local:       python run.py [--host 0.0.0.0] [--port 8000] [--debug]
  Production:  gunicorn --workers 1 --threads 4 --timeout 300 --bind 0.0.0.0:${PORT} run:app
"""
import argparse
import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from app import app  # noqa: E402,F401


def main():
    parser = argparse.ArgumentParser(description="Run ViralOS Studio (Flask + Tailwind Pro)")
    parser.add_argument("--host", default=os.getenv("HOST", "0.0.0.0"), help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "26175")), help="Bind port (default: 26175)")
    parser.add_argument("--debug", action="store_true", help="Enable Flask debug reloader")
    args = parser.parse_args()
    print(f"-> ViralOS Studio running on http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=args.debug)


if __name__ == "__main__":
    main()
