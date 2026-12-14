"""Read TCB daily price reports published as scanned images (first seen 7 Dec 2026).

These PDFs hold two 300-dpi page scans and no text. The table grid and the printed
Bangla digits are very regular, so a small template matcher is enough (no OCR engine):

  1. straighten the page, find the grid lines, cut out the cells
  2. split each price cell into glyphs and match them to the digit templates in
     assets/tcb_digits.npz (averaged from the 7-8 Dec 2026 scans)
  3. identify and verify the rows (match_tcb_rows.py)
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image
from scipy import ndimage as ndi

from match_tcb_rows import match_rows

_T = np.load(Path(__file__).parent / "assets" / "tcb_digits.npz")
TEMPLATES, CHARS = _T["templates"], _T["chars"]

DPI = 300
# x offsets of the first 12 vertical grid lines from the left border, in px at 300 dpi
GRID_X = np.array([0, 306, 468, 638, 801, 958, 1105, 1268, 1420, 1582, 1750, 1906])
# TCB nudges column widths between days (13 Dec 2026: up to 13 px); cells are cut at the
# lines actually found, so this only has to tell real column lines from stray ones
COL_TOLERANCE = 25
PRICE_COL = {"today": 2, "week": 4, "month": 6, "year": 9}
PCT_COL = {"month": 8, "year": 11}
MAX_GLYPH_DIST = 8.5     # further than this from every template = unreadable


# ---------------------------------------------------------------- page -> cells
def deskew(im: Image.Image) -> Image.Image:
    small = im.resize((im.width // 3, im.height // 3))

    def sharpness(angle: float) -> float:
        ink = np.asarray(small.rotate(angle, fillcolor=255)) < 140
        return float(np.square(np.diff(ink.sum(1).astype(float))).sum())

    return im.rotate(max(np.arange(-1.5, 1.51, 0.05), key=sharpness),
                     resample=Image.BICUBIC, fillcolor=255)


def _lines(ink: np.ndarray, axis: int, run: int, min_len: int) -> list[tuple[int, int]]:
    """(start, stop) of grid lines; axis 0 = horizontal lines (positions along y)."""
    gap, seg = ((1, 7), (1, run)) if axis == 0 else ((7, 1), (run, 1))
    mask = ndi.binary_opening(ndi.binary_closing(ink, np.ones(gap)), np.ones(seg))
    on = np.pad(mask.sum(1 - axis) > min_len, 10)
    lab, _ = ndi.label(ndi.binary_closing(on, np.ones(6))[10:-10])
    return [(s[0].start, s[0].stop) for s in ndi.find_objects(lab)]


def _fit_columns(vs: list[tuple[int, int]], scale: float) -> tuple[float, list]:
    """Worst distance (px) from the expected column lines, and the lines chosen."""
    mid = np.array([(a + b) / 2 for a, b in vs])
    fits = []
    for x0 in mid:
        d = np.abs(mid[None] - (x0 + GRID_X * scale)[:, None])
        fits.append((d.min(1).max() / scale, [vs[j] for j in d.argmin(1)] + [vs[-1]]))
    return min(fits, key=lambda f: f[0])


def page_grid(im: Image.Image, threshold: int, resized: bool = False):
    ink = np.asarray(deskew(im)) < threshold
    vs, hs = _lines(ink, 1, 70, 280), _lines(ink, 0, 120, 1000)
    if len(vs) < 13 or len(hs) < 5:
        raise ValueError("table grid not found")
    scale = min(np.arange(0.80, 1.251, 0.005), key=lambda k: (_fit_columns(vs, k)[0], abs(k - 1)))
    if not resized and abs(scale - 1) > 0.012 and _fit_columns(vs, scale)[0] <= COL_TOLERANCE:
        # printed or scanned at another size: bring it to the size of the templates
        size = (round(im.width / scale), round(im.height / scale))
        return page_grid(im.resize(size, Image.BICUBIC), threshold, resized=True)
    err, cols = _fit_columns(vs, 1.0)
    if err > COL_TOLERANCE:
        raise ValueError("table columns moved")
    # the main table is the first run of 5+ rows of normal height: taller gaps before it
    # are the scan's edge or a title (9 and 10 Dec 2026), the one after it is the merged
    # footer row, and below that comes the smaller "price changes" table
    runs, run = [], []
    for (_, top), (bottom, _) in zip(hs, hs[1:]):
        if bottom - top > 70:
            runs.append(run)
            run = []
        else:
            run.append((top, bottom))
    rows = next((r for r in runs + [run] if len(r) >= 5), [])
    if not rows:
        raise ValueError("table rows not found on a page")
    return ink, cols, rows


# ---------------------------------------------------------------- cell -> text
def _features(m: np.ndarray) -> np.ndarray:
    s = min(24 / m.shape[0], 20 / m.shape[1])
    h, w = max(1, round(m.shape[0] * s)), max(1, round(m.shape[1] * s))
    g = np.asarray(Image.fromarray((m * 255).astype("uint8")).resize((w, h), Image.BILINEAR)) / 255
    box = np.zeros((24, 20))
    y, x = (24 - h) // 2, (20 - w) // 2
    box[y:y + h, x:x + w] = g
    return np.r_[box.ravel(), 6 * m.shape[0] / 25, 6 * m.shape[1] / 25]


def read_cell(cell: np.ndarray) -> str:
    """Characters left to right; '.' ',' '-' by shape, '?' = unreadable glyph."""
    lab, _ = ndi.label(cell, np.ones((3, 3)))
    out = []
    for i, s in enumerate(ndi.find_objects(lab), 1):
        m = lab[s] == i
        h, w = m.shape
        if m.sum() < 12 or (h <= 5 and w > 22) or (w <= 4 and h > 10):
            continue  # speck, or leftover of a grid line
        if h <= 11:
            ch = "-" if w >= 1.6 * h else "," if h >= 8 else "."
        else:
            d = np.sqrt(np.square(TEMPLATES - _features(m)).sum(1))
            ch = str(CHARS[d.argmin()]) if d.min() <= MAX_GLYPH_DIST else "?"
        out.append((s[1].start, ch))
    return "".join(c for _, c in sorted(out))


def to_price(text: str) -> float | None:
    """None = empty or dash; NaN = something is printed but not readable as a price."""
    digits = "".join(c for c in text if c.isdigit())
    if any(c in text for c in "?()+#DV/"):
        return float("nan")
    return float(digits) if digits and float(digits) > 0 else None


def to_pct(text: str) -> float | None:
    if "?" in text or "#" in text or ")" not in text:
        return None
    head, _, num = text.partition(")")
    num = "".join(c for c in num if c.isdigit() or c == ".").strip()
    if num.count(".") != 1 or len(num.split(".")[1]) != 2:
        return None
    return float("0" + num) * (1 if "+" in head else -1)


def read_scan(path: Path, threshold: int = 140) -> tuple[dict, list[dict]]:
    import pdfplumber

    dates: dict = {}
    rows: list[dict] = []
    with pdfplumber.open(path) as doc:
        for page in doc.pages:
            ink, cols, grid = page_grid(page.to_image(resolution=DPI).original.convert("L"), threshold)

            def cell(r, c0, c1=None):
                top, bottom = grid[r]
                return ink[top + 2:bottom - 2, cols[c0][1] + 4:cols[c1 or c0 + 1][0] - 4]

            body = 0
            for r in range(min(4, len(grid))):
                got = {}
                for lag, c in PRICE_COL.items():
                    t = "".join(x for x in read_cell(cell(r, c, c + 2)) if x.isdigit())
                    d = pd.to_datetime(t, format="%d%m%y", errors="coerce") if len(t) == 6 else pd.NaT
                    if pd.notna(d):
                        got[lag] = d.date()
                if len(got) >= 3:
                    dates, body = dates or got, r + 1
                    break
            for r in range(body, len(grid)):
                if cell(r, 0).mean() > 0.25 and cell(r, 5).mean() > 0.25:
                    continue  # shaded category row
                prices = {lag: (to_price(read_cell(cell(r, c))), to_price(read_cell(cell(r, c + 1))))
                          for lag, c in PRICE_COL.items()}
                pct = {lag: to_pct(read_cell(cell(r, c))) for lag, c in PCT_COL.items()}
                rows.append({"prices": prices, "pct": pct})
    if "today" not in dates:
        raise ValueError("report date not readable")
    return dates, rows


def parse_scan(path: Path, obs: pd.DataFrame) -> list[dict]:
    """Today's prices only; the lag columns serve as checks."""
    error = None
    for threshold in (140, 175, 105):  # normal, faint and dark scans
        try:
            dates, rows = read_scan(path, threshold)
            return match_rows(path, dates, rows, obs)
        except ValueError as exc:
            error = error or exc
    raise ValueError(f"scan: {error}")
