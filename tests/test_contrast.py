import re
from pathlib import Path

TOKENS = Path(__file__).parent.parent / "divanarr" / "web" / "static" / "css" / "tokens.css"

PAIRS = [
    ("text", "bg"),
    ("text", "surface"),
    ("text", "surface-2"),
    ("text-muted", "bg"),
    ("text-muted", "surface"),
    ("text-muted", "surface-2"),
    ("accent-text", "accent"),
    ("danger", "surface"),
    ("danger", "surface-2"),
    ("accent", "surface"),
    ("ok", "surface"),
    ("ok", "surface-2"),
    ("warn", "surface"),
    ("warn", "surface-2"),
    ("rate", "surface"),
    ("rate", "surface-2"),
    ("accent", "bg"),
    ("accent", "surface-2"),
    ("danger-text", "danger"),
    ("text", "badge-jellyfin"),
    ("text", "badge-plex"),
    ("text", "badge-tracearr"),
    ("logo", "bg"),
]


def _theme_tokens(css: str, theme: str) -> dict[str, str]:
    block = re.search(r":root\[data-theme=" + theme + r"\]\s*\{(.*?)\}", css, re.S)
    assert block, f"no :root[data-theme={theme}] block"
    return dict(re.findall(r"--([a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\s*;", block.group(1)))


def _system_tokens(css: str, scheme: str) -> dict[str, str]:
    block = re.search(
        r"@media\s*\(prefers-color-scheme:\s*" + scheme + r"\)\s*\{\s*"
        r":root\[data-theme=system\]\s*\{(.*?)\}",
        css,
        re.S,
    )
    assert block, f"no system fallback block for {scheme}"
    return dict(re.findall(r"--([a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\s*;", block.group(1)))


def _luminance(hex_color: str) -> float:
    channels = [int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    r, g, b = linear
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: str, b: str) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def test_luminance_formula_reference_values() -> None:
    assert round(_contrast("#000000", "#ffffff"), 2) == 21.0
    assert round(_contrast("#777777", "#ffffff"), 2) == 4.48


def test_token_pairs_meet_wcag_aa() -> None:
    css = TOKENS.read_text()
    failures = []
    for theme in ("light", "dark"):
        tokens = _theme_tokens(css, theme)
        for fg, bg in PAIRS:
            ratio = _contrast(tokens[fg], tokens[bg])
            if ratio < 4.5:
                failures.append(f"{theme}: {fg}/{bg} = {ratio:.2f}")
    assert not failures, failures


def test_system_theme_fallback_matches_explicit_themes() -> None:
    css = TOKENS.read_text()
    for theme in ("light", "dark"):
        explicit = _theme_tokens(css, theme)
        assert len(explicit) == 17
        assert _system_tokens(css, theme) == explicit
