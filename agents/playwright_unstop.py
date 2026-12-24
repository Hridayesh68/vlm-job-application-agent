"""
Playwright Chrome Unstop Auto-Applier (Google Auth + CV Match Gate + OmniRoute)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
- Persistent Chrome profile (`chrome_profile_pw_unstop`) keeps Google Auth active.
- Handles Unstop's Angular login page (both password and Google GSI button/iframe).
- Builds targeted keyword search URLs from `config['keywords']` (e.g., Game Developer,
  Unity, Unreal Engine, 3D, Software Engineer).
- Uploads active CV PDF (`config['resume_path']`) when file inputs appear, fills
  registration/application fields via OmniRoute (`answer_bank`), verifies submission,
  deduplicates via `data/applied_jobs.csv`, and reports via `report_job`.
"""
from __future__ import annotations

import os
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Set

from playwright.sync_api import sync_playwright

import answer_bank
import applied_csv
import cv_match_scorer
import email_verifier


def _is_logged_in(page) -> bool:
    try:
        url_l = (page.url or "").lower()
        if "auth/login" in url_l or "accounts.google.com" in url_l:
            return False
        has_token = page.evaluate(
            """() => {
            try {
                for (let i = 0; i < localStorage.length; i++) {
                    const k = (localStorage.key(i) || '').toLowerCase();
                    if ((k.includes('token') || k.includes('user') || k.includes('auth')) &&
                        (localStorage.getItem(localStorage.key(i)) || '').length > 20) {
                        return true;
                    }
                }
            } catch (_) {}
            return false;
        }"""
        )
        login_visible = page.locator(
            "a:has-text('Login'):visible, button:has-text('Login'):visible, div.login_btn:visible"
        ).count() > 0
        if login_visible:
            return False
        if has_token or page.locator("img[alt*='profile' i], [class*='user-avatar'], a[href*='/u/']").count() > 0:
            return True
    except Exception:
        pass
    return False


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
    page.goto("https://unstop.com/", wait_until="load", timeout=30000)
    time.sleep(3)
    if _is_logged_in(page):
        return True

    page.goto("https://unstop.com/auth/login", wait_until="load", timeout=30000)
    time.sleep(3)

    if email and password and password != "GOOGLE_AUTH_ONLY" and not password.startswith("YOUR_"):
        try:
            # Target input[type='email'] strictly (Unstop wraps it in <un-input id='email'>)
            em_inp = page.locator("input[type='email']:visible, input[name='email']:visible").first
            em_inp.click()
            em_inp.fill(email)
            time.sleep(1.0)
            # Switch from Unstop's default 'Send OTP' mode to 'Login with Password'
            pw_toggle = page.locator(
                "button.gtm_otp_login_with_password_btn:visible, button:has-text('Login with Password'):visible"
            )
            if pw_toggle.count() > 0:
                _safe_click(page, pw_toggle, timeout=4000)
                time.sleep(1.8)
            pw_inp = page.locator("input[type='password']:visible").first
            pw_inp.click()
            pw_inp.fill(password)
            time.sleep(0.8)
            _safe_click(page, page.locator("button[type='submit']:visible, button:has-text('Login'):visible"))
            time.sleep(5)
            page.goto("https://unstop.com/", wait_until="domcontentloaded", timeout=25000)
            time.sleep(2.5)
            if _is_logged_in(page):
                return True
        except Exception:
            pass

    # Click Google sign-in button or Google GSI iframe
    try:
        g_btn = page.locator(
            "button:has-text('Google'):visible, a:has-text('Google'):visible, "
            "div[class*='google']:has-text('Google'):visible"
        )
        if g_btn.count() > 0:
            _safe_click(page, g_btn, timeout=5000)
            time.sleep(3)
        else:
            gsi_frame = page.frame_locator("iframe[src*='accounts.google.com/gsi/button']").first
            gsi_btn = gsi_frame.locator("[role='button']")
            if gsi_btn.count() > 0:
                gsi_btn.first.click(timeout=5000)
                time.sleep(3)
    except Exception:
        pass

    print(
        f"  [Playwright-Unstop] 🔐 Not signed in yet — waiting up to {wait_seconds}s for Google/Unstop sign-in in the open Chrome window...",
        flush=True,
    )
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        for pg in page.context.pages:
            if _is_logged_in(pg):
                return True
        time.sleep(2)
    return False


def _build_search_urls(keywords: List[str]) -> List[str]:
    urls: List[str] = [
        "https://unstop.com/internships",
        "https://unstop.com/jobs",
    ]
    for kw in (keywords or ["Game Developer", "Unity Developer", "Software Engineer"])[:3]:
        q = urllib.parse.quote(str(kw))
        urls.append(f"https://unstop.com/internships?oppstatus=open&searchTerm={q}")
        urls.append(f"https://unstop.com/jobs?oppstatus=open&searchTerm={q}")
    return list(dict.fromkeys(urls))


