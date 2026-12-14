"""Gemini Watermark Remover integration package for ViralOS Studio.

All configuration persistence, external API communication, Drive cover-image
watermark removal, backup/recovery, and Settings API routes live in this
dedicated package (`ViralOS/gem`).
"""
from ViralOS.gem.client import (
    MAX_IMAGE_BYTES,
    SUPPORTED_COVER_EXTENSIONS,
    SUPPORTED_MIME_TYPES,
    GemWatermarkClient,
    GemWatermarkClientError,
    detect_image_format,
    normalize_base_url,
)
from ViralOS.gem.processor import GemCoverProcessor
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
    "create_gem_blueprint",
    "detect_image_format",
    "mask_api_key",
    "normalize_base_url",
]
