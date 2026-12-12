"""
Playwright Chrome Unstop Auto-Applier (Google Auth + CV Match Gate + OmniRoute)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
- Persistent Chrome profile (`chrome_profile_pw_unstop`) keeps Google Auth active.
- If not signed in, opens Unstop login, clicks Google Auth, and waits up to 90s
  for one-time approval in the visible Chrome window.
- Scores every job/internship with `cv_match_scorer.score_job()` before applying.
- Fills registration/application fields via OmniRoute (`answer_bank`), deduplicates
  via `data/applied_jobs.csv`, and reports via `report_job`.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, Set

from playwright.sync_api import sync_playwright

import answer_bank
import applied_csv
import cv_match_scorer


def _is_logged_in(page) -> bool:
    try:
        if "auth/login" in page.url.lower():
            return False
        if page.locator("a:has-text('Login'):visible, button:has-text('Login'):visible").count() > 0:
            return False
        if page.locator("[class*='avatar'], [class*='profile'], a[href*='/u/']").count() > 0:
            return True
    except Exception:
        pass
    return False


def _ensure_login(page, email: str, password: str) -> bool:
    page.goto("https://unstop.com/", wait_until="domcontentloaded", timeout=30000)
    time.sleep(3)
    if _is_logged_in(page):
        return True

    page.goto("https://unstop.com/auth/login", wait_until="domcontentloaded", timeout=30000)
    time.sleep(3)

    if email and password and password != "GOOGLE_AUTH_ONLY" and not password.startswith("YOUR_"):
        try:
            page.locator("input[type='email']:visible, input[name='email']:visible").first.fill(email)
            page.locator("input[type='password']:visible").first.fill(password)
            page.locator("button[type='submit']:visible, button:has-text('Login'):visible").first.click()
            time.sleep(4)
            if _is_logged_in(page):
                return True
        except Exception:
            pass

    try:
        g_btn = page.locator("button:has-text('Google'):visible, a:has-text('Google'):visible").first
        if g_btn.count() > 0:
            g_btn.click(timeout=5000)
            time.sleep(3)
    except Exception:
        pass

    print("  [Playwright-Unstop] 🔐 Waiting up to 90s for Google sign-in in open Chrome window...", flush=True)
    deadline = time.time() + 90
    while time.time() < deadline:
        if _is_logged_in(page):
            return True
        time.sleep(2)
    return False


def run_playwright_unstop(config: Dict[str, Any], applied_urls: Set[str]) -> int:
    creds = config.get("unstop") or {}
    email = str(creds.get("email") or config.get("email") or "").strip()
    password = str(creds.get("password") or "").strip()
    max_jobs = max(int(config.get("max_jobs_per_day") or 20), 5)
    headless = bool(config.get("headless", False))
    applied_urls = {applied_csv.normalize_url(u) for u in applied_urls if u} | applied_csv.load_applied_urls()
    applied_count = 0

    profile_dir = str(Path("chrome_profile_pw_unstop").resolve())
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
                print("  [Playwright-Unstop] ❌ Login not completed within 90s.", flush=True)
                return 0

            print(f"🚀 [Playwright-Unstop] Logged in! Active URL: {page.url[:80]}", flush=True)

            search_urls = [
                "https://unstop.com/jobs?oppstatus=open&domain=2",
                "https://unstop.com/internships?oppstatus=open&domain=2",
            ]

            for s_url in search_urls:
                if applied_count >= max_jobs:
                    break
                print(f"🔍 [Playwright-Unstop] Searching {s_url} ({applied_count}/{max_jobs})", flush=True)
                try:
                    page.goto(s_url, wait_until="domcontentloaded", timeout=30000)
                    time.sleep(4)
                except Exception:
                    continue

                entries = page.evaluate(
                    """() => {
                    const out = [];
                    document.querySelectorAll('a[href*="/jobs/"], a[href*="/internships/"]').forEach(a => {
                        const href = a.href || a.getAttribute('href') || '';
                        const title = (a.innerText || '').trim().split('\\n')[0];
                        if (href && title && title.length > 3 && !href.endsWith('/jobs') && !href.endsWith('/internships')) {
                            out.push({href, title});
                        }
                    });
                    return out;
                }"""
                )

                seen = set()
                for item in entries[:30]:
                    if applied_count >= max_jobs:
                        break
                    job_url = applied_csv.normalize_url(item["href"])
                    if not job_url or job_url in applied_urls or job_url in seen:
                        continue
                    seen.add(job_url)

                    title = item["title"][:120]
                    pre_match = cv_match_scorer.score_job(title, "", config)
                    if not pre_match.apply:
                        print(f"  [Playwright-Unstop] ⏭️ Skipped ({pre_match.score}/100): {title} — {pre_match.reason}", flush=True)
                        continue

                    try:
                        page.goto(job_url, wait_until="domcontentloaded", timeout=25000)
                        time.sleep(3)
                        jd_snippet = (page.inner_text("body") or "")[:2500]
                        match = cv_match_scorer.score_job(title, jd_snippet, config)
                        if not match.apply:
                            print(f"  [Playwright-Unstop] ⏭️ Skipped ({match.score}/100): {title} — {match.reason}", flush=True)
                            continue
                        config["_last_fit"] = {"score": match.score, "missing": []}

                        apply_btn = page.locator("button:has-text('Apply'):visible, button:has-text('Register'):visible, a:has-text('Apply'):visible").first
                        if apply_btn.count() == 0:
                            continue
                        if os.environ.get("JOBAGENT_DRY_RUN") == "1" or config.get("dry_run"):
                            continue

                        print(f"🚀 [Playwright-Unstop] APPLYING ({applied_count + 1}/{max_jobs}): {title}", flush=True)
                        apply_btn.click(timeout=5000)
                        time.sleep(2.5)

                        # Fill any visible textareas / inputs via OmniRoute
                        inputs = page.locator("input[type='text']:visible, textarea:visible")
                        for i in range(min(inputs.count(), 5)):
                            inp = inputs.nth(i)
                            try:
                                if (inp.input_value() or "").strip():
                                    continue
                                q = inp.get_attribute("placeholder") or inp.get_attribute("aria-label") or f"Question for {title}"
                                ans = answer_bank.lookup_or_generate(q, config, job_profile=title) or "Yes"
                                inp.fill(str(ans)[:400])
                            except Exception:
                                pass

                        sub_btn = page.locator("button:has-text('Submit'):visible, button:has-text('Confirm'):visible").first
                        if sub_btn.count() > 0:
                            sub_btn.click(timeout=5000)
                            time.sleep(2.5)
                            applied_urls.add(job_url)
                            applied_count += 1
                            applied_csv.record_applied("unstop", title, "Unstop", job_url, "applied")
                            try:
                                from backend.services.apply_decision import report_job
                                report_job(config, "applied", title=title, company="Unstop", url=job_url)
                            except Exception:
                                pass
                            print(f"✅ [Playwright-Unstop] Applied ({applied_count}/{max_jobs}): {title}", flush=True)
                    except Exception as e:
                        print(f"  [Playwright-Unstop] ⚠️ Job warning: {e}", flush=True)
                        continue
        finally:
            context.close()

    return applied_count
