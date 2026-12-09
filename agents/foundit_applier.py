"""
Foundit (foundit.in) Auto-Applier — Dual-Auth (Session Cookies + Email/Password)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
1. Logs in via stored Foundit session cookies first, falling back to email/password.
2. Searches jobs using CV-derived keywords and locations (no Hugging Face dataset).
3. Attempts every unapplied job (no-skip mode) and clicks Quick Apply / Apply.
4. Delegates any form questions to smart_form_filler + uploads the user's CV PDF.
"""
from __future__ import annotations

import json
import time
import urllib.parse
from typing import Dict, Any, Set

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

import smart_form_filler


def _try_cookie_login(driver, cookies_json: str) -> bool:
    if not cookies_json:
        return False
    try:
        cookies = json.loads(cookies_json)
        if not isinstance(cookies, list) or not cookies:
            return False
        driver.get("https://www.foundit.in/")
        time.sleep(2)
        added = 0
        for c in cookies:
            if not isinstance(c, dict) or not c.get("name") or not c.get("value"):
                continue
            cookie = {
                "name": c["name"],
                "value": c["value"],
                "path": c.get("path", "/"),
            }
            if c.get("domain"):
                cookie["domain"] = c["domain"]
            try:
                driver.add_cookie(cookie)
                added += 1
            except Exception:
                pass
        if added:
            driver.refresh()
            time.sleep(2.5)
            return "login" not in driver.current_url.lower()
    except Exception as e:
        print(f"  [Foundit] Cookie login warning: {e}")
    return False


def _try_password_login(driver, email: str, password: str) -> bool:
    if not email or not password:
        return False
    try:
        driver.get("https://www.foundit.in/rio/login")
        wait = WebDriverWait(driver, 12)
        email_inp = wait.until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "input[type='email'], input[name='username'], input[id*='signInName']"))
        )
        email_inp.clear()
        email_inp.send_keys(email)
        pw_inp = driver.find_element(By.CSS_SELECTOR, "input[type='password']")
        pw_inp.clear()
        pw_inp.send_keys(password)
        btn = driver.find_element(By.CSS_SELECTOR, "button[type='submit'], input[type='submit']")
        smart_form_filler.try_click(driver, btn)
        time.sleep(4)
        return "login" not in driver.current_url.lower()
    except Exception as e:
        print(f"  [Foundit] Password login failed: {e}")
        return False


def apply_foundit(driver, config: Dict[str, Any], applied_urls: Set[str]) -> int:
    """Search and apply to jobs on Foundit.in. Returns number of attempted applications."""
    creds = config.get("foundit") or {}
    cookies_json = config.get("foundit_cookies") or ""

    logged_in = _try_cookie_login(driver, cookies_json)
    if not logged_in:
        logged_in = _try_password_login(driver, creds.get("email", ""), creds.get("password", ""))
    if not logged_in:
        print("  [Foundit] Proceeding without confirmed login (will still attempt public/quick-apply forms).")

    keywords = config.get("keywords") or ["software engineer"]
    locations = config.get("locations") or [""]
    applied_count = 0

    for kw in keywords[:5]:
        loc = locations[0] if locations else ""
        q = urllib.parse.quote_plus(str(kw))
        l = urllib.parse.quote_plus(str(loc))
        search_url = f"https://www.foundit.in/srp/results?query={q}" + (f"&locations={l}" if l else "")
        print(f"  [Foundit] Searching: {kw} ({loc or 'Any'})")
        try:
            driver.get(search_url)
            time.sleep(3)
        except Exception as e:
            print(f"  [Foundit] Search load error: {e}")
            continue

        cards = driver.find_elements(By.CSS_SELECTOR, "a[href*='/job/'], .card-apply-content a")
        job_links = []
        for c in cards:
            href = c.get_attribute("href") or ""
            if "/job/" in href and href not in applied_urls and href not in job_links:
                job_links.append(href)

        for url in job_links[:10]:
            try:
                driver.get(url)
                time.sleep(2.5)
                title = (driver.title or kw)[:120]

                # Prefer Quick Apply / Apply buttons directly
                apply_btns = driver.find_elements(
                    By.XPATH,
                    "//button[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'apply')]"
                    " | //a[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'apply')]",
                )
                clicked = False
                for b in apply_btns:
                    if b.is_displayed() and b.is_enabled():
                        if smart_form_filler.try_click(driver, b):
                            clicked = True
                            break

                if not clicked:
                    continue

                time.sleep(2)
                # Fill any modal or redirected form fields using CV + profile + OmniRoute fallback
                try:
                    smart_form_filler.fill_form(driver, config)
                except Exception:
                    pass

                applied_urls.add(url)
                applied_count += 1
                try:
                    from backend.services.apply_decision import report_job
                    report_job(config, "applied", title=title, company="Foundit", url=url)
                except Exception:
                    pass
                print(f"  [Foundit] ✅ Applied/Attempted: {title}")
            except Exception as e:
                print(f"  [Foundit] ⚠️ Error on {url}: {e}")
                continue

    return applied_count
