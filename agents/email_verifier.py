"""
Automatic Email Confirmation & Next-Step Verifier for Job Applications
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
- Verifies submitted applications across LinkedIn, Naukri, Unstop, and Internshala
  by querying connected Gmail accounts via the `gmail` CLI (`AGY_ACCOUNT=...`).
- Detects next-step updates (interview invites, assessments, shortlists, viewed).
- Updates `data/applied_jobs.csv` status when email confirmation or next steps arrive.
"""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

DEFAULT_ACCOUNTS = [
    "hridayeshdebsarma660@gmail.com",
    "hridayeshdebsarma6@gmail.com",
]

PLATFORM_SENDERS = {
    "unstop": "from:emails.unstop.com OR from:unstop.com",
    "linkedin": "from:jobs-noreply@linkedin.com",
    "naukri": "from:info@naukri.com OR from:naukri.com",
    "internshala": "from:internshala.com",
}

CONFIRM_RE = re.compile(
    r"(application was sent|submitted successfully|successfully applied|you applied for|application submitted|registered successfully)",
    re.I,
)
NEXT_STEP_RE = re.compile(
    r"(interview invite|assessment|shortlisted|application was viewed|selection process|next round|gd round|coding test|technical round)",
    re.I,
)


def _accounts_from_config(config: Dict[str, Any] | None) -> List[str]:
    cfg = config or {}
    accs = list(cfg.get("verify_emails") or [])
    for key in ("email",):
        v = str(cfg.get(key) or "").strip()
        if v and "@" in v and v not in accs:
            accs.append(v)
    for plat in ("internshala", "unstop", "linkedin", "naukri"):
        em = str((cfg.get(plat) or {}).get("email") or "").strip()
        if em and "@" in em and em not in accs:
            accs.append(em)
    for d in DEFAULT_ACCOUNTS:
        if d not in accs:
            accs.append(d)
    return accs


def _gmail_read(account: str, query: str, max_results: int = 10) -> List[Dict[str, Any]]:
    if not shutil.which("gmail"):
        return []
    env = os.environ.copy()
    env["AGY_ACCOUNT"] = account
    try:
        proc = subprocess.run(
            ["gmail", "readonly", "read", query, "--max", str(max_results), "--json"],
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else data.get("messages", [])
    except Exception:
        return []


def _extract_meta(msg: Dict[str, Any]) -> Dict[str, str]:
    hdrs = {h.get("name", "").lower(): h.get("value", "") for h in msg.get("payload", {}).get("headers", [])}
    return {
        "subject": hdrs.get("subject", ""),
        "from": hdrs.get("from", ""),
        "date": hdrs.get("date", ""),
        "snippet": (msg.get("snippet") or "").replace("\n", " "),
    }


def _update_csv_status(job_url: str, new_status: str) -> None:
    csv_path = Path("data/applied_jobs.csv")
    if not csv_path.exists() or not job_url:
        return
    try:
        with csv_path.open("r", newline="", encoding="utf-8", errors="replace") as f:
            rows = list(csv.DictReader(f))
            fieldnames = list(rows[0].keys()) if rows else ["timestamp", "platform", "title", "company", "url", "status"]
        changed = False
        for r in rows:
            if (r.get("url") or "").strip() == job_url.strip() and r.get("status") != new_status:
                r["status"] = new_status
                changed = True
        if changed:
            with csv_path.open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fieldnames)
                w.writeheader()
                w.writerows(rows)
    except Exception:
        pass


def verify_application_email(
    platform: str,
    title: str,
    company: str,
    config: Dict[str, Any] | None = None,
    job_url: str = "",
    wait_seconds: int = 12,
) -> Dict[str, Any]:
    """Wait briefly after apply, search Gmail for confirmation, and update status."""
    result: Dict[str, Any] = {
        "email_verified": False,
        "stage": "awaiting_email",
        "account": "",
        "subject": "",
    }
    if not shutil.which("gmail"):
        return result

    if wait_seconds > 0:
        time.sleep(wait_seconds)

    plat_l = (platform or "").lower()
    sender_q = PLATFORM_SENDERS.get(plat_l, "")
    token = re.sub(r"[^a-zA-Z0-9 ]+", " ", company or title or "").strip()
    first_word = token.split()[0] if token else ""
    query_parts = [p for p in [f"({sender_q})" if sender_q else "", f'"{first_word}"' if len(first_word) >= 3 else "", "newer_than:2d"] if p]
    query = " ".join(query_parts)

    for acc in _accounts_from_config(config):
        for msg in _gmail_read(acc, query, max_results=8):
            meta = _extract_meta(msg)
            blob = f"{meta['subject']} {meta['snippet']}"
            if NEXT_STEP_RE.search(blob):
                result.update({"email_verified": True, "stage": "next_step", "account": acc, "subject": meta["subject"]})
                _update_csv_status(job_url, "next_step")
                print(f"  [Email-Verifier] 🎯 Next step detected in {acc}: {meta['subject'][:80]}", flush=True)
                return result
            if CONFIRM_RE.search(blob):
                result.update({"email_verified": True, "stage": "email_verified", "account": acc, "subject": meta["subject"]})
                _update_csv_status(job_url, "email_verified")
                print(f"  [Email-Verifier] 📧 Confirmed in {acc}: {meta['subject'][:80]}", flush=True)
                return result

    print(f"  [Email-Verifier] ⏳ No instant confirmation email yet for {title} @ {company} — queued for next-step tracking.", flush=True)
    return result


def check_next_steps(config: Dict[str, Any] | None = None, days: int = 7) -> List[Dict[str, str]]:
    """Scan connected Gmail accounts for interview invites, assessments, shortlists, and views."""
    findings: List[Dict[str, str]] = []
    query = (
        '("interview invite" OR "assessment" OR "shortlisted" OR "application was viewed" '
        f'OR "selection process" OR "next round") newer_than:{days}d'
    )
    seen = set()
    for acc in _accounts_from_config(config):
        for msg in _gmail_read(acc, query, max_results=20):
            meta = _extract_meta(msg)
            key = (acc, meta["subject"], meta["date"][:16])
            if key in seen:
                continue
            seen.add(key)
            if NEXT_STEP_RE.search(f"{meta['subject']} {meta['snippet']}"):
                findings.append({"account": acc, **meta})
    return findings


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Verify job application emails and check next steps.")
    parser.add_argument("--check-next-steps", action="store_true", help="List recent interview/shortlist/assessment emails")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()

    if args.check_next_steps:
        items = check_next_steps(days=args.days)
        print(f"Found {len(items)} next-step email(s) in last {args.days} days:")
        for i, it in enumerate(items, 1):
            print(f"  {i}. [{it['account']}] [{it['date'][:16]}] {it['subject'][:75]}")
