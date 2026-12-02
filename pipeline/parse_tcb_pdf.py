"""Parse TCB daily price reports published as PDF (TCB switched from Excel on 30 Nov 2026).

The PDF holds the same table as the old Excel sheet: item, unit, then min/max prices for
today, 1 week ago, 1 month ago and 1 year ago. pdfplumber reads the cells cleanly, but
the Bangla text layer is garbled by the font's legacy encoding ("সয়াবিন তেল" comes out
as "িয়াসবি পিল") and numbers carry stray spaces ("১ ৩০" = 130).

Numbers are fixed by dropping the spaces. Names are recovered by matching prices: the
PDF repeats each item's week-, month- and year-ago prices, which we already hold under
the clean Excel-era labels. A garbled (name, unit) pair is accepted as an item when at
least two of those lagged min/max pairs match it exactly, none contradict it, and no
other item matches as well. Each accepted pair is stored in
data/reference/tcb_pdf_labels.csv, so later reports reuse it directly (the garbling is
deterministic) and only genuinely new rows need matching.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
LABELS = ROOT / "data" / "reference" / "tcb_pdf_labels.csv"
LABEL_COLS = ["pdf_item", "pdf_unit", "item_raw", "unit_raw", "score", "learned_from"]

BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
DATE_RE = re.compile(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})")  # TCB uses / and - (02/12/26, 01-12-26)
# columns of the 12-column main table: (min, max) per lag, % change columns skipped
LAG_COLS = {"today": 2, "week": 4, "month": 6, "year": 9}
MIN_SCORE = 2          # matching lagged (min, max) pairs needed to learn a label
MIN_MAPPED_SHARE = 0.6  # below this a report is treated as a parse failure
CANDIDATE_DAYS = 120   # only labels seen this recently are candidates


def key(text: str | None) -> str:
    """Garbled text as a stable lookup key: NFC, no whitespace or joiners."""
    s = unicodedata.normalize("NFC", text or "")
    return re.sub(r"[\s‌‍]+", "", s)


def num(cell: str | None) -> float | None:
    s = (cell or "").translate(BN_DIGITS).replace(" ", "").replace(",", "")
    m = re.fullmatch(r"\d+(?:\.\d+)?", s)
    if not m:
        return None
    x = float(s)
    return x if x > 0 else None


def parse_date(cell: str | None):
    m = DATE_RE.search((cell or "").translate(BN_DIGITS).replace(" ", ""))
    if not m:
        return None
    d, mo, y = (int(g) for g in m.groups())
    y = y + 2000 if y < 100 else y
    try:
        return pd.Timestamp(year=y, month=mo, day=d).date()
    except ValueError:
        return None


def read_rows(path: Path) -> tuple[dict, list[dict]]:
    """Item rows of the main table: garbled name/unit + {lag: (min, max)}."""
    import pdfplumber

    obs_dates: dict = {}
    rows: list[dict] = []
    with pdfplumber.open(path) as doc:
        for page in doc.pages:
            for table in page.extract_tables():
                if not table or len(table[0]) != 12:
                    continue  # the 8-column "price changes" summary table, etc.
                start = None
                for i, r in enumerate(table[:6]):
                    d = parse_date(r[LAG_COLS["today"]])
                    if d:
                        obs_dates = obs_dates or {lag: parse_date(r[c]) for lag, c in LAG_COLS.items()}
                        start = i + 2  # skip the date row and the min/max sub-header
                        break
                if start is None:
                    continue
                for r in table[start:]:
                    if r[1] is None:  # footer spans (market list) have no unit cell
                        continue
                    name, unit = (r[0] or "").strip(), (r[1] or "").strip()
                    prices = {lag: (num(r[c]), num(r[c + 1])) for lag, c in LAG_COLS.items()}
                    if not unit or all(lo is None and hi is None for lo, hi in prices.values()):
                        continue  # category row
                    rows.append({"pdf_item": key(name), "pdf_unit": key(unit), "prices": prices})
    if not obs_dates.get("today"):
        raise ValueError("pdf: report date not found")
    return obs_dates, rows


def load_labels() -> pd.DataFrame:
    if LABELS.exists():
        return pd.read_csv(LABELS, encoding="utf-8", keep_default_na=False)
    return pd.DataFrame(columns=LABEL_COLS)


def _price_index(obs: pd.DataFrame, report_date) -> dict:
    """{(item_raw, unit_raw): {obs_date: set((min, max))}} for recently seen labels."""
    o = obs.copy()
    o["unit_raw"] = o["unit_raw"].fillna("")
    o["report_date"] = pd.to_datetime(o["report_date"])
    o["obs_date"] = pd.to_datetime(o["obs_date"]).dt.date
    recent = o[o["report_date"] >= pd.Timestamp(report_date) - pd.Timedelta(days=CANDIDATE_DAYS)]
    cands = set(zip(recent["item_raw"], recent["unit_raw"]))
    o = o[[p in cands for p in zip(o["item_raw"], o["unit_raw"])]]
    idx: dict = {}
    for (item, unit, d), g in o.groupby(["item_raw", "unit_raw", "obs_date"]):
        idx.setdefault((item, unit), {})[d] = set(zip(g["price_min"], g["price_max"]))
    return idx


def _learn(row: dict, obs_dates: dict, idx: dict) -> tuple[tuple[str, str] | None, int]:
    scored = []
    for label, by_date in idx.items():
        score = contra = 0
        for lag in ("week", "month", "year"):
            lo, hi = row["prices"][lag]
            seen = by_date.get(obs_dates.get(lag))
            if lo is None or hi is None or not seen:
                continue
            if (lo, hi) in seen:
                score += 1
            else:
                contra += 1
        if score and not contra:
            scored.append((score, label))
    scored.sort(reverse=True)
    if not scored or scored[0][0] < MIN_SCORE:
        return None, 0
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None, 0  # ambiguous: two items share these prices
    return scored[0][1], scored[0][0]


def parse_pdf(path: Path, obs: pd.DataFrame) -> list[dict]:
    """Rows in the same shape as parse_tcb.parse_file; learns new labels as it goes."""
    obs_dates, rows = read_rows(path)
    labels = load_labels()
    known = {(r.pdf_item, r.pdf_unit): (r.item_raw, r.unit_raw) for r in labels.itertuples()}
    idx = None
    learned, out, mapped, taken, skipped = [], [], 0, set(), []

    for row in rows:
        k = (row["pdf_item"], row["pdf_unit"])
        label = known.get(k)
        if label is None:
            idx = idx if idx is not None else _price_index(obs, obs_dates["today"])
            label, score = _learn(row, obs_dates, idx)
            # a label may have several spellings across days (TCB edits row names),
            # but within one report each item is used once
            if label is None or label in taken:
                skipped.append(k[0])  # new item, no lagged prices, or ambiguous
                continue
            known[k] = label
            learned.append({"pdf_item": k[0], "pdf_unit": k[1], "item_raw": label[0],
                            "unit_raw": label[1], "score": score, "learned_from": path.name})
        if label in taken:
            skipped.append(k[0])
            continue
        taken.add(label)
        mapped += 1
        item, unit = label
        for lag, (lo, hi) in row["prices"].items():
            if lo is None and hi is None:
                continue
            out.append({
                "report_date": obs_dates["today"], "lag": lag, "obs_date": obs_dates.get(lag),
                "category_raw": "", "item_raw": item, "unit_raw": unit,
                "price_min": lo if lo is not None else hi,
                "price_max": hi if hi is not None else lo,
                "source_file": path.name,
            })

    if rows and mapped / len(rows) < MIN_MAPPED_SHARE:
        raise ValueError(f"pdf labels: only {mapped}/{len(rows)} rows matched an item")
    if learned:
        LABELS.parent.mkdir(parents=True, exist_ok=True)
        all_labels = pd.concat([labels, pd.DataFrame(learned)], ignore_index=True)
        all_labels.sort_values(["item_raw", "unit_raw"]).to_csv(LABELS, index=False, encoding="utf-8")
    print(f"  {path.name}: {mapped}/{len(rows)} rows matched"
          + (f", {len(learned)} new labels learned" if learned else "")
          + (f"; unmatched: {', '.join(skipped)}" if skipped else ""), flush=True)
    return out
