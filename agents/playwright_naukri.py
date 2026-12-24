"""
Playwright Chrome Naukri Auto-Applier (Visible #apply-button + Chatbot + OmniRoute + SoM VLM)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Built against Naukri's live DOM:
  - Detects logged-out state via page title ("Jobseeker's Login") or visible Login link,
    logs in via `#usernameField`, `#passwordField`, and `button[type='submit']:has-text('Login')`.
  - Searches `https://www.naukri.com/<slug>-jobs?k=<kw>&pageNo=<pg>`.
  - Clicks `button#apply-button:visible` (avoiding Naukri's hidden duplicate `#apply-button`).
  - Walks Naukri's right-side Chatbot drawer (radio options, contenteditable `.textArea`,
    text/number inputs, `.sendMsg` / Save) using OmniRoute (`answer_bank`) + SoM VLM fallback.
  - Verifies actual application confirmation before recording to `data/applied_jobs.csv`
    and `backend.services.apply_decision.report_job`.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Set

from playwright.sync_api import sync_playwright

import answer_bank
import applied_csv
import cv_match_scorer
import email_verifier
import llm_router
from som_vlm_fallback import SOM_INJECT_JS, SOM_CLEANUP_JS, _parse_actions


def _naukri_confirmed(page) -> bool:
    url_l = page.url.lower()
    if "myapply" in url_l or "saveapply" in url_l:
        return True
    try:
        body = (page.inner_text("body") or "").lower()
        if any(
            phrase in body
            for phrase in (
                "successfully applied",
                "you have already applied",
                "application sent",
                "applied to ",
            )
        ):
            return True
        applied_badge = page.locator("#already-applied, span:has-text('Applied')").first
        if applied_badge.count() > 0 and applied_badge.is_visible():
            return True
    except Exception:
        pass
    return False


def _handle_naukri_chatbot(page, config: Dict[str, Any], title: str) -> bool:
    """Answer up to 8 questions in Naukri's right-side chatbot drawer if opened."""
    for _ in range(8):
        if _naukri_confirmed(page):
            return True

        drawer = page.locator(
            "[class*='chatbot_Drawer'], [class*='chatbot_MessageContainer'], .chatBotContainer"
        ).first
        if drawer.count() == 0 or not drawer.is_visible():
            break

        # Extract the latest bot question from the drawer
        question = f"Application question for {title}"
        try:
            msgs = drawer.locator("li.botItem, [class*='botMsg'], .botMsg")
            if msgs.count() > 0:
                question = (msgs.last.inner_text() or question).strip()[:250]
        except Exception:
            pass

        answered = False

        # 1. Radio / chip options inside chatbot drawer
        radios = drawer.locator("input[type='radio']")
        if radios.count() > 0:
            opt_labels = []
            for i in range(min(radios.count(), 10)):
                r = radios.nth(i)
                rid = r.get_attribute("id") or ""
                lbl_txt = ""
                if rid:
                    lf = drawer.locator(f'label[for="{rid}"]').first
                    if lf.count() > 0:
                        lbl_txt = (lf.inner_text() or "").strip()
                opt_labels.append((i, rid, lbl_txt or r.get_attribute("value") or ""))

            names = [x[2] for x in opt_labels if x[2]]
            pick_idx = 0
            if names:
                ans = (answer_bank.lookup_or_generate(
                    f"Question: {question}\nChoose ONE option from: {names}",
                    config,
                    job_profile=title,
                ) or "").strip().lower()
                for idx, _rid, txt in opt_labels:
                    if txt and (txt.lower() in ans or ans in txt.lower()):
                        pick_idx = idx
                        break
            chosen_idx, chosen_id, _ = opt_labels[pick_idx]
            try:
                if chosen_id:
                    lf = drawer.locator(f'label[for="{chosen_id}"]').first
                    if lf.count() > 0 and lf.is_visible():
                        lf.click(timeout=3000)
                        answered = True
                if not answered:
                    radios.nth(chosen_idx).check(force=True, timeout=3000)
                    answered = True
            except Exception:
                pass

        # 2. Contenteditable div (.textArea[contenteditable='true']) used by Naukri chatbot
        if not answered:
            ce = drawer.locator("[contenteditable='true']:visible").first
            if ce.count() > 0:
                ans = answer_bank.lookup_or_generate(question, config, job_profile=title) or "1"
                if any(k in question.lower() for k in ("ctc", "salary", "year", "experience", "notice", "days")):
                    m = re.search(r"\d+", ans)
                    ans = m.group(0) if m else "1"
                try:
                    ce.click(timeout=2500)
                    ce.fill(str(ans)[:250])
                    answered = True
                except Exception:
                    pass

        # 3. Standard text/number inputs inside drawer
        if not answered:
            inp = drawer.locator("input[type='text']:visible, input[type='number']:visible, textarea:visible").first
            if inp.count() > 0:
                q = inp.get_attribute("placeholder") or question
                ans = answer_bank.lookup_or_generate(q, config, job_profile=title) or "1"
                if any(k in q.lower() for k in ("ctc", "salary", "year", "experience", "notice", "days")):
                    m = re.search(r"\d+", ans)
                    ans = m.group(0) if m else "1"
                try:
                    inp.fill(str(ans)[:250])
                    answered = True
                except Exception:
                    pass

        # Click Save / Send inside chatbot drawer
        send_btn = drawer.locator(
            "div.sendMsg:visible, button.sendMsgbtn:visible, button:has-text('Save'):visible, button:has-text('Submit'):visible"
        ).first
        if send_btn.count() > 0:
            try:
                send_btn.click(timeout=3000)
                time.sleep(2.2)
                continue
            except Exception:
                pass

        # Fallback: Set-of-Mark VLM via OmniRoute
        try:
            meta = page.evaluate(SOM_INJECT_JS) or []
            png = page.screenshot()
            page.evaluate(SOM_CLEANUP_JS)
            raw = llm_router.generate_vision(
                f"Complete this Naukri application chatbot step for '{title}'. Question: {question}. Tagged elements: {json.dumps(meta[:50])}. Return ONLY JSON actions [{{'action':'fill','id':..,'value':..}},{{'action':'click','id':..}}].",
                png,
                max_tokens=250,
            )
            acts = _parse_actions(raw or "")
            if not acts:
                break
            for act in acts:
                sid = act.get("id")
                kind = str(act.get("action", "")).lower()
                if sid is None:
                    continue
                loc = page.locator(f'[data-som-id="{sid}"]').first
                if kind == "fill":
                    loc.fill(str(act.get("value", "")), timeout=2500)
                elif kind == "click":
                    loc.click(timeout=2500)
            time.sleep(2.2)
        except Exception:
            break

    return _naukri_confirmed(page)


