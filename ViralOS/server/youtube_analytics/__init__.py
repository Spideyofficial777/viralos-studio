"""Self-contained YouTube Shorts Analytics package (separate from Instagram Analytics)."""
from ViralOS.server.youtube_analytics.service import YouTubeAnalyticsService
from ViralOS.server.youtube_analytics.routes import create_youtube_analytics_blueprint

__all__ = ["YouTubeAnalyticsService", "create_youtube_analytics_blueprint"]
