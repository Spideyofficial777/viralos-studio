"""Gemini Watermark Remover integration package for ViralOS Studio.

All configuration persistence, external API communication, zero-disk Drive
cover-image watermark removal, automatic storage cleanup, and Settings API
routes live in this dedicated package (`ViralOS/gem`).
"""
from ViralOS.gem.cleanup import StorageCleaner
from ViralOS.gem.client import (
    MAX_IMAGE_BYTES,
    SUPPORTED_COVER_EXTENSIONS,
    SUPPORTED_MIME_TYPES,
    GemWatermarkClient,
    GemWatermarkClientError,
    detect_image_format,
    normalize_base_url,
)
from ViralOS.gem.processor import GemCoverProcessor, is_supported_drive_image
from ViralOS.gem.routes import create_gem_blueprint
from ViralOS.gem.store import GemStore, mask_api_key

__all__ = [
    "GemCoverProcessor",
    "GemStore",
    "GemWatermarkClient",
    "GemWatermarkClientError",
    "MAX_IMAGE_BYTES",
    "SUPPORTED_COVER_EXTENSIONS",
    "SUPPORTED_MIME_TYPES",
    "StorageCleaner",
    "create_gem_blueprint",
    "detect_image_format",
    "is_supported_drive_image",
    "mask_api_key",
    "normalize_base_url",
]
