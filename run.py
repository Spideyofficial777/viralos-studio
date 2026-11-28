"""ViralOS Studio Pro v3 — Root Entry Point (bot-hosting.cloud, Render, Docker, Local)."""
import os
from dotenv import load_dotenv

load_dotenv()

from ViralOS.server.app import app  # noqa: E402, F401

if __name__ == "__main__":
    port = int(os.getenv("PORT", os.getenv("SERVER_PORT", "26175")))
    app.run(host="0.0.0.0", port=port, debug=False)
