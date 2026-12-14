"""Identify the rows of a TCB report without reading the item names.

Needed for PDF reports: scans have no text, and PDFs with text garble the Bangla names
(differently for each font TCB uses). But the rows come in the same order as in the last
machine-readable report, and each row repeats its week/month/year-ago prices, which are
already in our data. An order-preserving alignment on those prices pins each row.

Today's prices are then checked against the printed monthly/yearly change (%), which TCB
computes from them:  (min+max) / (old min + old max) - 1.

A row that cannot be identified, read or verified is skipped and named in the log; a
price is never guessed.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

# fewer identified and verified items than this = treat the report as failed (0.75 let a
# 10 Dec 2026 scan through with its whole second page, 11 items, missing)
MIN_SHARE = 0.85


def ok_pair(p) -> bool:
    return all(v is not None and not np.isnan(v) for v in p) and p[0] <= p[1]


def checksum(row: dict) -> tuple[int, int]:
    """(passed, failed) comparisons of today's prices with the printed change in %."""
    passed = failed = 0
    for lag, pct in row["pct"].items():
        if pct is None or not ok_pair(row["prices"]["today"]) or not ok_pair(row["prices"][lag]):
            continue
        calc = (sum(row["prices"]["today"]) / sum(row["prices"][lag]) - 1) * 100
        if abs(calc - pct) < 0.011:
            passed += 1
        else:
            failed += 1
    return passed, failed


def template_rows(obs: pd.DataFrame) -> tuple[list[dict], dict]:
    """Row order of the fullest recent report, and known prices per item group and date."""
    from build_dataset import map_items

    o = obs.copy()
    o["unit_raw"] = o["unit_raw"].fillna("")
    for c in ("report_date", "obs_date"):
        o[c] = pd.to_datetime(o[c]).dt.date
    o = map_items(o)
    # unmapped rows (items we do not track) still hold a place in the row order
    o["group"] = o["commodity_id"].where(o["commodity_id"] != "", o["item_raw"] + "|" + o["unit_raw"])
    today = o[o["lag"] == "today"]
    recent = today[today["report_date"] >= max(today["report_date"]) - pd.Timedelta(days=60).to_pytimedelta()]
    size = recent.groupby("source_file").size()
    best = size[size == size.max()].index.max()  # file names start with the date
    tpl = [{"item": r.item_raw, "unit": r.unit_raw, "group": r.group}
           for r in recent[recent["source_file"] == best].itertuples()]
    last = recent.sort_values("report_date").groupby(["item_raw", "unit_raw"]).tail(1)
    price = {(r.item_raw, r.unit_raw): (r.price_min + r.price_max) / 2 for r in last.itertuples()}
    for t in tpl:
        t["last"] = price[(t["item"], t["unit"])]
    known: dict = {}
    for g, d, lo, hi in zip(o["group"], o["obs_date"], o["price_min"], o["price_max"]):
        known.setdefault((g, d), set()).add((lo, hi))
    return tpl, known


def align(rows: list[dict], tpl: list[dict], known: dict, dates: dict) -> list[tuple[int, int, int, int]]:
    """Best order-preserving pairing: (row, template row, lag matches, lag mismatches)."""
    n, m = len(rows), len(tpl)
    hit, miss, score = (np.zeros((n, m)) for _ in range(3))
    for i, row in enumerate(rows):
        for j, t in enumerate(tpl):
            for lag in ("week", "month", "year"):
                seen = known.get((t["group"], dates.get(lag)))
                if seen and ok_pair(row["prices"][lag]):
                    if tuple(row["prices"][lag]) in seen:
                        hit[i, j] += 1
                    else:
                        miss[i, j] += 1
            near = 0.0
            if ok_pair(row["prices"]["today"]):
                r = sum(row["prices"]["today"]) / 2 / t["last"]
                near = 1.0 if 0.8 < r < 1.25 else 0.0 if 0.6 < r < 1.7 else -2.0
            score[i, j] = 2 * hit[i, j] - 1.5 * miss[i, j] + near
    best = np.zeros((n + 1, m + 1))
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            best[i, j] = max(best[i - 1, j], best[i, j - 1], best[i - 1, j - 1] + score[i - 1, j - 1])
    pairs, i, j = [], n, m
    while i and j:
        if best[i, j] == best[i - 1, j]:
            i -= 1
        elif best[i, j] == best[i, j - 1]:
            j -= 1
        else:
            i, j = i - 1, j - 1
            pairs.append((i, j, int(hit[i, j]), int(miss[i, j])))
    return pairs[::-1]


def match_rows(path: Path, dates: dict, rows: list[dict], obs: pd.DataFrame,
               lags: tuple[str, ...] = ("today",)) -> list[dict]:
    """Verified rows in the same shape as parse_tcb.parse_file.

    rows: [{"prices": {lag: (min, max)}, "pct": {"month": x, "year": y}}] in page order;
    in prices, None = not given, NaN = printed but unreadable. lags: columns to keep.
    """
    if str(dates["today"]) != path.name[:10]:
        raise ValueError(f"printed date {dates['today']} differs from the listing date")
    tpl, known = template_rows(obs[obs["source_file"] != path.name])
    pairs = align(rows, tpl, known, dates)
    paired = {(i, j) for i, j, _, _ in pairs}

    out, skipped, n_ok = [], [], 0
    for i, j, hit, miss in pairs:
        t, today = tpl[j], rows[i]["prices"]["today"]
        sandwiched = ((i - 1, j - 1) in paired or i == 0) and ((i + 1, j + 1) in paired or i == len(rows) - 1)
        passed, failed = checksum(rows[i])
        if not ((hit >= 2 and miss == 0) or (sandwiched and miss <= hit)):
            why = "row not identified"
        elif not ok_pair(today):
            why = "price not readable"
        elif failed and not passed:
            why = "does not match the printed change"
        elif not passed and not 0.6 < sum(today) / 2 / t["last"] < 1.7:
            why = "no check possible and far from the last price"
        else:
            n_ok += 1
            for lag in lags:
                if ok_pair(rows[i]["prices"][lag]):
                    lo, hi = rows[i]["prices"][lag]
                    out.append({"report_date": dates["today"], "lag": lag, "obs_date": dates.get(lag),
                                "category_raw": "", "item_raw": t["item"], "unit_raw": t["unit"],
                                "price_min": lo, "price_max": hi, "source_file": path.name})
            continue
        skipped.append(f"{t['item']} ({why})")
    used = {j for _, j, _, _ in pairs}
    skipped += [f"{t['item']} (no row found)" for j, t in enumerate(tpl) if j not in used]
    print(f"  {path.name}: {n_ok}/{len(tpl)} items identified and verified, {len(rows)} rows on the page"
          + (f"; skipped: {', '.join(skipped)}" if skipped else ""), flush=True)
    if n_ok < MIN_SHARE * len(tpl):
        raise ValueError(f"only {n_ok}/{len(tpl)} items verified")
    return out
