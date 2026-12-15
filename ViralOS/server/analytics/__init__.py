"""Self-contained ViralOS Analytics package."""
from ViralOS.server.analytics.service import AnalyticsService
from ViralOS.server.analytics.routes import create_analytics_blueprint

__all__ = ["AnalyticsService", "create_analytics_blueprint"]
