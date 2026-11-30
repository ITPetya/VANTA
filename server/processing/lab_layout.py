"""Rebuild reading order from word positions (text layer or Tesseract boxes).

Lab reports are tables. Reading them line by line fails when a page has two tables side
by side, or when a scan app stores the text in a scrambled order. Words with coordinates
do not depend on the stored order: lines are rebuilt by position, and a page with two
columns is read column by column.
"""

from collections.abc import Callable
from dataclasses import dataclass
from statistics import median


@dataclass(frozen=True)
class Word:
    x0: float
    x1: float
    top: float
    bottom: float
    text: str

    @property
    def middle(self) -> float:
        return (self.top + self.bottom) / 2


# Words belong to one line if their vertical centres differ by less than this share of the
# typical word height.
LINE_TOLERANCE = 0.6
# A gap must be at least this wide (in word heights) to separate two columns.
MIN_COLUMN_GAP = 1.0
# The column boundary has to lie in the middle part of the page.
COLUMN_BAND = (0.25, 0.75)
# At least this many lines must contain a complete record in both columns.
MIN_TWO_COLUMN_LINES = 3


def group_lines(words: list[Word]) -> list[list[Word]]:
    """Words sorted into lines (top to bottom), each line from left to right."""
    words = [w for w in words if w.text.strip()]
    if not words:
        return []
    height = median(max(w.bottom - w.top, 1.0) for w in words)
    lines: list[list[Word]] = []
    centres: list[float] = []
    for word in sorted(words, key=lambda w: w.middle):
        if lines and abs(word.middle - centres[-1]) < LINE_TOLERANCE * height:
            lines[-1].append(word)
            centres[-1] = sum(w.middle for w in lines[-1]) / len(lines[-1])
        else:
            lines.append([word])
            centres.append(word.middle)
    return [sorted(line, key=lambda w: w.x0) for line in lines]


def line_text(line: list[Word]) -> str:
    return " ".join(w.text for w in line)


def _candidates(lines: list[list[Word]], width: float, height: float) -> list[float]:
    low, high = COLUMN_BAND[0] * width, COLUMN_BAND[1] * width
    found: dict[int, float] = {}
    for line in lines:
        for left, right in zip(line, line[1:], strict=False):
            gap = right.x0 - left.x1
            centre = (left.x1 + right.x0) / 2
            if gap >= MIN_COLUMN_GAP * height and low <= centre <= high:
                found[round(centre / max(width * 0.01, 1.0))] = centre
    return list(found.values())


def _split(line: list[Word], boundary: float) -> tuple[list[Word], list[Word]] | None:
    if any(w.x0 < boundary < w.x1 for w in line):
        return None
    return [w for w in line if w.x1 <= boundary], [w for w in line if w.x0 >= boundary]


def order_lines(lines: list[list[Word]], is_record: Callable[[str], bool]) -> list[str]:
    """Line texts in reading order; a two-column page is read left column, then right.

    ``is_record`` tells whether a text looks like "name, value, unit". A boundary only counts
    as column boundary if lines have a complete record on both sides, so the gaps between
    the columns of an ordinary table (name, value, unit, range) are never mistaken for it.
    """
    if not lines:
        return []
    plain = [line_text(line) for line in lines]
    words = [w for line in lines for w in line]
    width = max(w.x1 for w in words)
    height = median(max(w.bottom - w.top, 1.0) for w in words)

    best: tuple[int, float] | None = None
    for boundary in _candidates(lines, width, height):
        both = 0
        for line in lines:
            parts = _split(line, boundary)
            if parts and parts[0] and parts[1]:
                if is_record(line_text(parts[0])) and is_record(line_text(parts[1])):
                    both += 1
        if both >= MIN_TWO_COLUMN_LINES and (best is None or both > best[0]):
            best = (both, boundary)
    if best is None:
        return plain

    boundary = best[1]
    ordered: list[str] = []
    left_block: list[str] = []
    right_block: list[str] = []

    def flush() -> None:
        ordered.extend(left_block)
        ordered.extend(right_block)
        left_block.clear()
        right_block.clear()

    for line, text in zip(lines, plain, strict=True):
        parts = _split(line, boundary)
        if parts is None:
            # A line across the whole width (heading) ends the block above it.
            flush()
            ordered.append(text)
            continue
        if parts[0]:
            left_block.append(line_text(parts[0]))
        if parts[1]:
            right_block.append(line_text(parts[1]))
    flush()
    return ordered
