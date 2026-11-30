"""Reading order of a page from word positions (text layer and text recognition alike).

A text layer or a recognition result is a bag of words with coordinates. Reading it line by
line as the file delivers it fails on real reports: scan apps store the words in a mixed
order, and many reports print two tables side by side. Here the words are put into rows by
their vertical position, and a page with two record columns is read column by column.
"""

import re
import statistics
from dataclasses import dataclass

# A gap between two words of a row must be at least this wide (share of the page width)
# to count as a column gutter.
MIN_GUTTER_SHARE = 0.04
# The gutter of one page may move this much from row to row (share of the page width).
GUTTER_TOLERANCE_SHARE = 0.03
# A gutter is only accepted if this many rows agree on it.
MIN_GUTTER_ROWS = 3
MIN_ROW_SHARE = 0.25

_LETTERS_RE = re.compile(r"[^\W\d_]{2,}")


@dataclass(frozen=True)
class Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float

    @property
    def height(self) -> float:
        return max(self.bottom - self.top, 1.0)

    @property
    def center(self) -> float:
        return (self.top + self.bottom) / 2


def group_rows(words: list[Word]) -> list[list[Word]]:
    """Words with (nearly) the same vertical position form a row, rows go top to bottom."""
    rows: list[list[Word]] = []
    centers: list[float] = []
    heights: list[float] = []
    for word in sorted(words, key=lambda w: (w.center, w.x0)):
        if rows and abs(word.center - centers[-1]) <= 0.5 * min(word.height, heights[-1]):
            rows[-1].append(word)
            n = len(rows[-1])
            centers[-1] += (word.center - centers[-1]) / n
            heights[-1] += (word.height - heights[-1]) / n
        else:
            rows.append([word])
            centers.append(word.center)
            heights.append(word.height)
    return [sorted(row, key=lambda w: w.x0) for row in rows]


def _text(words: list[Word]) -> str:
    return " ".join(w.text for w in words)


def _looks_like_record(words: list[Word]) -> bool:
    """A record starts with a name (letters, no unit) and holds a number."""
    if not words:
        return False
    first = words[0].text
    if not _LETTERS_RE.match(first) or "/" in first or "%" in first:
        return False
    return any(ch.isdigit() for w in words for ch in w.text)


def _gaps(row: list[Word], minimum: float) -> list[tuple[int, float]]:
    """(index of the first word right of the gap, middle of the gap) for each wide gap."""
    return [
        (i, (row[i - 1].x1 + row[i].x0) / 2)
        for i in range(1, len(row))
        if row[i].x0 - row[i - 1].x1 >= minimum
    ]


def find_gutter(rows: list[list[Word]], page_width: float) -> float | None:
    """x position of the gap between two record columns, or None for a single column."""
    if page_width <= 0:
        return None
    minimum = MIN_GUTTER_SHARE * page_width
    tolerance = GUTTER_TOLERANCE_SHARE * page_width
    votes: list[tuple[float, int]] = []
    candidate_rows = 0
    for index, row in enumerate(rows):
        if len(row) < 4:
            continue
        if any(ch.isdigit() for w in row for ch in w.text):
            candidate_rows += 1
        for i, middle in _gaps(row, minimum):
            if not 0.25 * page_width <= middle <= 0.75 * page_width:
                continue
            if _looks_like_record(row[:i]) and _looks_like_record(row[i:]):
                votes.append((middle, index))
    best: list[float] = []
    best_rows = 0
    for middle, _ in votes:
        near = {idx for m, idx in votes if abs(m - middle) <= tolerance}
        if len(near) > len(best):
            best = [m for m, idx in votes if abs(m - middle) <= tolerance]
            best_rows = len(near)
    if not best:
        return None
    if best_rows < MIN_GUTTER_ROWS or best_rows < MIN_ROW_SHARE * candidate_rows:
        return None
    return float(statistics.median(best))


def build_lines(words: list[Word], page_width: float) -> list[str]:
    """Text lines of a page in reading order: rows top to bottom, a two-column band left
    column first, then the right one (so a wrapped name stays next to its continuation)."""
    rows = group_rows([w for w in words if w.text.strip()])
    gutter = find_gutter(rows, page_width)
    if gutter is None:
        return [_text(row) for row in rows]
    tolerance = GUTTER_TOLERANCE_SHARE * page_width
    lines: list[str] = []
    left: list[str] = []
    right: list[str] = []

    def flush() -> None:
        lines.extend(left)
        lines.extend(right)
        left.clear()
        right.clear()

    minimum = MIN_GUTTER_SHARE * page_width
    for row in rows:
        split = [i for i, m in _gaps(row, minimum) if abs(m - gutter) <= tolerance]
        if split:
            i = min(split, key=lambda k: abs((row[k - 1].x1 + row[k].x0) / 2 - gutter))
            left.append(_text(row[:i]))
            right.append(_text(row[i:]))
        elif all(w.x1 <= gutter + tolerance for w in row):
            left.append(_text(row))
        elif all(w.x0 >= gutter - tolerance for w in row):
            right.append(_text(row))
        else:
            # Runs across both columns (title, note): ends the band.
            flush()
            lines.append(_text(row))
    flush()
    return lines
