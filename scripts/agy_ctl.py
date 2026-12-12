#!/usr/bin/env python3
"""
agy_ctl.py — Ultra-Low-Token API Control CLI for Antigravity Agentic Mode
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Wraps the VLM Job Application Agent FastAPI endpoints into compact 1-line JSON
commands. Antigravity ONLY calls this CLI (never touches browsers/DOMs directly)
and uses `watch` to block silently with 0 token consumption until a run finishes
or hits an error.

All in-browser LLM/VLM work (CV parsing, cover letters, form filling, SoM VLM)
is executed by the backend + OmniRoute (`job-apply-combo`).
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

BASE_URL = os.environ.get("JOBAGENT_API_URL", "http://127.0.0.1:8000").rstrip("/")
TOKEN_FILE = Path.home() / ".agy_jobagent_token"


def _load_token() -> str:
    if os.environ.get("JOBAGENT_TOKEN"):
        return os.environ["JOBAGENT_TOKEN"].strip()
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    return ""


def _req(
    method: str,
    path: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    auth: bool = True,
    timeout: int = 60,
) -> Any:
    url = f"{BASE_URL}{path}"
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if auth:
        tok = _load_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {"ok": True}
        except urllib.error.HTTPError as e:
            if e.code in (500, 502, 503, 504) and attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            body = e.read().decode("utf-8", errors="replace")
            print(json.dumps({"error": f"HTTP {e.code}", "detail": body[:300]}))
            sys.exit(1)
        except Exception as e:
            if attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            print(json.dumps({"error": str(e)}))
            sys.exit(1)


def _upload_file(path: str, field_name: str, file_path: str) -> Any:
    p = Path(file_path)
    if not p.is_file():
        print(json.dumps({"error": f"File not found: {file_path}"}))
        sys.exit(1)
    boundary = f"----AgyCtl{uuid.uuid4().hex}"
    ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{p.name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8") + p.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    tok = _load_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(f"{BASE_URL}{path}", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(json.dumps({"error": f"HTTP {e.code}", "detail": e.read().decode("utf-8", errors="replace")[:300]}))
        sys.exit(1)


def cmd_health(_args: argparse.Namespace) -> None:
    print(json.dumps(_req("GET", "/health", auth=False)))


def cmd_login(args: argparse.Namespace) -> None:
    res = _req("POST", "/auth/login", payload={"email": args.email, "password": args.password}, auth=False)
    tok = res.get("access_token", "")
    if tok:
        TOKEN_FILE.write_text(tok, encoding="utf-8")
        os.chmod(TOKEN_FILE, 0o600)
    print(json.dumps({"logged_in": bool(tok), "token_file": str(TOKEN_FILE)}))


def cmd_upload_cv(args: argparse.Namespace) -> None:
    res = _upload_file("/onboarding/resume", "file", args.file)
    print(json.dumps(res))


def cmd_set_creds(args: argparse.Namespace) -> None:
    res = _req(
        "POST",
        "/onboarding/credentials",
        payload={"platform": args.platform, "email": args.email, "password": args.password},
    )
    print(json.dumps(res))


def cmd_set_cookies(args: argparse.Namespace) -> None:
    raw = Path(args.file).read_text(encoding="utf-8").strip()
    endpoint = f"/onboarding/{args.platform}-cookies"
    res = _req("POST", endpoint, payload={"cookies_json": raw})
    print(json.dumps(res))


def cmd_cover_letter(args: argparse.Namespace) -> None:
    res = _req(
        "POST",
        "/ai/cover-letter",
        payload={"job_title": args.title, "company": args.company, "job_description": args.jd},
    )
    print(json.dumps(res))


_PHASE_MAP = {
    "linkedin": 1, "internshala": 2, "wellfound": 3, "naukri": 4,
    "unstop": 5, "web": 6, "forms": 7, "foundit": 8,
}


def cmd_launch(args: argparse.Namespace) -> None:
    phases = []
    for p in args.phases.split(","):
        p = p.strip().lower()
        if not p:
            continue
        phases.append(int(p) if p.isdigit() else _PHASE_MAP.get(p, 1))
    res = _req("POST", "/agents/run", payload={"phases": phases or [1]})
    print(json.dumps(res))


def cmd_summary(args: argparse.Namespace) -> None:
    print(json.dumps(_req("GET", f"/agents/runs/{args.run_id}/summary")))


def cmd_jobs(_args: argparse.Namespace) -> None:
    print(json.dumps(_req("GET", "/jobs")))


def cmd_watch(args: argparse.Namespace) -> None:
    """Silently waits until run finishes or hits a new fatal error (0 Antigravity tokens while waiting)."""
    terminal = {"completed", "failed", "stopped", "paused", "cancelled", "limit_reached"}
    baseline_errors = 0
    while True:
        summary = _req("GET", f"/agents/runs/{args.run_id}/summary")
        status = str(summary.get("status", "")).lower()
        real_errors = [
            e for e in (summary.get("last_errors") or [])
            if "undetected-chromedriver failed" not in e and "⚠️" not in e
        ]
        if status in terminal or (args.stop_on_error and len(real_errors) > baseline_errors):
            print(json.dumps(summary))
            sys.exit(0 if status == "completed" and len(real_errors) == 0 else 2)
        time.sleep(args.interval)


def main() -> None:
    p = argparse.ArgumentParser(description="Antigravity low-token API controller for Job Auto-Applier")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health").set_defaults(func=cmd_health)
    sub.add_parser("jobs").set_defaults(func=cmd_jobs)

    sp = sub.add_parser("login")
    sp.add_argument("--email", required=True)
    sp.add_argument("--password", required=True)
    sp.set_defaults(func=cmd_login)

    sp = sub.add_parser("upload-cv")
    sp.add_argument("file")
    sp.set_defaults(func=cmd_upload_cv)

    sp = sub.add_parser("set-creds")
    sp.add_argument("--platform", required=True)
    sp.add_argument("--email", required=True)
    sp.add_argument("--password", required=True)
    sp.set_defaults(func=cmd_set_creds)

    sp = sub.add_parser("set-cookies")
    sp.add_argument("--platform", choices=["linkedin", "foundit"], required=True)
    sp.add_argument("--file", required=True)
    sp.set_defaults(func=cmd_set_cookies)

    sp = sub.add_parser("cover-letter")
    sp.add_argument("--title", default="Software Engineer")
    sp.add_argument("--company", default="Company")
    sp.add_argument("--jd", required=True)
    sp.set_defaults(func=cmd_cover_letter)

    sp = sub.add_parser("launch")
    sp.add_argument("--phases", default="linkedin", help="Comma-separated platforms, e.g. linkedin,foundit")
    sp.set_defaults(func=cmd_launch)

    sp = sub.add_parser("summary")
    sp.add_argument("--run-id", required=True)
    sp.set_defaults(func=cmd_summary)

    sp = sub.add_parser("watch")
    sp.add_argument("--run-id", required=True)
    sp.add_argument("--interval", type=int, default=8)
    sp.add_argument("--stop-on-error", action="store_true")
    sp.set_defaults(func=cmd_watch)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
