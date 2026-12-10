"""Finds digital PDF pages that hold a table, so the OCR model reads them instead of the PDF's own text.

The PDF's text is exact, but its order often is not: generated statements write a table column by
column, empty cells leave no trace, wrapped cells merge rows. The OCR model sees the page as printed and
keeps rows and columns. So a page with a table is read by the model, and its own text is the fallback.

Two signals, both strict (a page must clearly hold a table), both computed from data that is cheap to get:

1. Ruled table: 3+ horizontal rules of the same width (borders, cell boxes, striped row bands,
   top / middle / bottom rules), with at least 2 rows of text between them that have 2+ cells
   (or vertical rules splitting them into columns).
2. Borderless table: 3+ rows of text in a row, each with 3+ cells separated by wide gaps, whose cells
   line up in 3+ columns (left, right or centre edges) over at least 75% of those rows, with short
   cells (not prose).
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import median

import pymupdf

_MAX_PATHS = 8000  # pages with more vector paths than this are drawings / maps: rule search skipped

# ruled tables
_RULE_MIN_LEN = 30.0  # pt
_RULE_MIN_COUNT = 3
_RULE_EDGE_TOL = 6.0  # rules of "the same width": left and right ends within this
_RULE_MIN_GAP = 4.0  # rules closer than this are one rule (double borders)
_RULED_MIN_ROWS = 2  # rows of text inside the rules

# borderless tables
_MIN_ROWS = 3
_MIN_COLS = 3
_ALIGN_TOL = 3.0  # pt
_COL_SHARE = 0.75
_MAX_CELL_CHARS = 40  # median cell length; longer = prose in columns, not a table
_CELL_GAP = 0.7  # gap wider than this x the text height starts a new cell (a word space is ~0.2)


@dataclass
class Cell:
    x0: float
    x1: float
    y0: float
    y1: float
    text: str


def _rows(words: list[tuple]) -> list[list[Cell]]:
    """Words -> visual rows (same height on the page, whatever order the PDF stored them in) -> cells."""
    ws = sorted((w for w in words if str(w[4]).strip()), key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    rows: list[list[tuple]] = []
    cy = ch = 0.0
    for w in ws:
        c, h = (w[1] + w[3]) / 2, max(w[3] - w[1], 1.0)
        if rows and abs(c - cy) <= 0.5 * min(h, ch):
            rows[-1].append(w)
            n = len(rows[-1])
            cy += (c - cy) / n
            ch += (h - ch) / n
        else:
            rows.append([w])
            cy, ch = c, h
    out: list[list[Cell]] = []
    for r in rows:
        r.sort(key=lambda w: w[0])
        h = median(w[3] - w[1] for w in r) or 1.0
        cells: list[Cell] = []
        for w in r:
            x0, y0, x1, y1, t = float(w[0]), float(w[1]), float(w[2]), float(w[3]), str(w[4])
            if cells and x0 - cells[-1].x1 <= _CELL_GAP * h:
                c = cells[-1]
                c.x1, c.y0, c.y1, c.text = max(c.x1, x1), min(c.y0, y0), max(c.y1, y1), c.text + " " + t
            else:
                cells.append(Cell(x0, x1, y0, y1, t))
        out.append(cells)
    return out


# ---------------------------------------------------------------------- 1. ruled tables


def _rules(page: pymupdf.Page) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    """Horizontal (y, x0, x1) and vertical (x, y0, y1) rules: drawn lines, thin rectangles, rectangle edges."""
    try:
        paths = page.get_cdrawings()
    except Exception:  # noqa: BLE001
        return [], []
    if len(paths) > _MAX_PATHS:
        return [], []
    page_area = abs(page.rect) or 1.0
    hs: list[tuple[float, float, float]] = []
    vs: list[tuple[float, float, float]] = []

    def rect(x0, y0, x1, y1):
        x0, x1 = min(x0, x1), max(x0, x1)
        y0, y1 = min(y0, y1), max(y0, y1)
        w, h = x1 - x0, y1 - y0
        if h <= 2.5 and w >= 8:
            hs.append(((y0 + y1) / 2, x0, x1))
        elif w <= 2.5 and h >= 6:
            vs.append(((x0 + x1) / 2, y0, y1))
        elif w >= 8 and h >= 4 and w * h < 0.9 * page_area:  # a box (cell, band): its four edges
            hs.extend([(y0, x0, x1), (y1, x0, x1)])
            vs.extend([(x0, y0, y1), (x1, y0, y1)])

    for p in paths:
        for it in p.get("items", ()):
            kind = it[0]
            try:
                if kind == "l":
                    (ax, ay), (bx, by) = it[1], it[2]
                    if abs(ay - by) <= 1.0 and abs(ax - bx) >= 8:
                        hs.append(((ay + by) / 2, min(ax, bx), max(ax, bx)))
                    elif abs(ax - bx) <= 1.0 and abs(ay - by) >= 6:
                        vs.append(((ax + bx) / 2, min(ay, by), max(ay, by)))
                elif kind == "re":
                    rect(*tuple(it[1])[:4])
                elif kind == "qu":
                    q = pymupdf.Quad(it[1])
                    if q.is_rectangular:
                        r = q.rect
                        rect(r.x0, r.y0, r.x1, r.y1)
            except (TypeError, ValueError, IndexError):
                continue
    return hs, vs


def _merge_h(hs: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
    """Joins rule pieces on one line (cell borders drawn cell by cell) into full rules."""
    out: list[list[float]] = []
    for y, x0, x1 in sorted(hs, key=lambda h: (round(h[0]), h[1])):
        if out and abs(out[-1][0] - y) <= 1.0 and x0 <= out[-1][2] + 3.0:
            out[-1][2] = max(out[-1][2], x1)
        else:
            out.append([y, x0, x1])
    return [(y, a, b) for y, a, b in out if b - a >= _RULE_MIN_LEN]


def ruled_table(page: pymupdf.Page, rows: list[list[Cell]]) -> str | None:
    hs, vs = _rules(page)
    if len(hs) < _RULE_MIN_COUNT:
        return None
    rules = _merge_h(hs)
    # groups of rules with the same left and right ends
    groups: list[list[tuple[float, float, float]]] = []
    for r in sorted(rules, key=lambda r: (r[1], r[2])):
        for g in groups:
            if abs(g[0][1] - r[1]) <= _RULE_EDGE_TOL and abs(g[0][2] - r[2]) <= _RULE_EDGE_TOL:
                g.append(r)
                break
        else:
            groups.append([r])
    best = None
    for g in groups:
        ys: list[float] = []
        for y in sorted(r[0] for r in g):
            if not ys or y - ys[-1] >= _RULE_MIN_GAP:
                ys.append(y)
        if len(ys) < _RULE_MIN_COUNT:
            continue
        x0, x1 = min(r[1] for r in g) - 2, max(r[2] for r in g) + 2
        y0, y1 = ys[0], ys[-1]
        # vertical rules splitting the region into columns
        cols = sorted({round(v[0]) for v in vs
                       if x0 <= v[0] <= x1 and min(v[2], y1) - max(v[1], y0) >= 0.5 * (y1 - y0)})
        inner = [c for c in cols if x0 + 4 < c < x1 - 4]
        # text rows inside the rules, cut into cells by the gaps and by the vertical rules
        n_rows = n_multi = 0
        for r in rows:
            cells = [c for c in r if y0 - 1 <= (c.y0 + c.y1) / 2 <= y1 + 1 and c.x0 >= x0 - 2 and c.x1 <= x1 + 2]
            if not cells:
                continue
            n_rows += 1
            split = len(cells)
            if inner:
                split = max(split, len({sum(1 for v in inner if v < (c.x0 + c.x1) / 2) for c in cells}))
            if split >= 2:
                n_multi += 1
        if n_multi >= _RULED_MIN_ROWS and n_rows >= 2:
            found = (len(ys), n_rows, len(inner) + 1 if inner else 0)
            if best is None or found[1] > best[1]:
                best = found
    if best is None:
        return None
    n_rules, n_rows, n_cols = best
    return f"ruled table, {n_rows} rows" + (f", {n_cols} columns" if n_cols >= 2 else "")


# ---------------------------------------------------------------------- 2. borderless tables


def _columns(run: list[list[Cell]]) -> int:
    """Columns whose cells line up (left, right or centre edge) in at least _COL_SHARE of the rows."""
    need = max(_MIN_ROWS, int(len(run) * _COL_SHARE + 0.999))
    anchors: list[tuple[float, frozenset]] = []
    for edge in (lambda c: c.x0, lambda c: c.x1, lambda c: (c.x0 + c.x1) / 2):
        values = sorted(edge(c) for r in run for c in r)
        tried: list[float] = []
        for v in values:
            if tried and abs(v - tried[-1]) <= _ALIGN_TOL:
                continue
            tried.append(v)
            hit = frozenset((i, j) for i, r in enumerate(run) for j, c in enumerate(r) if abs(edge(c) - v) <= _ALIGN_TOL)
            if len({i for i, _ in hit}) >= need:
                anchors.append((v, hit))
    # the same column found by two edges counts once
    anchors.sort(key=lambda a: -len(a[1]))
    kept: list[frozenset] = []
    for _, hit in anchors:
        if all(len(hit & k) <= 0.5 * min(len(hit), len(k)) for k in kept):
            kept.append(hit)
    return len(kept)


def borderless_table(rows: list[list[Cell]]) -> str | None:
    if len(rows) < _MIN_ROWS:
        return None
    hts = [c.y1 - c.y0 for r in rows for c in r]
    h = median(hts) if hts else 10.0
    best: tuple[int, int] | None = None
    run: list[list[Cell]] = []
    skipped = 0

    def close():
        nonlocal best
        if len(run) >= _MIN_ROWS:
            texts = [c.text for r in run for c in r]
            if median(len(t) for t in texts) <= _MAX_CELL_CHARS:
                cols = _columns(run)
                if cols >= _MIN_COLS and (best is None or (cols, len(run)) > best):
                    best = (cols, len(run))

    prev_y = None
    for r in rows:
        y = min(c.y0 for c in r)
        far = prev_y is not None and y - prev_y > 3.5 * h  # a big vertical gap ends the table
        if far:
            close()
            run, skipped = [], 0
        if len(r) >= _MIN_COLS:
            run.append(r)
            skipped = 0
        elif run and skipped == 0 and len(r) <= 2:
            skipped = 1  # one wrapped-cell line inside a table is allowed
        else:
            close()
            run, skipped = [], 0
        prev_y = max(c.y1 for c in r)
    close()
    if best is None:
        return None
    return f"borderless table, {best[1]} rows, {best[0]}+ aligned columns"


def table_signal(page: pymupdf.Page) -> str | None:
    """Why this page holds a table ("ruled table, 6 rows, 4 columns"), or None."""
    try:
        words = page.get_text("words")
    except Exception:  # noqa: BLE001
        return None
    if len(words) < 6:
        return None
    rows = _rows(words)
    return ruled_table(page, rows) or borderless_table(rows)
