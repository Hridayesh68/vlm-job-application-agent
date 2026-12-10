"""
Playwright Chrome Naukri Auto-Applier
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Replaces the broken Selenium Naukri selectors in `other_platforms.py`:
  - Logs in via Naukri email/password in a persistent Chrome profile.
  - Searches clean Naukri URLs (`/<kw>-jobs-in-india?pageNo=<p>`) across keywords.
  - Skips any job already in `data/applied_jobs.csv` (never applies twice).
  - Clicks Apply, fills Naukri chatbot/modal questions via `answer_bank`
    (OmniRoute), records to `data/applied_jobs.csv` + `report_job()`.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, Set

from playwright.sync_api import sync_playwright

import answer_bank
import applied_csv


def run_playwright_naukri(config: Dict[str, Any], applied_urls: Set[str]) -> int:
    creds = config.get("naukri") or {}
    email = str(creds.get("email") or "").strip()
    password = str(creds.get("password") or "").strip()
    if not email or not password or password == "GOOGLE_AUTH_ONLY":
        print("  [Playwright-Naukri] ❌ Naukri email/password not configured.", flush=True)
        return 0

    max_jobs = max(int(config.get("max_jobs_per_day") or 20), 20)
    keywords = config.get("keywords") or ["AI ML Engineer", "Software Engineer", "Python Developer"]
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
            time.sleep(3)

            if "login" in page.url.lower() or "nlogin" in page.url.lower():
                page.goto("https://www.naukri.com/nlogin/login", wait_until="domcontentloaded", timeout=30000)
                time.sleep(2)
                try:
                    page.fill("#usernameField", email)
                    page.fill("#passwordField", password)
                    page.click("button[type='submit']")
                    time.sleep(5)
                except Exception as e:
                    print(f"  [Playwright-Naukri] ⚠️ Login form error: {e}", flush=True)

            print(f"🚀 [Playwright-Naukri] Active URL: {page.url[:80]}", flush=True)

            for kw in keywords[:4]:
                if applied_count >= max_jobs:
                    break
                slug = str(kw).lower().strip().replace(" ", "-")
                for pg in (1, 2):
                    if applied_count >= max_jobs:
                        break
                    search_url = f"https://www.naukri.com/{slug}-jobs-in-india?pageNo={pg}"
                    print(f"🔍 [Playwright-Naukri] Searching {search_url} ({applied_count}/{max_jobs})", flush=True)
                    try:
                        page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                        time.sleep(4)
                    except Exception:
                        continue

                    links = page.locator("a.title, a[href*='job-listings-']")
                    urls = []
                    for i in range(min(links.count(), 25)):
                        try:
                            href = links.nth(i).get_attribute("href") or ""
                            norm = applied_csv.normalize_url(href)
                            if norm and "naukri.com" in norm and norm not in applied_urls and norm not in urls:
                                urls.append(norm)
                        except Exception:
                            pass

                    print(f"✅ [Playwright-Naukri] Found {len(urls)} unapplied job links on page {pg}.", flush=True)
                    for job_url in urls:
                        if applied_count >= max_jobs:
                            break
                        try:
                            page.goto(job_url, wait_until="domcontentloaded", timeout=25000)
                            time.sleep(2.5)
                            title = (page.title() or kw)[:120]

                            apply_btn = page.locator(
                                "button#apply-button, button.apply-button, button:has-text('Apply')"
                            ).first
                            if apply_btn.count() == 0 or not apply_btn.is_visible():
                                continue
                            btn_txt = (apply_btn.inner_text() or "").lower()
                            if "already applied" in btn_txt:
                                applied_urls.add(job_url)
                                continue
                            if "company site" in btn_txt:
                                continue

                            if os.environ.get("JOBAGENT_DRY_RUN") == "1":
                                continue

                            apply_btn.click()
                            time.sleep(2.5)

                            # Handle Naukri chatbot / question inputs if any appear
                            inputs = page.locator("input[type='text']:visible, input[type='number']:visible, textarea:visible")
                            for idx in range(min(inputs.count(), 6)):
                                inp = inputs.nth(idx)
                                try:
                                    if (inp.input_value() or "").strip():
                                        continue
                                    q = inp.get_attribute("placeholder") or inp.get_attribute("aria-label") or f"Naukri question for {title}"
                                    ans = answer_bank.lookup_or_generate(q, config, job_profile=title) or "1"
                                    inp.fill(str(ans)[:300])
                                except Exception:
                                    pass

                            save_btn = page.locator("div.sendMsg, button:has-text('Save'), button:has-text('Submit')").first
                            if save_btn.count() > 0 and save_btn.is_visible():
                                save_btn.click()
                                time.sleep(1.5)

                            applied_urls.add(job_url)
                            applied_count += 1
                            applied_csv.record_applied("naukri", title, "Naukri", job_url, "applied")
                            try:
                                from backend.services.apply_decision import report_job
                                report_job(config, "applied", title=title, company="Naukri", url=job_url)
                            except Exception:
                                pass
                            print(f"✅ [Playwright-Naukri] Applied ({applied_count}/{max_jobs}): {title}", flush=True)
                        except Exception as e:
                            print(f"  [Playwright-Naukri] ⚠️ Job error: {e}", flush=True)
                            continue
        finally:
            context.close()

    return applied_count
