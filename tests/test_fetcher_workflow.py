"""Unit tests for ViralOS Raw Clip Fetcher creator list and GTA 6 -> Variety phase switch."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from ViralOS.server.fetcher.engine import (
    DEFAULT_CREATORS,
    IST,
    _expand_keywords,
    resolve_phase_keyword_filter,
)


def test_default_creators_includes_total_gaming_and_seven_creators():
    names = [c["name"] for c in DEFAULT_CREATORS]
    urls = {c["name"]: c["url"] for c in DEFAULT_CREATORS}
    assert len(DEFAULT_CREATORS) == 7
    assert "Total Gaming" in names
    assert urls["Total Gaming"] == "https://www.youtube.com/@TotalGaming093"
    assert all(c.get("enabled") is True for c in DEFAULT_CREATORS)


def test_resolve_phase_keyword_filter_auto_switches_after_dec_13_2026():
    before = datetime(2026, 12, 13, 23, 59, tzinfo=IST)
    after = datetime(2026, 12, 14, 0, 1, tzinfo=IST)

    assert resolve_phase_keyword_filter("auto", now=before) == "GTA 6"
    assert resolve_phase_keyword_filter("", now=before) == "GTA 6"
    assert resolve_phase_keyword_filter("auto", now=after) == ""
    assert resolve_phase_keyword_filter("all", now=before) == ""
    assert resolve_phase_keyword_filter("Minecraft", now=before) == "Minecraft"


def test_expand_keywords_handles_gta6_aliases():
    aliases = _expand_keywords("GTA 6")
    assert "gta 6" in aliases
    assert "gta vi" in aliases
    assert "gta6" in aliases
    assert _expand_keywords("") == []


def test_github_workflow_has_concurrency_and_auto_filter():
    wf = Path(".github/workflows/daily_raw_fetch.yml").read_text(encoding="utf-8")
    assert "concurrency:" in wf
    assert "timeout-minutes:" in wf
    assert "default: 'auto'" in wf
    assert 'pip install --upgrade "yt-dlp[default]"' in wf
