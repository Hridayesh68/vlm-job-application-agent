"""Default runtime CONFIG placeholder for agent subprocesses.

When invoked via the web app (`agents/run_phase_subprocess.py`), the worker
overwrites `CONFIG` with the authenticated user's decrypted profile, credentials,
cookies, and preferences before running any phase.
"""
from __future__ import annotations

import os
from typing import Any, Dict

CONFIG: Dict[str, Any] = {
    "name": "",
    "email": "",
    "phone": "",
    "resume_path": "",
    "resume_filename": "",
    "linkedin": {"email": "", "password": ""},
    "linkedin_cookies": "",
    "foundit": {"email": "", "password": ""},
    "foundit_cookies": "",
    "internshala": {"email": "", "password": ""},
    "naukri": {"email": "", "password": ""},
    "unstop": {"email": "", "password": ""},
    "wellfound": {"email": "", "password": ""},
    "keywords": [],
    "locations": [],
    "employment_types": [],
    "work_mode": "Remote",
    "min_stipend": 0,
    "match_threshold": 60,
    "fit_gate_enabled": False,
    "role_agents": [],
    "profile": {},
    "autofill": {},
    "cover_letter": "",
    "omniroute_api_key": os.environ.get("OMNIROUTE_API_KEY", ""),
    "omniroute_base_url": os.environ.get("OMNIROUTE_BASE_URL", "http://localhost:20128/v1"),
    "omniroute_model": os.environ.get("OMNIROUTE_MODEL", "job-apply-combo"),
}
