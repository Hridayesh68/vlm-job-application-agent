"""
Profile-Scoped AI Answer Bank (SQLite)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Caches AI-generated answers for Google Forms and ATS questions keyed by
`(question_hash, job_profile)` so answers are automatically reused whenever
the same question appears for the exact same job profile in the future.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_DB_PATH = Path(os.environ.get("ANSWER_BANK_DB", "data/answer_bank.db"))


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())).strip()


def _question_hash(question: str) -> str:
    return hashlib.sha256(_normalize(question).encode("utf-8")).hexdigest()[:24]


def _profile_key(job_profile: str) -> str:
    norm = _normalize(job_profile)
    return norm if norm else "default"


def _connect(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS answers (
            question_hash TEXT NOT NULL,
            job_profile   TEXT NOT NULL,
            question_text TEXT NOT NULL,
            answer_text   TEXT NOT NULL,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (question_hash, job_profile)
        )
        """
    )
    conn.commit()
    return conn


def get_cached_answer(question: str, job_profile: str = "", db_path: Path = DEFAULT_DB_PATH) -> Optional[str]:
    qh = _question_hash(question)
    pk = _profile_key(job_profile)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT answer_text FROM answers WHERE question_hash = ? AND job_profile = ?",
            (qh, pk),
        ).fetchone()
    return row[0] if row else None


def save_answer(question: str, answer: str, job_profile: str = "", db_path: Path = DEFAULT_DB_PATH) -> None:
    if not question or not answer:
        return
    qh = _question_hash(question)
    pk = _profile_key(job_profile)
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO answers (question_hash, job_profile, question_text, answer_text)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(question_hash, job_profile) DO UPDATE SET
                answer_text = excluded.answer_text,
                created_at  = CURRENT_TIMESTAMP
            """,
            (qh, pk, question[:500], answer.strip()),
        )
        conn.commit()


def lookup_or_generate(
    question: str,
    config: Dict[str, Any],
    *,
    job_profile: str = "",
    db_path: Path = DEFAULT_DB_PATH,
) -> Optional[str]:
    """Return a cached answer for `(question, job_profile)`, or generate one via
    OmniRoute using the user's CV + profile details and cache it for future reuse."""
    cached = get_cached_answer(question, job_profile=job_profile, db_path=db_path)
    if cached:
        return cached

    try:
        import llm_router
    except ImportError:
        return None

    profile = config.get("profile") or {}
    context_lines = [
        f"Name: {config.get('name') or profile.get('full_name') or ''}",
        f"Email: {config.get('email') or profile.get('email') or ''}",
        f"Phone: {config.get('phone') or profile.get('phone') or ''}",
        f"Target Role/Profile: {job_profile or ', '.join(config.get('keywords') or [])}",
        f"Skills: {', '.join(profile.get('skills') or [])}",
        f"Summary/CV: {str(profile.get('summary') or profile.get('raw_text') or '')[:1500]}",
    ]
    prompt = (
        "You are filling a job application form on behalf of the candidate.\n"
        "Use the candidate details below. Answer concisely and directly (no markdown, no explanation).\n\n"
        + "\n".join(context_lines)
        + f"\n\nForm Question: {question}\nAnswer:"
    )
    answer = llm_router.generate(prompt, role="form_fill", config=config, max_tokens=200, temperature=0.2)
    if answer:
        save_answer(question, answer, job_profile=job_profile, db_path=db_path)
    return answer
