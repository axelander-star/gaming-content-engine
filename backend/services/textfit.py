"""Fit burned-in text into the 9:16 frame by measuring it in pixels.

Wrapping by character count let lines run off the frame: 32 characters of bold
DejaVu Sans at 65 px are about 1,300 px wide, the frame has 1,080. Here every line
is measured with the real font (Pillow), long words are hyphenated, and a text
that still does not fit gets a smaller font size.

libass scales a font so that ascender plus descender equal the font size; Pillow
uses the em size. For DejaVu Sans the libass glyphs are therefore about 14 %
smaller than measured here, which leaves a safety margin.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

FONT_FILES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
)
#: Average width of a bold DejaVu glyph per pixel of font size (fallback without the font).
_AVG_ADVANCE = 0.68


@lru_cache(maxsize=32)
def _font(size: int) -> ImageFont.FreeTypeFont | None:
    for path in FONT_FILES:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return None


def width(text: str, size: int) -> float:
    """Pixel width of ``text`` in bold DejaVu Sans at ``size``."""
    font = _font(size)
    if font is None:
        return len(text) * size * _AVG_ADVANCE
    return float(font.getlength(text))


def _split_word(word: str, size: int, max_px: float) -> list[str]:
    """Break a word that is wider than a line, with a hyphen at each break."""
    parts: list[str] = []
    rest = word
    while rest and width(rest, size) > max_px:
        cut = len(rest) - 1
        while cut > 1 and width(rest[:cut] + "-", size) > max_px:
            cut -= 1
        parts.append(rest[:cut] + "-")
        rest = rest[cut:]
    if rest:
        parts.append(rest)
    return parts


def wrap(text: str, size: int, max_px: float) -> list[str]:
    """Greedy wrap so that no line is wider than ``max_px``."""
    lines: list[str] = []
    line = ""
    for word in text.split():
        pieces = [word] if width(word, size) <= max_px else _split_word(word, size, max_px)
        for piece in pieces:
            candidate = f"{line} {piece}" if line else piece
            if width(candidate, size) <= max_px:
                line = candidate
            else:
                if line:
                    lines.append(line)
                line = piece
    if line:
        lines.append(line)
    return lines


def fit(
    text: str, size: int, min_size: int, max_px: float, max_lines: int
) -> tuple[int, list[str]]:
    """Largest size from ``size`` down to ``min_size`` at which ``text`` takes at most
    ``max_lines`` lines without breaking a word; at ``min_size`` the lines are
    returned as they come (long words hyphenated)."""
    current = size
    while True:
        lines = wrap(text, current, max_px)
        whole = all(width(word, current) <= max_px for word in text.split())
        if (len(lines) <= max_lines and whole) or current <= min_size:
            return current, lines
        current = max(min_size, round(current * 0.9))