def _fill_unstop_location(page, city: str = "Bengaluru") -> None:
    """Fill Unstop's #cities_input location autocomplete and select the first suggestion."""
    try:
        loc_inp = page.locator("input#cities_input:visible, input[name='player_location']:visible").first
        if loc_inp.count() == 0:
            return
        if (loc_inp.input_value() or "").strip():
            # Still verify no 'Please select location' validation error is shown
            if page.locator(":text('Please select location'):visible").count() == 0:
                return
        loc_inp.click(timeout=3000)
        loc_inp.fill("")
        loc_inp.type(city, delay=40)
        time.sleep(1.8)
        opt = page.locator(
            ".suggestion_list li:visible, .dropdown-menu li:visible, mat-option:visible, "
            "[role='option']:visible, .autocomplete-suggestions div:visible, "
            ".pac-item:visible, ul.ng-star-inserted li:visible, div[class*='location'] li:visible"
        ).first
        if opt.count() > 0:
            opt.click(timeout=3000)
            time.sleep(0.8)
        else:
            loc_inp.press("ArrowDown")
            time.sleep(0.4)
            loc_inp.press("Enter")
            time.sleep(0.6)
    except Exception:
        pass


def _accept_unstop_terms(page) -> None:
    """Check Unstop's terms/consent checkboxes (native or Angular wrapper)."""
    try:
        page.evaluate(
            """() => {
            document.querySelectorAll('input[type="checkbox"]').forEach(cb => {
                if (!cb.checked) {
                    const txt = (
                        (cb.closest('label, .checkbox, .mat-mdc-checkbox, un-checkbox, .form-group, div') || cb.parentElement)?.innerText ||
                        cb.name || cb.id || ''
                    ).toLowerCase();
                    if (/agree|term|condition|privacy|confirm|consent|accept/.test(txt) || cb.required) {
                        try { cb.click(); } catch (_) {}
                        cb.checked = true;
                        cb.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }
            });
            // Angular mat-checkbox / custom un-checkbox where text is inside sibling label
            document.querySelectorAll('mat-checkbox:not(.mat-mdc-checkbox-checked), .mat-mdc-checkbox:not(.mat-mdc-checkbox-checked)').forEach(mc => {
                const txt = (mc.innerText || '').toLowerCase();
                if (/agree|term|condition|privacy|confirm|consent|accept/.test(txt)) {
                    const inner = mc.querySelector('input[type="checkbox"], label, .mdc-checkbox');
                    try { (inner || mc).click(); } catch (_) {}
                }
            });
        }"""
        )
    except Exception:
        pass


