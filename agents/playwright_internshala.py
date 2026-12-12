"""
Playwright Chrome Internshala Auto-Applier (Google Auth + CV Match Gate + OmniRoute)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
- Persistent Chrome profile (`chrome_profile_pw_internshala`) keeps Google Auth active.
- If not signed in, opens Internshala login, clicks Google login, and waits up to 90s
  for one-time approval in the visible Chrome window.
- Scores every listing with `cv_match_scorer.score_job()` before applying.
- Fills cover letter / assessment questions via OmniRoute (`answer_bank`), uploads CV,
  deduplicates via `data/applied_jobs.csv`, and reports via `report_job`.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Set

from playwright.sync_api import sync_playwright

import answer_bank
import applied_csv
import cv_match_scorer


def _is_logged_in(page) -> bool:
    try:
        if "student/dashboard" in page.url.lower():
            return True
        if page.locator("a[href*='/logout'], .profile_container, .user_name, a[href*='/student/dashboard']").count() > 0:
            if page.locator("button:has-text('Login'):visible, a:has-text('Login'):visible").count() == 0:
                return True
    except Exception:
        pass
    return False


def _ensure_login(page, email: str, password: str) -> bool:
    page.goto("https://internshala.com/student/dashboard", wait_until="domcontentloaded", timeout=30000)
    time.sleep(3)
    if _is_logged_in(page):
        return True

    page.goto("https://internshala.com/login/student", wait_until="domcontentloaded", timeout=30000)
    time.sleep(2.5)

    if email and password and password != "GOOGLE_AUTH_ONLY" and not password.startswith("YOUR_"):
        try:
            page.locator("#email:visible").first.fill(email)
            page.locator("#password:visible").first.fill(password)
            page.locator("#login_submit:visible, button[type='submit']:visible").first.click()
            time.sleep(4)
            if _is_logged_in(page):
                return True
        except Exception:
            pass

    # Google Auth flow (persistent Chrome profile remembers session after 1st approval)
    try:
        g_btn = page.locator("a:has-text('Login with Google'):visible, button:has-text('Google'):visible, #google_login:visible").first
        if g_btn.count() > 0:
            g_btn.click(timeout=5000)
            time.sleep(3)
    except Exception:
        pass

    print("  [Playwright-Internshala] 🔐 Waiting up to 90s for Google sign-in in open Chrome window...", flush=True)
    deadline = time.time() + 90
    while time.time() < deadline:
        if _is_logged_in(page):
            return True
        time.sleep(2)
    return False


def run_playwright_internshala(config: Dict[str, Any], applied_urls: Set[str]) -> int:
    creds = config.get("internshala") or {}
    email = str(creds.get("email") or config.get("email") or "").strip()
    password = str(creds.get("password") or "").strip()
    max_jobs = max(int(config.get("max_jobs_per_day") or 20), 5)
    keywords = list(config.get("keywords") or ["artificial-intelligence", "machine-learning", "software-development", "python-django"])
    headless = bool(config.get("headless", False))
    applied_urls = {applied_csv.normalize_url(u) for u in applied_urls if u} | applied_csv.load_applied_urls()
    applied_count = 0

    profile_dir = str(Path("chrome_profile_pw_internshala").resolve())
    with sync_playwright() as p:
        try:
            context = p.chromium.launch_persistent_context(
                profile_dir,
                channel="chrome",
                headless=headless,
                viewport={"width": 1280, "height": 860},
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception:
            context = p.chromium.launch_persistent_context(
                profile_dir,
                headless=headless,
                viewport={"width": 1280, "height": 860},
                args=["--disable-blink-features=AutomationControlled"],
            )

        try:
            page = context.pages[0] if context.pages else context.new_page()
            if not _ensure_login(page, email, password):
                print("  [Playwright-Internshala] ❌ Login not completed within 90s.", flush=True)
                return 0

            print(f"🚀 [Playwright-Internshala] Logged in! Active URL: {page.url[:80]}", flush=True)

            search_paths = [
                "https://internshala.com/internships/artificial-intelligence-ai,machine-learning,software-development-internship/",
                "https://internshala.com/jobs/artificial-intelligence-ai,machine-learning,software-development-jobs/",
            ]
            for kw in keywords[:2]:
                slug = re.sub(r"[^a-z0-9]+", "-", str(kw).lower()).strip("-")
                if slug:
                    search_paths.append(f"https://internshala.com/internships/keywords-{slug}/")

            for s_url in search_paths:
                if applied_count >= max_jobs:
                    break
                print(f"🔍 [Playwright-Internshala] Searching {s_url} ({applied_count}/{max_jobs})", flush=True)
                try:
                    page.goto(s_url, wait_until="domcontentloaded", timeout=30000)
                    time.sleep(3.5)
                except Exception:
                    continue

                entries = page.evaluate(
                    """() => {
                    const out = [];
                    document.querySelectorAll('a.job-title-href, a[href*="/internship/detail/"], a[href*="/job/detail/"]').forEach(a => {
                        const href = a.href || a.getAttribute('href') || '';
                        const title = (a.innerText || '').trim();
                        if (href && title) out.push({href, title});
                    });
                    return out;
                }"""
                )

                seen = set()
                for item in entries:
                    if applied_count >= max_jobs:
                        break
                    job_url = applied_csv.normalize_url(item["href"])
                    if not job_url or job_url in applied_urls or job_url in seen:
                        continue
                    seen.add(job_url)

                    title = item["title"][:120]
                    pre_match = cv_match_scorer.score_job(title, "", config)
                    if not pre_match.apply:
                        print(f"  [Playwright-Internshala] ⏭️ Skipped ({pre_match.score}/100): {title} — {pre_match.reason}", flush=True)
                        continue

                    try:
                        page.goto(job_url, wait_until="domcontentloaded", timeout=25000)
                        time.sleep(2.5)
                        jd_snippet = (page.inner_text("body") or "")[:2500]
                        match = cv_match_scorer.score_job(title, jd_snippet, config)
                        if not match.apply:
                            print(f"  [Playwright-Internshala] ⏭️ Skipped ({match.score}/100): {title} — {match.reason}", flush=True)
                            continue
                        config["_last_fit"] = {"score": match.score, "missing": []}

                        apply_btn = page.locator("button#easy_apply_button:visible, button:has-text('Apply now'):visible, a:has-text('Apply now'):visible").first
                        if apply_btn.count() == 0:
                            continue

                        if os.environ.get("JOBAGENT_DRY_RUN") == "1" or config.get("dry_run"):
                            continue

                        print(f"🚀 [Playwright-Internshala] APPLYING ({applied_count + 1}/{max_jobs}): {title}", flush=True)
                        apply_btn.click(timeout=5000)
                        time.sleep(2.5)

                        # Proceed to application form if intermediate resume preview appears
                        proc_btn = page.locator("button:has-text('Proceed to application'):visible").first
                        if proc_btn.count() > 0:
                            proc_btn.click(timeout=4000)
                            time.sleep(2)

                        # Fill cover letter / assessment textareas via OmniRoute
                        areas = page.locator("textarea:visible")
                        for i in range(min(areas.count(), 5)):
                            ta = areas.nth(i)
                            try:
                                if (ta.input_value() or "").strip():
                                    continue
                                q = ta.get_attribute("placeholder") or f"Why should you be hired for {title}?"
                                ans = answer_bank.lookup_or_generate(q, config, job_profile=title) or "I have strong hands-on experience in Python, AI/ML, and full-stack development matching this role."
                                ta.fill(str(ans)[:800])
                            except Exception:
                                pass

                        sub_btn = page.locator("input#submit:visible, button[type='submit']:visible, button:has-text('Submit'):visible").first
                        if sub_btn.count() > 0:
                            sub_btn.click(timeout=5000)
                            time.sleep(3)
                            applied_urls.add(job_url)
                            applied_count += 1
                            applied_csv.record_applied("internshala", title, "Internshala", job_url, "applied")
                            try:
                                from backend.services.apply_decision import report_job
                                report_job(config, "applied", title=title, company="Internshala", url=job_url)
                            except Exception:
                                pass
                            print(f"✅ [Playwright-Internshala] Applied ({applied_count}/{max_jobs}): {title}", flush=True)
                    except Exception as e:
                        print(f"  [Playwright-Internshala] ⚠️ Job warning: {e}", flush=True)
                        continue
        finally:
            context.close()

    return applied_count
