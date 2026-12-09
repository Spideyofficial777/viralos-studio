"""ViralOS Studio Pro v3 — Root Entry Point (bot-hosting.cloud, Render, Docker, Local)."""
from config import cfg
from ViralOS.server.app import app  # noqa: F401

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=cfg.PORT, debug=False)