def _run_unstop_registration(work_page, title: str, jd_snippet: str, config: Dict[str, Any], resume_path: str) -> bool:
    """Walk Unstop's multi-step /competitions/<id>/register form until confirmed or stuck."""
    city = (config.get("locations") or ["Bengaluru"])[0] if isinstance(config.get("locations"), list) and config.get("locations") else "Bengaluru"
    chosen_cv = str(config.get("force_resume_path") or "").strip() or cv_match_scorer.select_cv_for_job(title, jd_snippet, config) or resume_path

    for _step in range(6):
        url_l = (work_page.url or "").lower()
        body_l = ""
        try:
            body_l = (work_page.inner_text("body") or "").lower()
        except Exception:
            pass
        if (
            "/register/edit" in url_l
            or any(
                w in body_l
                for w in (
                    "successfully registered",
                    "application submitted",
                    "already registered",
                    "you have applied",
                    "you've applied",
                    "you\u2019ve applied",
                    "applied successfully",
                    "cancel application",
                    "update details",
                )
            )
            or work_page.locator(
                "div.register_btn:has-text('Applied'), div.register_btn:has-text('Registered'), "
                "button:has-text('Applied'), button:has-text('Registered')"
            ).count() > 0
        ):
            return True

        _fill_unstop_location(work_page, city=city)
        _accept_unstop_terms(work_page)

        # Ensure Gender radio is selected if required & none selected
        try:
            work_page.evaluate(
                """() => {
                const radios = Array.from(document.querySelectorAll('input[type="radio"][name="user_gender"]'));
                if (radios.length > 0 && !radios.some(r => r.checked)) {
                    const male = radios.find(r => /male/i.test((r.closest('label, mat-radio-button, div')?.innerText || r.value || '')) && !/female/i.test((r.closest('label, mat-radio-button, div')?.innerText || '')));
                    (male || radios[0]).click();
                }
            }"""
            )
        except Exception:
            pass

        if chosen_cv and os.path.isfile(chosen_cv):
            try:
                file_inputs = work_page.locator("input[type='file']")
                for fi in range(min(file_inputs.count(), 2)):
                    file_inputs.nth(fi).set_input_files(chosen_cv, timeout=5000)
                    time.sleep(1.5)
            except Exception:
                pass

        inputs = work_page.locator("input[type='text']:visible, textarea:visible")
        for i in range(min(inputs.count(), 6)):
            inp = inputs.nth(i)
            try:
                iid = (inp.get_attribute("id") or "").lower()
                if iid in ("cities_input", "text_0"):
                    continue
                if (inp.input_value() or "").strip():
                    continue
                q = inp.get_attribute("placeholder") or inp.get_attribute("aria-label") or f"Question for {title}"
                if "search" in q.lower() or "location" in q.lower():
                    continue
                ans = answer_bank.lookup_or_generate(q, config, job_profile=title) or "Yes"
                inp.fill(str(ans)[:400])
            except Exception:
                pass

        sub_btn = work_page.locator(
            "button:has-text('Submit'):visible, button:has-text('Confirm'):visible, "
            "button:has-text('Complete Registration'):visible, button[type='submit']:has-text('Register'):visible"
        )
        if sub_btn.count() > 0:
            _safe_click(work_page, sub_btn, timeout=5000)
            time.sleep(4.0)
            continue

        next_btn = work_page.locator("button:has-text('Next'):visible, button:has-text('Continue'):visible, button:has-text('Save'):visible")
        if next_btn.count() > 0:
            _safe_click(work_page, next_btn, timeout=4000)
            time.sleep(3.0)
            continue
        break

    # Final check + print any blocking error
    url_after = (work_page.url or "").lower()
    body_after = ""
    try:
        body_after = (work_page.inner_text("body") or "").lower()
    except Exception:
        pass
    confirmed = (
        "/register/edit" in url_after
        or any(
            w in body_after
            for w in (
                "successfully registered",
                "application submitted",
                "already registered",
                "you have applied",
                "you've applied",
                "you\u2019ve applied",
                "applied successfully",
                "cancel application",
                "update details",
            )
        )
        or work_page.locator(
            "div.register_btn:has-text('Applied'), div.register_btn:has-text('Registered'), "
            "button:has-text('Applied'), button:has-text('Registered')"
        ).count() > 0
    )
    if not confirmed:
        try:
            errs = work_page.evaluate(
                """() => Array.from(document.querySelectorAll('.error, .invalid, [class*="error"], mat-error')).filter(e => e.offsetParent !== null && (e.innerText||'').trim()).map(e => e.innerText.trim()).slice(0, 4)"""
            )
            if errs:
                print(f"  [Playwright-Unstop] ⚠️ Blocking form errors on '{title}': {errs}", flush=True)
        except Exception:
            pass
    return confirmed


