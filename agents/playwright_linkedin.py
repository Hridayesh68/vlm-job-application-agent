"""
Playwright Firefox LinkedIn Easy Apply Agent
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Replaces Selenium + undetected-chromedriver for Phase 1 to eliminate Chrome
driver mismatches and minimize HTTP 429 blocks.

Features:
  - Injects saved LinkedIn cookies (`li_at`, etc.) into Playwright Firefox context.
  - Searches via `/jobs/collections/recommended/`, `/jobs/collections/easy-apply/`,
    and `/jobs/search/?keywords=...&f_AL=true` with human-like pacing.
  - Fills Easy Apply forms using profile/CV data + `answer_bank.lookup_or_generate`
    (OmniRoute) + `resume_path` upload + Playwright Set-of-Mark VLM fallback.
  - Reports every application via `backend.services.apply_decision.report_job`
    so it appears in the web app UI and SQLite `applications` table.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Set

from playwright.sync_api import sync_playwright

import answer_bank
import applied_csv
import llm_router
from som_vlm_fallback import SOM_INJECT_JS, SOM_CLEANUP_JS, _parse_actions

_SAMESITE_MAP = {
    "no_restriction": "None",
    "none": "None",
    "lax": "Lax",
    "strict": "Strict",
}


def _to_playwright_cookies(cookies_json: str) -> List[Dict[str, Any]]:
    try:
        raw = json.loads(cookies_json or "[]")
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for c in raw:
        if not isinstance(c, dict) or not c.get("name") or c.get("value") is None:
            continue
        dom = str(c.get("domain") or ".linkedin.com")
        if "linkedin.com" in dom.lower():
            dom = ".linkedin.com"
        ck: Dict[str, Any] = {
            "name": str(c["name"]),
            "value": str(c["value"]),
            "domain": dom,
            "path": str(c.get("path") or "/"),
            "secure": bool(c.get("secure", True)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        ss = str(c.get("sameSite") or "").strip().lower()
        if ss in _SAMESITE_MAP:
            ck["sameSite"] = _SAMESITE_MAP[ss]
        exp = c.get("expirationDate") or c.get("expiry")
        if isinstance(exp, (int, float)) and exp > 0 and not c.get("session"):
            ck["expires"] = int(exp)
        out.append(ck)
    return out


def _playwright_som_step(page, config: Dict[str, Any], goal: str, *, max_steps: int = 3) -> bool:
    """Run Set-of-Mark VLM reasoning directly in Playwright (zero hardcoded selectors)."""
    creds = config.get("linkedin") or {}
    profile_ctx = {
        "name": config.get("name", ""),
        "email": creds.get("email") or config.get("email", ""),
        "phone": config.get("phone", ""),
        "has_password": bool(creds.get("password")),
        "resume_path": config.get("resume_path", ""),
    }
    for _ in range(max_steps):
        try:
            meta = page.evaluate(SOM_INJECT_JS) or []
            png = page.screenshot()
        except Exception as e:
            print(f"  [Playwright-SoM] Capture error: {e}", flush=True)
            return False
        finally:
            try:
                page.evaluate(SOM_CLEANUP_JS)
            except Exception:
                pass

        prompt = (
            f"Goal: {goal}\n"
            f"Candidate context: {json.dumps(profile_ctx)}\n"
            f"Tagged elements: {json.dumps(meta[:60])}\n"
            "If you need to type the LinkedIn password, use the literal placeholder \"__LINKEDIN_PASSWORD__\".\n"
            "Return ONLY a JSON array of actions using numeric [id] tags, e.g. "
            '[{"action":"fill","id":3,"value":"..."},{"action":"click","id":5}] or [{"action":"done"}].'
        )
        raw = llm_router.generate_vision(prompt, png, max_tokens=350, temperature=0.1)
        actions = _parse_actions(raw or "")
        if not actions:
            return False
        for act in actions:
            kind = str(act.get("action", "")).lower()
            if kind == "done":
                return True
            if kind == "scroll":
                page.mouse.wheel(0, 500)
                continue
            sid = act.get("id")
            if sid is None:
                continue
            loc = page.locator(f'[data-som-id="{sid}"]').first
            try:
                if kind == "fill":
                    val = str(act.get("value", ""))
                    if val == "__LINKEDIN_PASSWORD__":
                        val = str(creds.get("password") or "")
                    loc.fill(val)
                elif kind == "click":
                    loc.click()
                elif kind == "upload" and config.get("resume_path"):
                    loc.set_input_files(str(config["resume_path"]))
            except Exception as e:
                print(f"  [Playwright-SoM] Action {kind} on [{sid}] failed: {e}", flush=True)
        time.sleep(2)
    return False


def _fill_easy_apply_modal(page, config: Dict[str, Any], job_title: str) -> bool:
    """Walk up to 8 steps of a LinkedIn Easy Apply modal. Returns True if submitted."""
    resume_path = str(config.get("resume_path") or "")
    phone = str(config.get("phone") or (config.get("profile") or {}).get("phone") or "")
    email = str(config.get("email") or (config.get("profile") or {}).get("email") or "")
    name = str(config.get("name") or (config.get("profile") or {}).get("full_name") or "")
    uploaded_cv = False

    for step in range(8):
        time.sleep(1.5)
        modal = page.locator("div.jobs-easy-apply-modal, div.artdeco-modal[role='dialog'], div[role='dialog']").first
        if modal.count() == 0:
            break
        print(f"  [Playwright-LinkedIn] 📝 Easy Apply step {step + 1}/8 for '{job_title}'", flush=True)

        # 1. Force-upload the website's uploaded CV instead of LinkedIn's old pre-selected CV
        if not uploaded_cv and resume_path and Path(resume_path).is_file():
            try:
                up_btn = modal.locator("label:has-text('Upload resume'), button:has-text('Upload resume'), span:has-text('Upload resume')").first
                if up_btn.count() > 0 and up_btn.is_visible():
                    up_btn.click(timeout=3000)
                    time.sleep(0.5)
            except Exception:
                pass
            file_inputs = modal.locator("input[type='file']")
            for i in range(file_inputs.count()):
                try:
                    file_inputs.nth(i).set_input_files(resume_path)
                    uploaded_cv = True
                    print(f"  [Playwright-LinkedIn] 📄 Uploaded CV: {Path(resume_path).name}", flush=True)
                    time.sleep(1.5)
                    break
                except Exception:
                    pass

        # 2. Fill visible text/number/email/tel inputs & textareas
        inputs = modal.locator("input:not([type='hidden']):not([type='file']):not([type='radio']):not([type='checkbox']), textarea")
        for i in range(inputs.count()):
            inp = inputs.nth(i)
            try:
                if not inp.is_visible():
                    continue
                cur = (inp.input_value() or "").strip()
                if cur:
                    continue
                aria = (inp.get_attribute("aria-label") or inp.get_attribute("placeholder") or inp.get_attribute("name") or "").lower()
                val = ""
                if "phone" in aria or "mobile" in aria:
                    val = phone
                elif "email" in aria:
                    val = email
                elif "name" in aria:
                    val = name
                else:
                    val = answer_bank.lookup_or_generate(
                        aria or f"Question in {job_title}",
                        config,
                        job_profile=job_title,
                    ) or ""
                if val:
                    inp.fill(str(val)[:500])
            except Exception:
                pass

        # 3. Handle <select> dropdowns
        selects = modal.locator("select")
        for i in range(selects.count()):
            sel = selects.nth(i)
            try:
                if not sel.is_visible():
                    continue
                cur = (sel.input_value() or "").strip().lower()
                if cur and cur not in ("select an option", ""):
                    continue
                opts = sel.locator("option")
                if opts.count() > 1:
                    first_valid = opts.nth(1).get_attribute("value")
                    if first_valid:
                        sel.select_option(first_valid)
            except Exception:
                pass

        # 4. Check if Submit / Review / Next button is present
        submit_btn = modal.locator("button:has-text('Submit application'), button[aria-label*='Submit application']").first
        if submit_btn.count() > 0 and submit_btn.is_visible():
            if os.environ.get("JOBAGENT_DRY_RUN") == "1":
                print(f"  [Playwright-LinkedIn] 🧪 DRY_RUN: Ready to submit '{job_title}'", flush=True)
                return False
            submit_btn.click()
            time.sleep(2.5)
            print(f"  [Playwright-LinkedIn] ✅ Submitted: {job_title}", flush=True)
            return True

        next_btn = modal.locator("button:has-text('Next'), button:has-text('Review'), button[aria-label*='Continue'], button[aria-label*='Review']").first
        if next_btn.count() > 0 and next_btn.is_visible():
            next_btn.click()
            continue

        # 5. SoM VLM fallback if modal is stuck
        print("  [Playwright-LinkedIn] 🧠 Using Set-of-Mark VLM for Easy Apply step...", flush=True)
        if _playwright_som_step(
            page,
            config,
            f"Complete this LinkedIn Easy Apply step for '{job_title}': fill any empty required fields, upload resume if asked, and click Next, Review, or Submit application.",
            max_steps=2,
        ):
            return True
        break

    # Close stuck modal
    try:
        close_btn = page.locator("button[aria-label='Dismiss']").first
        if close_btn.count() > 0:
            close_btn.click()
            time.sleep(0.5)
            discard = page.locator("button:has-text('Discard')").first
            if discard.count() > 0:
                discard.click()
    except Exception:
        pass
    return False


def run_playwright_linkedin(config: Dict[str, Any], applied_urls: Set[str]) -> int:
    """Run Phase 1 (LinkedIn Easy Apply) in Playwright Chrome until max_jobs (default 20)."""
    cookies_json = str(config.get("linkedin_cookies") or "")
    creds = config.get("linkedin") or {}
    max_jobs = max(int(config.get("max_jobs_per_day") or 20), 20)
    keywords = config.get("keywords") or ["AI ML Engineer", "Software Engineer", "Machine Learning Engineer"]
    headless = bool(config.get("headless", False))
    applied_count = 0

    # Merge CSV dedup history so we never apply to the same job twice
    applied_urls = {applied_csv.normalize_url(u) for u in applied_urls if u} | applied_csv.load_applied_urls()

    pw_cookies = _to_playwright_cookies(cookies_json)
    if not pw_cookies and not (creds.get("email") and creds.get("password")):
        print("  [Playwright-LinkedIn] ❌ No LinkedIn cookies or credentials configured.", flush=True)
        return 0

    profile_dir = str(Path("chrome_profile_pw_linkedin").resolve())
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
            if pw_cookies:
                context.add_cookies(pw_cookies)
                print(f"  [Playwright-LinkedIn] 🍪 Injected {len(pw_cookies)} cookies into Chrome.", flush=True)

            page = context.pages[0] if context.pages else context.new_page()
            feed_resp = page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=30000)
            time.sleep(3)
            feed_status = feed_resp.status if feed_resp else 200

            if feed_status == 429 or "login" in page.url.lower() or "authwall" in page.url.lower():
                context.clear_cookies()
                page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded", timeout=30000)
                time.sleep(2)
                # Use Set-of-Mark VLM to handle any login layout dynamically without brittle selectors
                _playwright_som_step(
                    page,
                    config,
                    "Sign in to LinkedIn using the candidate's email and __LINKEDIN_PASSWORD__, then click Sign in.",
                    max_steps=3,
                )
                time.sleep(3)
                if not any(x in page.url.lower() for x in ("/feed", "/jobs", "/mynetwork")):
                    print("  [Playwright-LinkedIn] 🔐 Waiting up to 90s for sign-in / verification in open Firefox window...", flush=True)
                    deadline = time.time() + 90
                    while time.time() < deadline:
                        if any(x in page.url.lower() for x in ("/feed", "/jobs", "/mynetwork")):
                            break
                        time.sleep(2)
                    if not any(x in page.url.lower() for x in ("/feed", "/jobs", "/mynetwork")):
                        print(f"  [Playwright-LinkedIn] ❌ Login not completed within 90s (URL: {page.url}).", flush=True)
                        return 0

            print(f"🚀 [Playwright-LinkedIn] Logged into LinkedIn in visible Chrome! URL: {page.url[:80]}", flush=True)

            import urllib.parse as _up
            candidate_urls: List[str] = [
                "https://www.linkedin.com/jobs/collections/easy-apply/",
                "https://www.linkedin.com/jobs/collections/recommended/",
            ]
            for kw in keywords[:4]:
                kw_q = _up.quote(str(kw), safe="")
                for start in (0, 25, 50):
                    candidate_urls.append(f"https://www.linkedin.com/jobs/search/?keywords={kw_q}&f_AL=true&start={start}")
            candidate_urls.append("https://www.linkedin.com/jobs/")

            for url in candidate_urls:
                if applied_count >= max_jobs:
                    break
                print(f"🔍 [Playwright-LinkedIn] Opening {url} ({applied_count}/{max_jobs} applied)", flush=True)
                try:
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    continue
                time.sleep(4)
                status = resp.status if resp else 200
                body_txt = ""
                try:
                    body_txt = page.inner_text("body")[:500]
                except Exception:
                    pass
                if status == 429 or "HTTP ERROR 429" in body_txt or "isn’t working" in body_txt:
                    print(f"  [Playwright-LinkedIn] ⚠️ HTTP {status} on {url} — skipping to next URL", flush=True)
                    time.sleep(3)
                    continue

                # Scroll to trigger lazy-loaded job cards
                for _ in range(3):
                    try:
                        page.mouse.wheel(0, 700)
                        time.sleep(1)
                    except Exception:
                        break

                cards = page.locator(
                    "li[data-occludable-job-id], div[data-job-id], "
                    "li.scaffold-layout__list-item, li.jobs-search-results__list-item, "
                    "div.job-card-container, a[href*='/jobs/view/']"
                )
                total = min(cards.count(), 25)
                print(f"✅ [Playwright-LinkedIn] Loaded {page.url[:70]} — found {total} job cards.", flush=True)

                for idx in range(total):
                    if applied_count >= max_jobs:
                        break
                    try:
                        # Re-query cards on the list page and click cleanly
                        card = cards.nth(idx)
                        card.scroll_into_view_if_needed(timeout=5000)
                        card.click(timeout=5000, force=True)
                        time.sleep(2)

                        job_url = applied_csv.normalize_url(page.url)
                        if not job_url or job_url in applied_urls:
                            if "/jobs/view/" in page.url:
                                page.go_back(wait_until="domcontentloaded", timeout=15000)
                                time.sleep(1.5)
                            continue
                        title = "LinkedIn Role"
                        try:
                            title = page.locator("h1, h2.t-24").first.inner_text().strip()[:120]
                        except Exception:
                            pass

                        easy_btn = page.locator(
                            "button.jobs-apply-button:has-text('Easy Apply'), "
                            "button[aria-label*='Easy Apply'], "
                            "button:has-text('Easy Apply')"
                        ).first
                        if easy_btn.count() == 0 or not easy_btn.is_visible():
                            if "/jobs/view/" in page.url:
                                page.go_back(wait_until="domcontentloaded", timeout=15000)
                                time.sleep(1.5)
                            continue

                        print(f"🚀 [Playwright-LinkedIn] Clicking Easy Apply ({applied_count + 1}/{max_jobs}): {title}", flush=True)
                        easy_btn.click(timeout=5000)
                        time.sleep(1.5)
                        if _fill_easy_apply_modal(page, config, title):
                            applied_urls.add(job_url)
                            applied_count += 1
                            applied_csv.record_applied("linkedin", title, "LinkedIn", job_url, "applied")
                            try:
                                from backend.services.apply_decision import report_job
                                report_job(config, "applied", title=title, company="LinkedIn", url=job_url)
                            except Exception:
                                pass
                        # Backtrack if clicking the card navigated away from the search list
                        if "/jobs/view/" in page.url:
                            page.go_back(wait_until="domcontentloaded", timeout=15000)
                            time.sleep(1.5)
                    except Exception as e:
                        print(f"  [Playwright-LinkedIn] ⚠️ Card {idx} error: {e}", flush=True)
                        try:
                            if "/jobs/view/" in page.url:
                                page.go_back(wait_until="domcontentloaded", timeout=15000)
                                time.sleep(1.5)
                        except Exception:
                            pass
                        continue
        finally:
            context.close()

    return applied_count
