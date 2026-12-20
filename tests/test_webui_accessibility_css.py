"""Static regression checks for accessible WebUI fallback styles."""
from pathlib import Path
import re


HTML_PATH = Path(__file__).resolve().parents[1] / "mohobot/web_panel/static/index.html"


def _rule(css: str, selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{([^{}]*)\}", css, re.S)
    assert match, f"missing CSS rule: {selector}"
    return match.group(1)


def test_forced_colors_keeps_primary_buttons_and_active_filter_visible():
    html = HTML_PATH.read_text(encoding="utf-8")
    css = html.split("<style>", 1)[1].split("</style>", 1)[0]
    match = re.search(r"@media\s*\(forced-colors:\s*active\)\s*\{(.*?)\n\}", css, re.S)
    assert match, "forced-colors fallback is required"
    forced_colors = match.group(1)

    primary = _rule(forced_colors, ".btn:not(.secondary):not(.danger)")
    assert "background: ButtonFace" in primary
    assert "color: ButtonText" in primary
    assert "border: 1px solid ButtonText" in primary

    primary_hover = _rule(forced_colors, ".btn:not(.secondary):not(.danger):hover")
    assert "background: Highlight" in primary_hover
    assert "color: HighlightText" in primary_hover
    assert "border-color: Highlight" in primary_hover

    active_filter = _rule(forced_colors, ".log-toolbar .filter-btn.active")
    assert "background: Highlight" in active_filter
    assert "color: HighlightText" in active_filter
    assert "border-color: Highlight" in active_filter


def test_login_title_does_not_clip_color_emoji_into_text_gradient():
    html = HTML_PATH.read_text(encoding="utf-8")
    css = html.split("<style>", 1)[1].split("</style>", 1)[0]
    login_heading = _rule(css, ".login-box h1")
    assert "color: var(--accent)" in login_heading
    assert "background-clip" not in login_heading
    assert "-webkit-text-fill-color: transparent" not in login_heading