def run_playwright_naukri(config: Dict[str, Any], applied_urls: Set[str]) -> int:
    creds = config.get("naukri") or {}
    email = str(creds.get("email") or "").strip()
    password = str(creds.get("password") or "").strip()
    if not email or not password or password == "GOOGLE_AUTH_ONLY":
        print("  [Playwright-Naukri] ❌ Naukri email/password not configured.", flush=True)
        return 0

    max_jobs = max(int(config.get("max_jobs_per_day") or 20), 5)
    keywords = list(config.get("keywords") or ["Software Engineer", "AI Engineer", "Machine Learning Engineer"])
    headless = bool(config.get("headless", False))
    applied_urls = {applied_csv.normalize_url(u) for u in applied_urls if u} | applied_csv.load_applied_urls()
    applied_count = 0

    profile_dir = str(Path("chrome_profile_pw_naukri").resolve())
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
            page.goto("https://www.naukri.com/mnjuser/homepage", wait_until="domcontentloaded", timeout=30000)
            time.sleep(3.5)

            title_l = (page.title() or "").lower()
            needs_login = (
                "login" in page.url.lower()
                or "nlogin" in page.url.lower()
                or "login" in title_l
                or page.locator("#usernameField:visible, a#login_Layer:visible").count() > 0
            )
            if needs_login:
                print("  [Playwright-Naukri] 🔐 Signing into Naukri with email/password...", flush=True)
                page.goto("https://www.naukri.com/nlogin/login", wait_until="domcontentloaded", timeout=30000)
                time.sleep(2.5)
                try:
                    page.locator("#usernameField:visible, input[placeholder*='Email']:visible").first.fill(email)
                    page.locator("#passwordField:visible, input[type='password']:visible").first.fill(password)
                    page.locator("button[type='submit']:has-text('Login'):visible, button:has-text('Login'):visible").first.click()
                    time.sleep(5)
                except Exception as e:
                    print(f"  [Playwright-Naukri] ⚠️ Login warning: {e}", flush=True)

            print(f"🚀 [Playwright-Naukri] Logged in! Active page: {page.title()[:70]}", flush=True)

            # Sync latest active CV PDF (respecting force_resume_path / cv_track) to Naukri profile once per run
            resume_path = str(config.get("force_resume_path") or config.get("resume_path") or "").strip()
            if resume_path and os.path.isfile(resume_path):
                try:
                    page.goto("https://www.naukri.com/mnjuser/profile", wait_until="domcontentloaded", timeout=25000)
                    time.sleep(3)
                    file_inp = page.locator("input#attachCV, input[type='file'][id*='attachCV']").first
                    if file_inp.count() > 0:
                        file_inp.set_input_files(resume_path, timeout=8000)
                        time.sleep(3.5)
                        print(f"  [Playwright-Naukri] 📄 Synced active CV to Naukri profile: {os.path.basename(resume_path)}", flush=True)
                except Exception as cv_err:
                    print(f"  [Playwright-Naukri] ⚠️ CV sync note: {cv_err}", flush=True)

            for kw in keywords[:4]:
                if applied_count >= max_jobs:
                    break
                slug = re.sub(r"[^a-z0-9]+", "-", str(kw).lower()).strip("-")
                kw_q = urllib.parse.quote(str(kw))
                for pg in (1, 2):
                    if applied_count >= max_jobs:
                        break
                    search_url = (
                        f"https://www.naukri.com/{slug}-jobs?k={kw_q}"
                        if pg == 1
                        else f"https://www.naukri.com/{slug}-jobs-{pg}?k={kw_q}&pageNo={pg}"
                    )
                    print(f"🔍 [Playwright-Naukri] Searching {search_url} ({applied_count}/{max_jobs} applied)", flush=True)
                    try:
                        page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                        time.sleep(4)
                    except Exception:
                        continue

                    job_entries = page.evaluate(
                        """() => {
                        const out = [];
                        document.querySelectorAll('a.title[href*="job-listings"], a[href*="job-listings-"]').forEach(a => {
                            const href = a.href || a.getAttribute('href') || '';
                            const title = (a.innerText || '').trim();
                            let card = a.closest('.srp-jobtuple-wrapper, .cust-job-tuple, article');
                            let comp = card ? (card.querySelector('a.comp-name, .comp-name')?.innerText || '').trim() : 'Naukri';
                            if (href && title) out.push({href, title, company: comp || 'Naukri'});
                        });
                        return out;
                    }"""
                    )

                    candidates = []
                    seen_u = set()
                    for item in job_entries:
                        norm = applied_csv.normalize_url(item["href"])
                        if norm and "naukri.com" in norm and norm not in applied_urls and norm not in seen_u:
                            seen_u.add(norm)
                            candidates.append((norm, item["title"], item["company"]))

                    print(f"✅ [Playwright-Naukri] Found {len(candidates)} unapplied Naukri listings on page {pg}.", flush=True)

                    for job_url, jtitle, jcomp in candidates:
                        if applied_count >= max_jobs:
                            break
                        # Fast title pre-check before opening job page
                        pre_match = cv_match_scorer.score_job(jtitle, "", config)
                        if not pre_match.apply:
                            print(f"  [Playwright-Naukri] ⏭️ Skipped ({pre_match.score}/100): {jtitle} — {pre_match.reason}", flush=True)
                            continue
                        try:
                            page.goto(job_url, wait_until="domcontentloaded", timeout=25000)
                            time.sleep(3.0)

                            jd_snippet = ""
                            try:
                                jd_snippet = (page.inner_text("body") or "")[:2500]
                            except Exception:
                                pass
                            match = cv_match_scorer.score_job(jtitle, jd_snippet, config)
                            if not match.apply:
                                print(f"  [Playwright-Naukri] ⏭️ Skipped ({match.score}/100): {jtitle} — {match.reason}", flush=True)
                                continue
                            config["_last_fit"] = {"score": match.score, "missing": []}

                            if _naukri_confirmed(page):
                                applied_urls.add(job_url)
                                continue

                            # Pick strictly the VISIBLE Apply button (Naukri renders a hidden duplicate #apply-button)
                            apply_btn = page.locator(
                                "button#apply-button:visible, button.apply-button:visible"
                            ).first
                            if apply_btn.count() == 0:
                                apply_btn = page.locator("button:has-text('Apply'):visible").first
                            if apply_btn.count() == 0:
                                continue

                            btn_txt = (apply_btn.inner_text() or "").strip().lower()
                            if "already applied" in btn_txt or btn_txt == "applied":
                                applied_urls.add(job_url)
                                continue
                            if "company site" in btn_txt:
                                print(f"  [Playwright-Naukri] ⏭️ Skipping external redirect: {jtitle} @ {jcomp}", flush=True)
                                continue

                            if os.environ.get("JOBAGENT_DRY_RUN") == "1" or config.get("dry_run"):
                                continue

                            print(f"🚀 [Playwright-Naukri] APPLYING ({applied_count + 1}/{max_jobs}): {jtitle} @ {jcomp}", flush=True)
                            before_tabs = len(context.pages)
                            apply_btn.click(timeout=5000)
                            time.sleep(3.0)

                            # Close any external tab if Naukri spawned one unexpectedly
                            if len(context.pages) > before_tabs:
                                ext_pg = context.pages[-1]
                                if "naukri.com" not in ext_pg.url.lower():
                                    ext_pg.close()
                                    continue

                            confirmed = _naukri_confirmed(page)
                            if not confirmed:
                                confirmed = _handle_naukri_chatbot(page, config, jtitle)

                            if confirmed:
                                applied_urls.add(job_url)
                                applied_count += 1
                                applied_csv.record_applied("naukri", jtitle, jcomp, job_url, "applied")
                                try:
                                    email_verifier.verify_application_email("naukri", jtitle, jcomp, config, job_url=job_url, wait_seconds=8)
                                except Exception:
                                    pass
                                try:
                                    from backend.services.apply_decision import report_job
                                    report_job(config, "applied", title=jtitle, company=jcomp, url=job_url)
                                except Exception:
                                    pass
                                print(f"✅ [Playwright-Naukri] Applied ({applied_count}/{max_jobs}): {jtitle} @ {jcomp}", flush=True)
                            else:
                                print(f"  [Playwright-Naukri] ⚠️ Unconfirmed apply state on '{jtitle}' (skipping record)", flush=True)
                        except Exception as e:
                            print(f"  [Playwright-Naukri] ⚠️ Job warning: {e}", flush=True)
                            continue
        finally:
            context.close()

    return applied_count
