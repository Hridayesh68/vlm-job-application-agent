"""
Playwright Chrome Internshala Auto-Applier (Google Auth + CV Match Gate + OmniRoute)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
- Persistent Chrome profile (`chrome_profile_pw_internshala`) keeps Google Auth active.
- Accurately verifies authenticated student state (avoiding false positives when
  `/student/dashboard` renders an inline Login / Register prompt while logged out).
- Dismisses blocking `.subscription_alert` / `.modal-backdrop` overlays on detail pages.
- Scores every listing with `cv_match_scorer.score_job()` before applying.
- Fills cover letter / availability radios / assessment questions via OmniRoute
  (`answer_bank`), uploads CV PDF when file input is present, verifies submission,
  deduplicates via `data/applied_jobs.csv`, and reports via `report_job`.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Set

from playwright.sync_api import sync_playwright

import answer_bank
import applied_csv
import cv_match_scorer
import email_verifier


def _is_logged_in(page) -> bool:
    """Return True only when authenticated student chrome is present and no login prompt is shown."""
    try:
        url_l = (page.url or "").lower()
        if "/login" in url_l or "/registration/" in url_l:
            return False
        # Logged-out pages (even at /student/dashboard) render visible Login / Register forms
        if page.locator(
            "#login-modal:visible, form#login-form:visible, "
            "a:has-text('Login with Google'):visible, "
            "button:has-text('Login'):visible, a.login_cta:visible"
        ).count() > 0:
            return False
        if page.locator(
            "a[href*='/logout'], .profile_container, #header_profile_nav, "
            ".navbar-user-profile, a[href*='/student/applications'], a[href*='/chat']"
        ).count() > 0:
            return True
    except Exception:
        pass
    return False


def _dismiss_popups(page) -> None:
    """Close Internshala subscription alerts, push modals, and leftover modal backdrops."""
    try:
        page.evaluate(
            """() => {
            document.querySelectorAll(
                '.subscription_alert .close, .subscription_alert [data-dismiss="modal"], ' +
                '#push_notification_modal .close, #close_popup, .modal.subscription_alert button.close'
            ).forEach(el => { try { el.click(); } catch (_) {} });
            document.querySelectorAll('.modal.subscription_alert').forEach(m => m.remove());
            if (!document.querySelector('.modal.show:not(.subscription_alert)')) {
                document.querySelectorAll('.modal-backdrop').forEach(b => b.remove());
                document.body.classList.remove('modal-open');
            }
        }"""
        )
    except Exception:
        pass


def _safe_click(page, locator, timeout: int = 5000) -> bool:
    try:
        if locator.count() == 0:
            return False
        target = locator.first
        try:
            target.scroll_into_view_if_needed(timeout=2500)
        except Exception:
            pass
        try:
            target.click(timeout=timeout)
            return True
        except Exception:
            target.evaluate("el => el.click()")
            return True
    except Exception:
        return False


def _ensure_login(page, email: str, password: str, wait_seconds: int = 90) -> bool:
    page.goto("https://internshala.com/student/dashboard", wait_until="load", timeout=30000)
    time.sleep(3)
    if _is_logged_in(page):
        return True

    page.goto("https://internshala.com/login/student", wait_until="load", timeout=30000)
    time.sleep(3)

    if email and password and password != "GOOGLE_AUTH_ONLY" and not password.startswith("YOUR_"):
        try:
            page.locator("input#email:visible, input#modal_email:visible, input[name='email']:visible").first.fill(email)
            page.locator("input#password:visible, input#modal_password:visible, input[type='password']:visible").first.fill(password)
            time.sleep(0.8)
            _safe_click(page, page.locator("button#login_submit:visible, button#modal_login_submit:visible, button[type='submit']:visible"))
            time.sleep(5)
            if _is_logged_in(page):
                return True
        except Exception:
            pass

    # Google Auth flow (persistent Chrome profile remembers session after 1st approval)
    try:
        g_btn = page.locator(
            "#google_button_container:visible, a:has-text('Login with Google'):visible, "
            "a[href*='google']:has-text('Google'):visible, button:has-text('Google'):visible"
        )
        _safe_click(page, g_btn, timeout=5000)
        time.sleep(3)
    except Exception:
        pass

    print(
        f"  [Playwright-Internshala] 🔐 Not signed in yet — waiting up to {wait_seconds}s for Google/student sign-in in the open Chrome window...",
        flush=True,
    )
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        for pg in page.context.pages:
            if _is_logged_in(pg):
                return True
        time.sleep(2)
    return False


def _build_search_paths(keywords: List[str]) -> List[str]:
    slugs: List[str] = []
    kw_joined = " ".join(str(k).lower() for k in keywords)
    if any(t in kw_joined for t in ("game", "unity", "unreal", "3d", "blender", "gameplay")):
        slugs.extend(["game-development", "unity", "3d-printing", "animation"])
    for kw in keywords[:5]:
        slug = re.sub(r"[^a-z0-9]+", "-", str(kw).lower()).strip("-")
        if slug and slug not in slugs:
            slugs.append(slug)
    if not slugs:
        slugs = ["game-development", "software-development"]

    paths: List[str] = []
    if "game-development" in slugs:
        paths.append("https://internshala.com/internships/game-development-internship/")
        paths.append("https://internshala.com/jobs/game-development-jobs/")
    for slug in slugs[:5]:
        u_int = f"https://internshala.com/internships/keywords-{slug}/"
        u_job = f"https://internshala.com/jobs/keywords-{slug}/"
        if u_int not in paths:
            paths.append(u_int)
        if u_job not in paths:
            paths.append(u_job)
    return paths


def _extract_company_from_page(page, fallback: str = "Internshala") -> str:
    try:
        comp = page.evaluate(
            """() => {
            const el = document.querySelector('.company_name a, .company_name, .heading_6.company_name');
            return el ? el.innerText.trim() : '';
        }"""
        )
        if comp:
            return comp[:100]
    except Exception:
        pass
    return fallback


def _internshala_submitted(page) -> bool:
    url_l = (page.url or "").lower()
    if any(k in url_l for k in ("/student/interstitial", "/student/applications", "application_submitted")):
        return True
    try:
        body = (page.inner_text("body") or "").lower()
        if any(
            p in body
            for p in (
                "application submitted",
                "your application has been submitted",
                "you have already applied",
                "already applied",
            )
        ):
            return True
    except Exception:
        pass
    return False


def run_playwright_internshala(config: Dict[str, Any], applied_urls: Set[str]) -> int:
    creds = config.get("internshala") or {}
    email = str(creds.get("email") or config.get("email") or "").strip()
    password = str(creds.get("password") or "").strip()
    max_jobs = max(int(config.get("max_jobs_per_day") or 20), 5)
    keywords = list(config.get("keywords") or ["Game Development", "Unity Developer", "Unreal Engine", "Software Engineer"])
    headless = bool(config.get("headless", False))
    resume_path = str(config.get("resume_path") or "").strip()
    login_wait = int(config.get("login_wait_seconds") or 90)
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
            if not _ensure_login(page, email, password, wait_seconds=login_wait):
                print("  [Playwright-Internshala] ❌ Login not completed — sign into Internshala once in the Chrome window.", flush=True)
                return 0

            print(f"🚀 [Playwright-Internshala] Logged in! Active URL: {page.url[:80]}", flush=True)
            search_paths = _build_search_paths(keywords)

            for s_url in search_paths:
                if applied_count >= max_jobs:
                    break
                print(f"🔍 [Playwright-Internshala] Searching {s_url} ({applied_count}/{max_jobs})", flush=True)
                try:
                    page.goto(s_url, wait_until="domcontentloaded", timeout=30000)
                    time.sleep(3.0)
                    _dismiss_popups(page)
                except Exception:
                    continue

                entries = page.evaluate(
                    """() => {
                    const out = [];
                    document.querySelectorAll('a.job-title-href, a[href*="/internship/detail/"], a[href*="/job/detail/"]').forEach(a => {
                        const card = a.closest('.individual_internship, .internship_meta, [id^="individual_internship_"]');
                        if (card && (card.querySelector('.pro_badge, .pro-badge, [class*="pro_locked"]') || /\\bPRO\\b/.test(card.innerText.split('\\n')[0] || ''))) {
                            return;
                        }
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
                        _dismiss_popups(page)

                        if _internshala_submitted(page) or page.locator("button:has-text('Already Applied'):visible").count() > 0:
                            applied_urls.add(job_url)
                            continue

                        company = _extract_company_from_page(page)
                        jd_snippet = (page.inner_text("body") or "")[:2500]
                        if "exclusive to pro candidates" in jd_snippet.lower() or "applications are closed" in jd_snippet.lower():
                            print(f"  [Playwright-Internshala] ⏭️ Skipped (PRO-only or closed): {title} @ {company}", flush=True)
                            continue
                        if page.locator("button.pro_locked_container, #apply_now_button.pro_locked_container").count() > 0:
                            print(f"  [Playwright-Internshala] ⏭️ Skipped (Internshala PRO paywall): {title} @ {company}", flush=True)
                            continue

                        match = cv_match_scorer.score_job(title, jd_snippet, config)
                        if not match.apply:
                            print(f"  [Playwright-Internshala] ⏭️ Skipped ({match.score}/100): {title} — {match.reason}", flush=True)
                            continue
                        config["_last_fit"] = {"score": match.score, "missing": []}

                        apply_btn = page.locator(
                            "button#apply_now_button, button#easy_apply_button, button.apply_now_btn, "
                            "button.top_apply_now_cta, #continue_button, a.apply_now_button"
                        )
                        if apply_btn.count() == 0:
                            continue
                        btn_text_l = (apply_btn.first.inner_text() or "").strip().lower()
                        if "closed" in btn_text_l or "already" in btn_text_l:
                            continue

                        if os.environ.get("JOBAGENT_DRY_RUN") == "1" or config.get("dry_run"):
                            continue

                        print(f"🚀 [Playwright-Internshala] APPLYING ({applied_count + 1}/{max_jobs}): {title} @ {company}", flush=True)
                        if not _safe_click(page, apply_btn, timeout=5000):
                            continue
                        time.sleep(3.5)

                        # Abort immediately if session expired and redirected to student registration/login
                        if "/registration/" in page.url.lower() or "/login" in page.url.lower():
                            print("  [Playwright-Internshala] ❌ Redirected to login/registration — session not authenticated.", flush=True)
                            return applied_count

                        # Close 'Import your resume' modal on /student/resume?detail_source=resume_intermediate
                        close_up = page.locator("#upload-resume-modal-close:visible, button.upload-resume-modal-close:visible")
                        if close_up.count() > 0:
                            _safe_click(page, close_up, timeout=3000)
                            time.sleep(1.0)

                        # Intermediate "Proceed to application" / "Continue" step
                        proc_btn = page.locator(
                            "button.proceed-btn, button#continue_button:visible, "
                            "button:has-text('Proceed to application'):visible, button:has-text('Continue'):visible"
                        )
                        if proc_btn.count() > 0:
                            try:
                                proc_btn.first.evaluate("el => el.click()")
                            except Exception:
                                _safe_click(page, proc_btn, timeout=4000)
                            time.sleep(3.5)

                        # Select availability / relocation confirmation radio (first option = Yes)
                        try:
                            page.evaluate(
                                """() => {
                                const groups = {};
                                document.querySelectorAll('input[type="radio"]').forEach(r => {
                                    if (!r.name) return;
                                    if (!groups[r.name]) groups[r.name] = [];
                                    groups[r.name].push(r);
                                });
                                Object.values(groups).forEach(radios => {
                                    if (!radios.some(r => r.checked) && radios.length > 0) {
                                        radios[0].click();
                                    }
                                });
                            }"""
                            )
                        except Exception:
                            pass

                        # Upload role-matched CV PDF (or forced GameCV) if an assessment/custom-resume file input is shown
                        chosen_cv = str(config.get("force_resume_path") or "").strip() or cv_match_scorer.select_cv_for_job(title, jd_snippet, config) or resume_path
                        if chosen_cv and os.path.isfile(chosen_cv):
                            try:
                                file_inputs = page.locator("input[type='file']")
                                for fi in range(min(file_inputs.count(), 2)):
                                    file_inputs.nth(fi).set_input_files(chosen_cv, timeout=5000)
                                    time.sleep(1.5)
                            except Exception:
                                pass

                        # Fill cover letter / assessment textareas via OmniRoute using real question label
                        areas = page.locator("textarea:visible")
                        for i in range(min(areas.count(), 6)):
                            ta = areas.nth(i)
                            try:
                                if (ta.input_value() or "").strip():
                                    continue
                                label_txt = ""
                                try:
                                    label_txt = ta.evaluate(
                                        """el => {
                                        const box = el.closest('.form-group, .assessment_question, .additional_question') || el.parentElement;
                                        const lbl = box ? box.querySelector('label, .assessment_question_label') : null;
                                        return lbl ? lbl.innerText.trim() : '';
                                    }"""
                                    )
                                except Exception:
                                    pass
                                ph = ta.get_attribute("placeholder") or ""
                                q = label_txt or (ph if ph and "enter text" not in ph.lower() else "") or f"Why should you be hired for {title} at {company}?"
                                ans = (
                                    answer_bank.lookup_or_generate(q, config, job_profile=title)
                                    or "I have hands-on experience building games and interactive 3D/2D systems in Unreal Engine 5, Unity 6 (C#), and Blender 3D, including AI boss combat, Niagara VFX, URP gameplay mechanics, and published playable builds on Itch.io."
                                )
                                ta.fill(str(ans)[:900])
                            except Exception:
                                pass

                        sub_btn = page.locator(
                            "input#submit:visible, button#submit:visible, "
                            "button[type='submit']:has-text('Submit'):visible, input[type='submit'][value*='Submit']:visible"
                        )
                        if sub_btn.count() > 0 and _safe_click(page, sub_btn, timeout=5000):
                            time.sleep(4.0)
                            if _internshala_submitted(page) or sub_btn.count() == 0:
                                applied_urls.add(job_url)
                                applied_count += 1
                                applied_csv.record_applied("internshala", title, company, job_url, "applied")
                                try:
                                    email_verifier.verify_application_email("internshala", title, company, config, job_url=job_url, wait_seconds=8)
                                except Exception:
                                    pass
                                try:
                                    from backend.services.apply_decision import report_job
                                    report_job(config, "applied", title=title, company=company, url=job_url)
                                except Exception:
                                    pass
                                print(f"✅ [Playwright-Internshala] Applied ({applied_count}/{max_jobs}): {title} @ {company}", flush=True)
                            else:
                                try:
                                    errs = page.evaluate(
                                        """() => Array.from(document.querySelectorAll('.error, .help-block, label.error')).filter(e => e.offsetParent !== null && (e.innerText||'').trim()).map(e => e.innerText.trim()).slice(0, 3)"""
                                    )
                                    print(f"  [Playwright-Internshala] ⚠️ Unconfirmed submit on '{title}' (url={page.url[:60]}, errs={errs})", flush=True)
                                except Exception:
                                    pass
                    except Exception as e:
                        print(f"  [Playwright-Internshala] ⚠️ Job warning: {e}", flush=True)
                        continue
        finally:
            context.close()

    return applied_count
