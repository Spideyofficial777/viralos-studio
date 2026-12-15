"""Modular Flask Blueprints for ViralOS Studio."""
from ViralOS.server.routes.admin import admin_bp
from ViralOS.server.routes.auth import auth_bp
from ViralOS.server.routes.drive import drive_bp
from ViralOS.server.routes.jobs import jobs_bp
from ViralOS.server.routes.pages import pages_bp
from ViralOS.server.routes.public import public_bp
from ViralOS.server.routes.settings import settings_bp

__all__ = [
    "admin_bp",
    "auth_bp",
    "drive_bp",
    "jobs_bp",
    "pages_bp",
    "public_bp",
    "settings_bp",
]