def run_playwright_unstop(config: Dict[str, Any], applied_urls: Set[str]) -> int:
    creds = config.get("unstop") or {}
    email = str(creds.get("email") or config.get("email") or "").strip()
    password = str(creds.get("password") or "").strip()
    max_jobs = max(int(config.get("max_jobs_per_day") or 20), 5)
    keywords = list(config.get("keywords") or ["Game Developer", "Unity Developer", "Unreal Engine", "Software Engineer"])
    headless = bool(config.get("headless", False))
    resume_path = str(config.get("resume_path") or "").strip()
    login_wait = int(config.get("login_wait_seconds") or 90)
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
            if not _ensure_login(page, email, password, wait_seconds=login_wait):
                print("  [Playwright-Unstop] ❌ Login not completed — sign into Unstop once in the Chrome window.", flush=True)
                return 0

            print(f"🚀 [Playwright-Unstop] Logged in! Active URL: {page.url[:80]}", flush=True)
            search_urls = _build_search_urls(keywords)

            for s_url in search_urls:
                if applied_count >= max_jobs:
                    break
                print(f"🔍 [Playwright-Unstop] Searching {s_url} ({applied_count}/{max_jobs})", flush=True)
                try:
                    page.goto(s_url, wait_until="load", timeout=30000)
                    time.sleep(4.5)
                    # Scroll Unstop's opportunity list container to load additional cards
                    page.evaluate(
                        """() => {
                        const sc = document.querySelector('.left_sect, .opp_list, [class*="listing_container"]') || window;
                        if (sc === window) window.scrollBy(0, 1400);
                        else sc.scrollTop += 1400;
                    }"""
                    )
                    time.sleep(1.5)
                except Exception:
                    continue

                entries = page.evaluate(
                    """() => {
                    const out = [];
                    document.querySelectorAll('a.item[class*="opp_"], a[href*="/internships/"], a[href*="/jobs/"]').forEach(a => {
                        if (a.classList.contains('trending_card')) return;
                        const href = a.href || a.getAttribute('href') || '';
                        if (!href || (!href.includes('/internships/') && !href.includes('/jobs/'))) return;
                        if (href.includes('free-resume-review')) return;
                        const h = a.querySelector('h2, h3, .title, strong');
                        const title = ((h ? h.innerText : a.innerText) || '').trim().split('\\n')[0];
                        if (href && title && title.length > 3 &&
                            !href.endsWith('/jobs') && !href.endsWith('/internships') &&
                            !/\\?(oppstatus|searchTerm)/.test(href)) {
                            const lines = (a.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                            const company = lines.length > 1 ? lines[1] : 'Unstop';
                            out.push({href, title, company});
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
                    company = (item.get("company") or "Unstop")[:100]
                    pre_match = cv_match_scorer.score_job(title, "", config)
                    if not pre_match.apply:
                        print(f"  [Playwright-Unstop] ⏭️ Skipped ({pre_match.score}/100): {title} — {pre_match.reason}", flush=True)
                        continue

                    try:
                        page.goto(job_url, wait_until="load", timeout=30000)
                        time.sleep(3.5)
                        if page.locator(
                            "div.register_btn:has-text('Applied'):visible, div.register_btn:has-text('Registered'):visible, "
                            "button:has-text('Applied'):visible, button:has-text('Registered'):visible"
                        ).count() > 0:
                            if job_url not in applied_urls:
                                applied_urls.add(job_url)
                                applied_csv.record_applied("unstop", title, company, job_url, "applied")
                            try:
                                email_verifier.verify_application_email("unstop", title, company, config, job_url=job_url, wait_seconds=10)
                            except Exception:
                                pass
                                print(f"  [Playwright-Unstop] 📌 Synced already-applied Unstop listing: {title} @ {company}", flush=True)
                            continue

                        jd_snippet = (page.inner_text("body") or "")[:2500]
                        match = cv_match_scorer.score_job(title, jd_snippet, config)
                        if not match.apply:
                            print(f"  [Playwright-Unstop] ⏭️ Skipped ({match.score}/100): {title} — {match.reason}", flush=True)
                            continue
                        config["_last_fit"] = {"score": match.score, "missing": []}

                        apply_btn = page.locator(
                            "div.register_btn:visible, button.register_btn:visible, a.register_btn:visible, "
                            "button:has-text('Quick Apply'):visible, a:has-text('Quick Apply'):visible"
                        )
                        if apply_btn.count() == 0:
                            continue
                        btn_label = (apply_btn.first.inner_text() or "").strip().lower()
                        if any(x in btn_label for x in ("applied", "registered", "closed", "expired")):
                            applied_urls.add(job_url)
                            continue
                        if os.environ.get("JOBAGENT_DRY_RUN") == "1" or config.get("dry_run"):
                            continue

                        print(f"🚀 [Playwright-Unstop] APPLYING ({applied_count + 1}/{max_jobs}): {title} @ {company}", flush=True)
                        before_pages = len(context.pages)
                        if not _safe_click(page, apply_btn, timeout=5000):
                            continue
                        time.sleep(4.5)

                        work_page = context.pages[-1] if len(context.pages) > before_pages else page
                        if work_page != page and "unstop.com" not in (work_page.url or "").lower():
                            # External ATS tab opened — close and move on
                            try:
                                work_page.close()
                            except Exception:
                                pass
                            continue

                        confirmed = _run_unstop_registration(work_page, title, jd_snippet, config, resume_path)
                        if work_page != page:
                            try:
                                work_page.close()
                            except Exception:
                                pass
                        if confirmed:
                            applied_urls.add(job_url)
                            applied_count += 1
                            applied_csv.record_applied("unstop", title, company, job_url, "applied")
                            try:
                                email_verifier.verify_application_email("unstop", title, company, config, job_url=job_url, wait_seconds=10)
                            except Exception:
                                pass
                            try:
                                from backend.services.apply_decision import report_job
                                report_job(config, "applied", title=title, company=company, url=job_url)
                            except Exception:
                                pass
                            print(f"✅ [Playwright-Unstop] Applied ({applied_count}/{max_jobs}): {title} @ {company}", flush=True)
                    except Exception as e:
                        print(f"  [Playwright-Unstop] ⚠️ Job warning: {e}", flush=True)
                        continue
        finally:
            context.close()

    return applied_count
