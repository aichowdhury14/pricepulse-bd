"""Read TCB daily price reports published as PDF with a text layer (from 30 Nov 2026).

The PDF holds the same table as the Excel sheet: item, unit, then min/max prices for
today, 1 week, 1 month and 1 year ago. pdfplumber reads the cells cleanly and numbers
only need their stray spaces removed ("১ ৩০" = 130). The Bangla names are garbled by the
font's encoding, and differently for each font TCB uses, so rows are identified by their
order and past prices instead (match_tcb_rows.py).
"""
from __future__ import annotations

import re
from pathlib import Path

import pandas as pd

from match_tcb_rows import match_rows

BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
DATE_RE = re.compile(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})")  # 02/12/26 and 01-12-26 both occur
# columns of the 12-column main table: (min, max) per lag, and the printed change in %
PRICE_COL = {"today": 2, "week": 4, "month": 6, "year": 9}
PCT_COL = {"month": 8, "year": 11}


def num(cell: str | None) -> float | None:
    s = (cell or "").translate(BN_DIGITS).replace(" ", "").replace(",", "")
    return float(s) if re.fullmatch(r"\d+(?:\.\d+)?", s) and float(s) > 0 else None


def pct(cell: str | None) -> float | None:
    s = (cell or "").translate(BN_DIGITS).replace(" ", "")
    m = re.fullmatch(r"\(([+-])\)(\d*\.\d\d)", s)
    return float("0" + m.group(2)) * (1 if m.group(1) == "+" else -1) if m else None


def parse_date(cell: str | None):
    m = DATE_RE.search((cell or "").translate(BN_DIGITS).replace(" ", ""))
    if not m:
        return None
    d, mo, y = (int(g) for g in m.groups())
    try:
        return pd.Timestamp(year=y + 2000 if y < 100 else y, month=mo, day=d).date()
    except ValueError:
        return None


def is_scan(path: Path) -> bool:
    """True if the PDF is page images without a text layer."""
    import pdfplumber

    with pdfplumber.open(path) as doc:
        return sum(len(p.chars) for p in doc.pages) < 200


def read_rows(path: Path) -> tuple[dict, list[dict]]:
    import pdfplumber

    dates: dict = {}
    rows: list[dict] = []
    with pdfplumber.open(path) as doc:
        for page in doc.pages:
            for table in page.extract_tables():
                if not table or len(table[0]) != 12:
                    continue  # the 8-column "price changes" summary table, etc.
                start = next((i for i, r in enumerate(table[:6]) if parse_date(r[PRICE_COL["today"]])), None)
                if start is None:
                    continue
                dates = dates or {lag: parse_date(table[start][c]) for lag, c in PRICE_COL.items()}
                for r in table[start + 2:]:  # after the date row and the min/max sub-header
                    if not (r[1] or "").strip():
                        continue  # category row or footer: no unit
                    rows.append({"prices": {lag: (num(r[c]), num(r[c + 1])) for lag, c in PRICE_COL.items()},
                                 "pct": {lag: pct(r[c]) for lag, c in PCT_COL.items()}})
    if not dates.get("today"):
        raise ValueError("pdf: report date not found")
    return dates, rows


def parse_pdf(path: Path, obs: pd.DataFrame) -> list[dict]:
    dates, rows = read_rows(path)
    return match_rows(path, dates, rows, obs, lags=("today", "week", "month", "year"))
