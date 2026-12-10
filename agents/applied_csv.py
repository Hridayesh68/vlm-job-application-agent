"""
Applied Jobs CSV Deduplication Store (`data/applied_jobs.csv`)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Ensures the agent NEVER applies to the same job URL twice across runs or
platforms, and keeps a human-readable CSV log of every application.
"""
from __future__ import annotations

import csv
import os
from datetime import datetime
from pathlib import Path
from typing import Set

CSV_PATH = Path(os.environ.get("APPLIED_JOBS_CSV", "data/applied_jobs.csv"))
FIELDNAMES = ["timestamp", "platform", "title", "company", "url", "status"]


def normalize_url(url: str) -> str:
    return (url or "").split("?")[0].rstrip("/").lower()


def load_applied_urls(csv_path: Path = CSV_PATH) -> Set[str]:
    urls: Set[str] = set()
    if not csv_path.is_file():
        return urls
    try:
        with csv_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                u = normalize_url(row.get("url", ""))
                if u:
                    urls.add(u)
    except Exception:
        pass
    return urls


def record_applied(
    platform: str,
    title: str,
    company: str,
    url: str,
    status: str = "applied",
    csv_path: Path = CSV_PATH,
) -> None:
    norm = normalize_url(url)
    if not norm:
        return
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.is_file() or csv_path.stat().st_size == 0
    with csv_path.open("a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        if write_header:
            writer.writeheader()
        writer.writerow({
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "platform": platform,
            "title": (title or "")[:200],
            "company": (company or "")[:120],
            "url": norm,
            "status": status,
        })
