"""
CV Match Scorer — Fast, Transparent Relevance Gate (0–100)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Scores every job posting against the candidate's uploaded CV/profile before
applying so unrelated roles (e.g., VMC Programmer, PhD Positions, Civil/BIM,
Sales, MIS Executive, or Senior 5–8+ yr roles) are automatically skipped.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List

# Domains completely unrelated to Software / AI / ML / Data Engineering
HARD_REJECT_PATTERNS = (
    r"\bvmc\b", r"\bcnc\b", r"\bmechanical\b", r"\bcivil\b", r"\bstructural\b",
    r"\bbim\b", r"\bautocad\b", r"\bphd\s+position", r"\bmis\s+executive\b",
    r"\btelecaller\b", r"\bbpo\b", r"\bcall\s+center\b", r"\baccountant\b",
    r"\bchartered\s+accountant\b", r"\bhr\s+recruiter\b", r"\btalent\s+acquisition\b",
    r"\bnurse\b", r"\bpharmacist\b", r"\bfield\s+sales\b", r"\bbusiness\s+development\b",
    r"\bgraphic\s+design", r"\bvideo\s+editor\b", r"\bcontent\s+writer\b",
    r"\bdigital\s+marketing\b", r"\bseo\s+executive\b", r"\bcustomer\s+support\b",
)

# Seniority markers that should be rejected for Fresher / Entry / 0–2 yr profiles
SENIOR_REJECT_PATTERNS = (
    r"\bsde\s*[34]\b", r"\bstaff\s+engineer\b", r"\bprincipal\b",
    r"\bdirector\b", r"\bvp\b", r"\bhead\s+of\b", r"\barchitect\b",
    r"\b[5-9]\s*[-–+to]+\s*\d*\s*(?:yrs?|years?)\b",
    r"\b1\d\s*[-–+to]*\s*\d*\s*(?:yrs?|years?)\b",
)

CORE_TECH_TITLE_TERMS = (
    "game", "unity", "unreal", "3d", "gameplay", "game design", "level design",
    "level designer", "game artist", "technical artist", "graphics", "shader",
    "vfx", "animation", "animator", "xr", "vr", "ar", "metaverse", "blender", "c#", "c++",
    "software", "software development", "ai", "ml", "machine learning", "deep learning",
    "data scien", "genai", "gen ai", "agentic", "llm", "nlp", "computer vision",
    "python", "full stack", "fullstack", "backend", "frontend", "web developer",
    "web development", "sde", "developer", "engineer", "programmer", "fastapi", "react", "node",
)

ENTRY_TERMS = ("intern", "fresher", "trainee", "graduate", "junior", "entry", "0 to 1", "0-1", "0-2", "0 to 2")


@dataclass
class MatchResult:
    score: int
    apply: bool
    reason: str
    matched_skills: List[str]


def _extract_cv_skills(config: Dict[str, Any]) -> List[str]:
    profile = config.get("profile") or {}
    autofill = config.get("autofill") or {}
    raw_skills = profile.get("skills") or autofill.get("skills") or []
    if isinstance(raw_skills, str):
        raw_skills = [s.strip() for s in raw_skills.split(",") if s.strip()]
    skills = [str(s).strip().lower() for s in raw_skills if str(s).strip()]
    if not skills:
        skills = [
            "python", "fastapi", "react", "javascript", "node.js", "sql",
            "postgresql", "mongodb", "scikit-learn", "numpy", "pandas",
            "playwright", "docker", "aws", "git", "c++", "java", "machine learning",
        ]
    return skills


def score_job(
    title: str,
    jd_text: str = "",
    config: Dict[str, Any] | None = None,
    *,
    threshold: int | None = None,
) -> MatchResult:
    """Return MatchResult(score 0..100, apply bool, reason, matched_skills)."""
    config = config or {}
    if threshold is None:
        try:
            threshold = int(config.get("match_threshold") or 60)
        except (TypeError, ValueError):
            threshold = 60

    title_l = (title or "").lower().strip()
    combined = f"{title_l} {(jd_text or '').lower()}"

    # 1. Hard domain veto
    for pat in HARD_REJECT_PATTERNS:
        if re.search(pat, title_l):
            return MatchResult(0, False, f"Unrelated domain in title ({pat})", [])

    # 1b. Strict CV-track isolation (never apply to non-game roles when cv_track='game')
    cv_track = str(config.get("cv_track") or "").strip().lower()
    if cv_track == "game":
        if not GAME_ROLE_PATTERN.search(title_l):
            return MatchResult(10, False, f"Skipped: non-game title '{title[:50]}' while cv_track='game'", [])
    elif cv_track == "aiml":
        if GAME_ROLE_PATTERN.search(title_l) and not AI_ROLE_PATTERN.search(title_l):
            return MatchResult(10, False, f"Skipped: game title '{title[:50]}' while cv_track='aiml'", [])

    # 2. Excessive seniority veto (for entry/fresher profiles)
    seniority_pref = str(config.get("target_seniority") or "entry").lower()
    if seniority_pref in ("intern", "entry", "fresher", "associate", ""):
        for pat in SENIOR_REJECT_PATTERNS:
            if re.search(pat, title_l):
                return MatchResult(15, False, f"Too senior for entry/fresher CV ({pat})", [])
        if re.search(r"\bsenior\b|\bsr\.?\b|\blead\b", title_l) and not any(t in title_l for t in ("intern", "junior")):
            return MatchResult(25, False, "Senior/Lead title blocked for entry/fresher CV", [])

    # 3. Title relevance (0..55 pts) — use word boundaries so 'ai'/'ar' never match 'fundraising'/'charitable'
    score = 0
    target_titles = [str(t).lower() for t in (config.get("keywords") or [])]
    title_hits = [
        t for t in CORE_TECH_TITLE_TERMS
        if re.search(r"(?:^|(?<!\w))" + re.escape(t) + r"(?:(?!\w)|$)", title_l)
    ]
    target_hits = [
        t for t in target_titles
        if t and re.search(r"(?:^|(?<!\w))" + re.escape(t) + r"(?:(?!\w)|$)", title_l)
    ]

    if target_hits:
        score += 55
    elif len(title_hits) >= 2:
        score += 50
    elif len(title_hits) == 1:
        score += 40
    else:
        return MatchResult(20, False, f"Title '{title[:60]}' does not match CV tech roles", [])

    # 4. CV skill overlap (0..35 pts)
    cv_skills = _extract_cv_skills(config)
    matched = [
        s for s in cv_skills
        if len(s) >= 2 and re.search(r"(?:^|(?<!\w))" + re.escape(s) + r"(?:(?!\w)|$)", combined)
    ]
    # Deduplicate preserving order
    matched = list(dict.fromkeys(matched))
    if matched:
        score += min(35, 12 + len(matched) * 6)
    elif jd_text and len(jd_text) > 100:
        score += 5
    else:
        # Title-only check (no JD text available yet): give neutral skill credit for strong tech title
        score += 20

    # 5. Entry/Fresher/Intern bonus (0..10 pts)
    if any(t in combined for t in ENTRY_TERMS):
        score += 10

    score = min(100, score)
    ok = score >= threshold
    reason = (
        f"Matched ({score}/100, skills={matched[:4]})"
        if ok
        else f"Score {score}/100 below threshold {threshold}"
    )
    return MatchResult(score, ok, reason, matched[:8])


GAME_ROLE_PATTERN = re.compile(
    r"\b(game|unity|unreal|3d|gameplay|blender|shader|vfx|animator|animation|xr|vr|ar|godot|level\s+design)\b",
    re.IGNORECASE,
)
AI_ROLE_PATTERN = re.compile(
    r"\b(ai|ml|machine\s+learning|deep\s+learning|data\s+scien|data\s+engineer|genai|gen\s+ai|agentic|llm|nlp|computer\s+vision)\b",
    re.IGNORECASE,
)


def select_cv_for_job(title: str, jd_text: str, config: Dict[str, Any]) -> str:
    """Strictly separate GameCV vs AI/ML CV based on cv_track / force_resume_path."""
    cfg = config or {}
    forced = str(cfg.get("force_resume_path") or "").strip()
    if forced and os.path.isfile(forced):
        return forced

    default_cv = str(cfg.get("resume_path") or "").strip()
    if not default_cv:
        return ""
    base_dir = os.path.dirname(default_cv) if os.path.isfile(default_cv) else ""
    game_cv = os.path.join(base_dir, "Hridayesh_Debsarma_Game_CV.pdf") if base_dir else ""
    aiml_cv = os.path.join(base_dir, "Hridayesh_Debsarma_AIML_CV_backup.pdf") if base_dir else ""

    cv_track = str(cfg.get("cv_track") or "").strip().lower()
    if cv_track == "game" and game_cv and os.path.isfile(game_cv):
        return game_cv
    if cv_track == "aiml" and aiml_cv and os.path.isfile(aiml_cv):
        return aiml_cv

    title_s = title or ""
    if GAME_ROLE_PATTERN.search(title_s) and game_cv and os.path.isfile(game_cv):
        return game_cv
    if AI_ROLE_PATTERN.search(title_s) and not GAME_ROLE_PATTERN.search(title_s) and aiml_cv and os.path.isfile(aiml_cv):
        return aiml_cv
    return default_cv

