"""Run the whole data pipeline (what the daily GitHub Action will call).

    python pipeline/run_all.py
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
STEPS = ["scrape_tcb.py", "parse_tcb.py", "build_dataset.py", "fetch_wfp.py"]

for step in STEPS:
    print(f"\n=== {step} ===", flush=True)
    rc = subprocess.run([sys.executable, str(HERE / step)]).returncode
    if rc:
        sys.exit(rc)  # pass the step's code on (75 = TCB unreachable, retry later)
