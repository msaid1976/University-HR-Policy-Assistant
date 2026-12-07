"""Stage 10: static checks on the UI assets and its settings (no browser, no network)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

STATIC = Path(__file__).resolve().parents[2] / "hr_assistant" / "api" / "static"
CSS = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
COLOURS = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6});", CSS))


def _luminance(colour: str) -> float:
    channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(first: str, second: str) -> float:
    high, low = sorted((_luminance(COLOURS[first]), _luminance(COLOURS[second])), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize(
    ("text", "background"),
    [
        ("text", "bg"),
        ("text", "surface"),
        ("muted", "bg"),
        ("muted", "surface"),
        ("link", "bg"),
        ("link", "surface"),
        ("on-primary", "primary"),
        ("on-primary", "primary-strong"),
        ("on-primary", "danger"),
        ("on-primary", "danger-strong"),
        ("danger", "bg"),
        ("ok-text", "ok-bg"),
        ("warn-text", "warn-bg"),
        ("warn-text", "surface"),
    ],
)
def test_text_colours_meet_wcag_aa(text, background):
    assert _contrast(text, background) >= 4.5


@pytest.mark.parametrize(
    ("edge", "background"),
    [("control-line", "bg"), ("control-line", "surface"), ("focus", "bg"), ("focus", "surface")],
)
def test_control_edges_and_focus_ring_meet_wcag_aa(edge, background):
    assert _contrast(edge, background) >= 3


@pytest.mark.parametrize("script", sorted((STATIC / "js").glob("*.js")), ids=lambda p: p.name)
def test_scripts_never_parse_text_as_html(script):
    source = script.read_text(encoding="utf-8")
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(", source)


@pytest.mark.parametrize("value", ["javascript:alert(1)", "/privacy", "ftp://x.example/p"])
def test_privacy_notice_url_must_be_http(make_settings, value):
    with pytest.raises(ValidationError):
        make_settings(privacy_notice_url=value)


def test_privacy_settings_are_trimmed_and_bounded(make_settings):
    settings = make_settings(privacy_notice_url=" https://x.example/p ", privacy_contact=" HR desk ")
    assert settings.privacy_notice_url == "https://x.example/p" and settings.privacy_contact == "HR desk"
    with pytest.raises(ValidationError):
        make_settings(privacy_contact="x" * 201)
