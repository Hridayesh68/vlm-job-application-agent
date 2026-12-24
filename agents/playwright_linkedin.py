"""
Playwright Chrome LinkedIn Easy Apply Agent (2026 Native <dialog> + OmniRoute + SoM VLM)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Built against LinkedIn's live 2026 SDUI DOM:
  - Left-pane cards: `div[role="button"][componentkey^="job-card-component-ref-"]`
  - Easy Apply modal: native HTML5 `<dialog>` (as well as legacy `[role="dialog"]`)
  - Explicit `<label for="...">` resolution for React `_r_*_` input IDs
  - Force-uploads the user's website CV (`Hridayesh_Debsarma_AIML_CV.pdf`)
  - Handles text, tel, email, numeric, location typeahead, `<select>`, radios, checkboxes
  - Uses OmniRoute (`answer_bank.lookup_or_generate`) + Set-of-Mark VLM fallback
  - Stays on one search list at a time and backtracks cleanly with `page.go_back()`
  - Deduplicates via `data/applied_jobs.csv` and reports every application via `report_job`
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from playwright.sync_api import sync_playwright

import answer_bank
import applied_csv
import cv_match_scorer
import email_verifier
import llm_router
from som_vlm_fallback import SOM_INJECT_JS, SOM_CLEANUP_JS, _parse_actions

_SAMESITE_MAP = {
    "no_restriction": "None",
    "none": "None",
    "lax": "Lax",
    "strict": "Strict",
}

MODAL_SELECTOR = "dialog[open], dialog, div.jobs-easy-apply-modal, div.artdeco-modal[role='dialog']"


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


def _clean_digits_phone(raw_phone: str) -> str:
    digits = re.sub(r"\D+", "", raw_phone or "")
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[2:]
    return digits[-10:] if len(digits) >= 10 else (digits or "9064048182")


def _extract_number(text: str, default: str = "1") -> str:
    m = re.search(r"\d+(?:\.\d+)?", str(text or ""))
    if not m:
        return default
    val = m.group(0)
    if "." in val:
        try:
            f = float(val)
            return str(int(f)) if f.is_integer() else f"{f:.1f}"
        except Exception:
            return default
    return val


def _numeric_answer(label: str, config: Dict[str, Any], job_title: str, whole_only: bool = False) -> str:
    ll = label.lower()
    if any(k in ll for k in ("notice", "days to join", "how soon")):
        return "0"
    if any(k in ll for k in ("gpa", "cgpa")):
        return "8"
    if "percent" in ll or "10th" in ll or "12th" in ll:
        return "85"
    if any(k in ll for k in ("current ctc", "current salary", "present ctc")):
        return "0"
    if any(k in ll for k in ("expected ctc", "expected salary", "desired salary", "compensation")):
        if "lpa" in ll or "lakh" in ll:
            return "6"
        return "600000"
    if any(k in ll for k in ("year", "experience", "how long", "months")):
        ans = answer_bank.lookup_or_generate(
            f"{label} (Reply ONLY with a single integer between 0 and 5 based on candidate profile, e.g. 1)",
            config,
            job_profile=job_title,
        )
        num = _extract_number(ans or "1", default="1")
        return num.split(".")[0] if whole_only else num
    ans = answer_bank.lookup_or_generate(
        f"{label} (Reply ONLY with a valid number)",
        config,
        job_profile=job_title,
    )
    num = _extract_number(ans or "1", default="1")
    return num.split(".")[0] if whole_only else num


def _yes_no_decision(question: str, config: Dict[str, Any], job_title: str) -> str:
    ql = question.lower()
    if any(k in ql for k in ("sponsorship", "visa", "work permit", "criminal", "convicted", "disability", "veteran", "relatives working", "previously worked", "former employee")):
        return "No"
    if any(k in ql for k in ("authorized", "legally", "relocate", "commut", "remote", "onsite", "on-site", "hybrid", "background check", "drug test", "immediately", "bachelor", "degree", "english", "comfortable", "willing", "shift", "agree", "consent")):
        return "Yes"
    ans = (answer_bank.lookup_or_generate(
        f"{question} (Reply with ONLY 'Yes' or 'No')",
        config,
        job_profile=job_title,
    ) or "Yes").strip().lower()
    return "No" if ans.startswith("n") else "Yes"


def _playwright_som_step(page, config: Dict[str, Any], goal: str, *, max_steps: int = 2) -> bool:
    """Run Set-of-Mark VLM reasoning directly in Playwright via OmniRoute vision."""
    creds = config.get("linkedin") or {}
    profile_ctx = {
        "name": config.get("name") or "Hridayesh Debsarma",
        "email": config.get("email") or creds.get("email") or "hridayeshdebsarma6@gmail.com",
        "phone": _clean_digits_phone(str(config.get("phone") or "+91-9064048182")),
        "location": "Bengaluru, Karnataka, India",
    }
    for _ in range(max_steps):
        try:
            meta = page.evaluate(SOM_INJECT_JS) or []
            png = page.screenshot()
        except Exception as e:
            print(f"  [Playwright-SoM] Capture warning: {e}", flush=True)
            return False
        finally:
            try:
                page.evaluate(SOM_CLEANUP_JS)
            except Exception:
                pass

        prompt = (
            f"Goal: {goal}\n"
            f"Candidate context: {json.dumps(profile_ctx)}\n"
            f"Tagged elements: {json.dumps(meta[:65])}\n"
            "If you need to type the LinkedIn password, use \"__LINKEDIN_PASSWORD__\".\n"
            "Return ONLY a JSON array of actions using numeric [id] tags, e.g. "
            '[{"action":"fill","id":3,"value":"1"},{"action":"click","id":5}].'
        )
        raw = llm_router.generate_vision(prompt, png, max_tokens=350, temperature=0.1)
        actions = _parse_actions(raw or "")
        if not actions:
            return False
        did_something = False
        for act in actions:
            kind = str(act.get("action", "")).lower()
            if kind == "done":
                return did_something
            if kind == "scroll":
                page.mouse.wheel(0, 450)
                did_something = True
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
                    loc.fill(val, timeout=3000)
                    did_something = True
                elif kind == "click":
                    loc.click(timeout=3000)
                    did_something = True
                elif kind == "upload" and config.get("resume_path"):
                    loc.set_input_files(str(config["resume_path"]))
                    did_something = True
            except Exception:
                pass
        time.sleep(1.5)
        if did_something:
            return True
    return False


def _inspect_modal_fields(page) -> Dict[str, Any]:
    """Extract structured metadata of all form controls inside the open Easy Apply dialog."""
    return page.evaluate(
        """(modalSel) => {
        const modal = document.querySelector(modalSel);
        if (!modal) return {open: false};

        function labelFor(el) {
            if (el.id) {
                const lf = modal.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                if (lf && lf.innerText.trim()) return lf.innerText.trim();
            }
            const cl = el.closest('label');
            if (cl && cl.innerText.trim()) return cl.innerText.trim();
            if (el.getAttribute('aria-label')) return el.getAttribute('aria-label').trim();
            if (el.placeholder) return el.placeholder.trim();
            const fs = el.closest('fieldset');
            if (fs) {
                const leg = fs.querySelector('legend');
                if (leg && leg.innerText.trim()) return leg.innerText.trim();
            }
            let p = el.parentElement;
            for (let k = 0; k < 3 && p && p !== modal; k++) {
                const lbl = p.querySelector('label');
                if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
                p = p.parentElement;
            }
            return '';
        }

        function fieldError(el) {
            let p = el.parentElement;
            for (let k = 0; k < 4 && p && p !== modal; k++) {
                const txt = (p.innerText || '');
                const m = txt.match(/(Enter a whole number[^\\n]*|Enter a decimal[^\\n]*|Please enter a valid[^\\n]*|Please make a selection[^\\n]*|This field is required[^\\n]*|Enter a number[^\\n]*)/i);
                if (m) return m[1];
                const alertEl = p.querySelector('[role="alert"], .artdeco-inline-feedback--error');
                if (alertEl && alertEl.innerText.trim()) return alertEl.innerText.trim();
                p = p.parentElement;
            }
            return '';
        }

        // Tag every element inside modal with a stable temporary attribute
        let seq = 0;
        const textInputs = [];
        modal.querySelectorAll('input, textarea').forEach(el => {
            const t = (el.type || '').toLowerCase();
            if (['hidden', 'file', 'radio', 'checkbox', 'submit', 'button'].includes(t)) return;
            if (el.offsetParent === null) return;
            const key = 'm_in_' + (++seq);
            el.setAttribute('data-ea-key', key);
            textInputs.push({
                key,
                tag: el.tagName.toLowerCase(),
                type: t || 'text',
                inputMode: el.inputMode || '',
                role: el.getAttribute('role') || '',
                ariaAuto: el.getAttribute('aria-autocomplete') || '',
                value: (el.value || '').trim(),
                label: labelFor(el).replace(/\\s+/g, ' ').slice(0, 180),
                placeholder: (el.placeholder || '').trim(),
                required: el.required || el.getAttribute('aria-required') === 'true' || labelFor(el).includes('*'),
                error: fieldError(el)
            });
        });

        const selects = [];
        modal.querySelectorAll('select').forEach(el => {
            if (el.offsetParent === null) return;
            const key = 'm_sel_' + (++seq);
            el.setAttribute('data-ea-key', key);
            const opts = Array.from(el.options).map((o, idx) => ({
                idx,
                value: o.value,
                text: (o.innerText || o.textContent || '').trim()
            }));
            selects.push({
                key,
                value: el.value || '',
                selectedIndex: el.selectedIndex,
                label: labelFor(el).replace(/\\s+/g, ' ').slice(0, 180),
                options: opts,
                error: fieldError(el)
            });
        });

        // Group radio buttons by name (or fieldset)
        const radioMap = new Map();
        modal.querySelectorAll('input[type="radio"]').forEach(el => {
            const groupKey = el.name || ('fs_' + (Array.from(modal.querySelectorAll('fieldset')).indexOf(el.closest('fieldset'))));
            if (!radioMap.has(groupKey)) {
                const fs = el.closest('fieldset');
                const leg = fs ? (fs.querySelector('legend')?.innerText || fs.innerText.split('\\n')[0] || '') : labelFor(el);
                radioMap.set(groupKey, {question: leg.replace(/\\s+/g, ' ').trim().slice(0, 200), checked: false, options: []});
            }
            const g = radioMap.get(groupKey);
            if (el.checked) g.checked = true;
            const rkey = 'm_rad_' + (++seq);
            el.setAttribute('data-ea-key', rkey);
            let optText = '';
            if (el.id) {
                const lf = modal.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                if (lf) {
                    lf.setAttribute('data-ea-lbl', rkey);
                    optText = lf.innerText.trim();
                }
            }
            if (!optText) optText = el.value || '';
            g.options.push({key: rkey, text: optText.replace(/\\s+/g, ' ').slice(0, 100), value: el.value});
        });

        const checkboxes = [];
        modal.querySelectorAll('input[type="checkbox"]').forEach(el => {
            const ckey = 'm_chk_' + (++seq);
            el.setAttribute('data-ea-key', ckey);
            let lblText = labelFor(el);
            if (el.id) {
                const lf = modal.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                if (lf) {
                    lf.setAttribute('data-ea-lbl', ckey);
                    lblText = lf.innerText.trim() || lblText;
                }
            }
            checkboxes.push({
                key: ckey,
                checked: el.checked,
                label: (lblText || '').replace(/\\s+/g, ' ').slice(0, 180),
                required: el.required || el.getAttribute('aria-required') === 'true' || (lblText || '').includes('*'),
                error: fieldError(el)
            });
        });

        const fileInputsCount = modal.querySelectorAll('input[type="file"]').length;
        const modalText = (modal.innerText || '');
        const pageMatch = modalText.match(/\\b(\\d+\\/\\d+\\s*pages?|\\d+%)/i);
        return {
            open: true,
            progress: pageMatch ? pageMatch[1] : modalText.slice(0, 80).replace(/\\s+/g, ' '),
            fileInputsCount,
            hasResumeText: /resume|cv/i.test(modalText),
            textInputs,
            selects,
            radioGroups: Array.from(radioMap.values()),
            checkboxes
        };
    }""",
        MODAL_SELECTOR,
    )


def _fill_text_field(page, modal, field: Dict[str, Any], config: Dict[str, Any], job_title: str) -> None:
    val_now = field.get("value") or ""
    err_now = field.get("error") or ""
    if val_now and not err_now:
        return

    label = field.get("label") or field.get("placeholder") or ""
    ll = label.lower()
    ftype = field.get("type") or "text"
    err_l = err_now.lower()

    profile = config.get("profile") or {}
    autofill = config.get("autofill") or {}
    full_name = str(config.get("name") or profile.get("full_name") or autofill.get("full_name") or "Hridayesh Debsarma").strip()
    parts = full_name.split()
    first_name = parts[0] if parts else "Hridayesh"
    last_name = " ".join(parts[1:]) if len(parts) > 1 else "Debsarma"
    phone = _clean_digits_phone(str(config.get("phone") or profile.get("phone") or "+91-9064048182"))
    email = str(config.get("email") or profile.get("email") or "hridayeshdebsarma6@gmail.com")

    is_typeahead = (
        field.get("ariaAuto") == "list"
        or field.get("role") == "combobox"
        or "city" in ll
        or "location" in ll
    )
    is_numeric = (
        ftype in ("number", "range")
        or field.get("inputMode") in ("numeric", "decimal")
        or "whole number" in err_l
        or "decimal" in err_l
        or "enter a number" in err_l
        or any(k in ll for k in ("how many years", "years of", "experience in", "ctc", "salary", "compensation", "notice period", "cgpa", "gpa", "percentage"))
    )

    loc = modal.locator(f'[data-ea-key="{field["key"]}"]').first
    if loc.count() == 0:
        return

    if is_typeahead:
        city = "Bengaluru"
        loc.click(timeout=3000)
        loc.fill("")
        loc.type(city, delay=60)
        time.sleep(1.3)
        opt = page.locator("[role='listbox'] [role='option'], .basic-typeahead__selectable").first
        if opt.count() > 0 and opt.is_visible():
            opt.click(timeout=3000)
        else:
            loc.press("ArrowDown")
            time.sleep(0.2)
            loc.press("Enter")
        return

    if is_numeric:
        whole_only = "whole number" in err_l or "decimal" not in err_l
        ans = _numeric_answer(label or "Years of experience", config, job_title, whole_only=whole_only)
        loc.fill(ans)
        return

    if "first name" in ll:
        ans = first_name
    elif "last name" in ll or "surname" in ll:
        ans = last_name
    elif "full name" in ll or ll.strip(" *") == "name":
        ans = full_name
    elif ftype == "tel" or "phone" in ll or "mobile" in ll:
        ans = phone
    elif ftype == "email" or "email" in ll:
        ans = email
    elif "linkedin" in ll:
        ans = "https://www.linkedin.com/in/hridayesh-debsarma"
    elif "github" in ll or "portfolio" in ll or "website" in ll:
        ans = "https://github.com/Hridayesh68"
    elif "headline" in ll or "summary" in ll:
        ans = "AI/ML & Full-Stack Software Engineer (Python, FastAPI, React, Machine Learning)"
    else:
        ans = answer_bank.lookup_or_generate(
            label or f"Short answer for {job_title}",
            config,
            job_profile=job_title,
        ) or "Yes"

    loc.fill(str(ans).strip()[:450])


def _fill_select_field(modal, sel_info: Dict[str, Any], config: Dict[str, Any], job_title: str) -> None:
    options = sel_info.get("options") or []
    if len(options) <= 1:
        return
    cur_idx = sel_info.get("selectedIndex", 0)
    cur_opt_txt = (options[cur_idx]["text"].lower() if 0 <= cur_idx < len(options) else "")
    err_now = sel_info.get("error") or ""
    if cur_idx > 0 and "select" not in cur_opt_txt and not err_now:
        return

    label = sel_info.get("label") or ""
    ll = label.lower()
    valid_opts = [o for o in options if o["value"] and "select an option" not in o["text"].lower() and o["text"].strip()]
    if not valid_opts:
        return

    chosen_val = None
    if "country" in ll and "code" in ll:
        for o in valid_opts:
            if "india" in o["text"].lower() or "+91" in o["text"]:
                chosen_val = o["value"]
                break
    elif "email" in ll:
        chosen_val = valid_opts[0]["value"]
    elif any(o["text"].strip().lower() in ("yes", "no") for o in valid_opts):
        yn = _yes_no_decision(label, config, job_title).lower()
        for o in valid_opts:
            if o["text"].strip().lower() == yn:
                chosen_val = o["value"]
                break
    elif any(k in ll for k in ("proficiency", "english", "language")):
        for pref in ("native", "professional", "fluent", "conversational"):
            for o in valid_opts:
                if pref in o["text"].lower():
                    chosen_val = o["value"]
                    break
            if chosen_val:
                break

    if not chosen_val:
        opt_names = [o["text"] for o in valid_opts[:15]]
        ans = (answer_bank.lookup_or_generate(
            f"Question: {label}\nChoose the single best option EXACTLY from this list: {opt_names}",
            config,
            job_profile=job_title,
        ) or "").strip().lower()
        for o in valid_opts:
            if o["text"].strip().lower() in ans or ans in o["text"].strip().lower():
                chosen_val = o["value"]
                break

    if not chosen_val:
        chosen_val = valid_opts[0]["value"]

    loc = modal.locator(f'[data-ea-key="{sel_info["key"]}"]').first
    if loc.count() > 0:
        loc.select_option(value=chosen_val)


def _fill_radio_groups(modal, groups: List[Dict[str, Any]], config: Dict[str, Any], job_title: str) -> None:
    for g in groups:
        if g.get("checked"):
            continue
        opts = g.get("options") or []
        if not opts:
            continue
        q = g.get("question") or ""
        target_key = None
        if any(o["text"].strip().lower() in ("yes", "no") for o in opts):
            yn = _yes_no_decision(q, config, job_title).lower()
            for o in opts:
                if o["text"].strip().lower() == yn:
                    target_key = o["key"]
                    break
        if not target_key:
            opt_names = [o["text"] for o in opts[:10]]
            ans = (answer_bank.lookup_or_generate(
                f"Question: {q}\nPick ONE option from: {opt_names}",
                config,
                job_profile=job_title,
            ) or "").strip().lower()
            for o in opts:
                if o["text"].strip().lower() and (o["text"].strip().lower() in ans or ans in o["text"].strip().lower()):
                    target_key = o["key"]
                    break
        if not target_key:
            target_key = opts[0]["key"]

        lbl = modal.locator(f'[data-ea-lbl="{target_key}"]').first
        try:
            if lbl.count() > 0 and lbl.is_visible():
                lbl.click(timeout=2500)
            else:
                modal.locator(f'[data-ea-key="{target_key}"]').first.check(force=True, timeout=2500)
        except Exception:
            pass


def _fill_checkboxes(modal, checkboxes: List[Dict[str, Any]]) -> None:
    for c in checkboxes:
        ll = (c.get("label") or "").lower()
        # Uncheck "Follow <Company>" optional marketing box, check required/consent boxes
        if "follow " in ll and "stay up to date" in ll:
            continue
        if not c.get("checked") and (c.get("required") or c.get("error") or any(k in ll for k in ("agree", "acknowledge", "confirm", "consent", "terms", "privacy", "certify"))):
            lbl = modal.locator(f'[data-ea-lbl="{c["key"]}"]').first
            try:
                if lbl.count() > 0 and lbl.is_visible():
                    lbl.click(timeout=2500)
                else:
                    modal.locator(f'[data-ea-key="{c["key"]}"]').first.check(force=True, timeout=2500)
            except Exception:
                pass


def _dismiss_modal(page) -> None:
    try:
        modal = page.locator(MODAL_SELECTOR).first
        if modal.count() == 0:
            return
        close_btn = modal.locator("button[aria-label='Dismiss'], button[aria-label='Close'], button:has-text('Done')").first
        if close_btn.count() > 0 and close_btn.is_visible():
            close_btn.click(timeout=3000)
            time.sleep(0.8)
        discard = page.locator("button[data-control-name='discard_application_confirm_btn'], button:has-text('Discard')").first
        if discard.count() > 0 and discard.is_visible():
            discard.click(timeout=3000)
            time.sleep(0.5)
    except Exception:
        pass


def _fill_easy_apply_modal(page, config: Dict[str, Any], job_title: str) -> bool:
    """Walk up to 12 steps of LinkedIn's native <dialog> Easy Apply modal."""
    resume_path = cv_match_scorer.select_cv_for_job(job_title, "", config) or str(config.get("resume_path") or "")
    has_resume_file = bool(resume_path and Path(resume_path).is_file())
    uploaded_cv = False
    prev_sig = ""
    same_sig_count = 0

    for step in range(12):
        time.sleep(1.4)
        modal = page.locator(MODAL_SELECTOR).first
        if modal.count() == 0 or not modal.is_visible():
            break

        state = _inspect_modal_fields(page)
        if not state.get("open"):
            break

        sig = f"{state.get('progress')}|{[f.get('error') for f in state.get('textInputs', [])]}"
        if sig == prev_sig:
            same_sig_count += 1
        else:
            same_sig_count = 0
        prev_sig = sig

        print(f"  [Playwright-LinkedIn] 📝 Step {step + 1}/12 ({state.get('progress', '')}) for '{job_title}'", flush=True)

        # 1. Select matching already-uploaded LinkedIn CV (e.g. Game_CV vs AIML_CV), or upload if missing
        if not uploaded_cv and has_resume_file and (state.get("fileInputsCount", 0) > 0 or state.get("hasResumeText")):
            target_name = Path(resume_path).name.lower()
            cv_track = str(config.get("cv_track") or "").strip().lower()
            match_tokens = [target_name, target_name.replace(".pdf", "")]
            if cv_track == "game":
                match_tokens.extend(["game_cv", "game cv", "game"])
            elif cv_track == "aiml":
                match_tokens.extend(["aiml_cv", "aiml", "ai_ml", "ai/ml"])
            try:
                more_btn = modal.locator("button:has-text('Show more resumes'), button:has-text('more resume')").first
                if more_btn.count() > 0 and more_btn.is_visible():
                    more_btn.click(timeout=2000)
                    time.sleep(0.6)
            except Exception:
                pass
            selected_existing = False
            try:
                selected_existing = bool(
                    modal.evaluate(
                        """(el, tokens) => {
                        const cards = Array.from(el.querySelectorAll(
                            '[class*="resume"], [data-test-resume-card], li, div.jobs-document-upload-redesign-card__container'
                        ));
                        for (const card of cards) {
                            const txt = (card.innerText || '').toLowerCase();
                            if (!txt.includes('.pdf')) continue;
                            if (!tokens.some(t => t && txt.includes(t))) continue;
                            const btn = card.querySelector('button[aria-label*="Select" i], button[aria-label*="Choose" i], button');
                            if (btn) {
                                const btxt = (btn.innerText || btn.getAttribute('aria-label') || '').toLowerCase();
                                if (btxt.includes('selected') || btn.getAttribute('aria-pressed') === 'true') {
                                    return true;
                                }
                                if (btxt.includes('select') || btxt.includes('choose')) {
                                    btn.click();
                                    return true;
                                }
                            }
                            const radio = card.querySelector('input[type="radio"]');
                            if (radio) {
                                radio.click();
                                return true;
                            }
                        }
                        return false;
                    }""",
                        match_tokens,
                    )
                )
            except Exception:
                selected_existing = False

            if selected_existing:
                uploaded_cv = True
                print(f"  [Playwright-LinkedIn] ✅ Selected existing LinkedIn CV matching '{Path(resume_path).name}'", flush=True)
                time.sleep(1.0)
            else:
                try:
                    up_btn = modal.locator("label:has-text('Upload resume'), button:has-text('Upload resume'), span:has-text('Upload resume')").first
                    if up_btn.count() > 0 and up_btn.is_visible() and modal.locator("input[type='file']").count() == 0:
                        up_btn.click(timeout=2500)
                        time.sleep(0.6)
                except Exception:
                    pass
                file_inputs = modal.locator("input[type='file']")
                for i in range(file_inputs.count()):
                    try:
                        file_inputs.nth(i).set_input_files(resume_path)
                        uploaded_cv = True
                        print(f"  [Playwright-LinkedIn] 📄 Uploaded website CV: {Path(resume_path).name}", flush=True)
                        time.sleep(2.0)
                        break
                    except Exception as e:
                        print(f"  [Playwright-LinkedIn] ⚠️ CV upload attempt warning: {e}", flush=True)

        # 2. Fill text/tel/email/number/location inputs, selects, radios, checkboxes
        for tf in state.get("textInputs", []):
            try:
                _fill_text_field(page, modal, tf, config, job_title)
            except Exception:
                pass

        for sf in state.get("selects", []):
            try:
                _fill_select_field(modal, sf, config, job_title)
            except Exception:
                pass

        try:
            _fill_radio_groups(modal, state.get("radioGroups", []), config, job_title)
        except Exception:
            pass

        try:
            _fill_checkboxes(modal, state.get("checkboxes", []))
        except Exception:
            pass

        # If stuck on the exact same step twice, use Set-of-Mark VLM via OmniRoute
        if same_sig_count >= 1:
            print("  [Playwright-LinkedIn] 🧠 Step repeated — invoking OmniRoute Set-of-Mark VLM...", flush=True)
            _playwright_som_step(
                page,
                config,
                f"Fix any validation errors or unanswered required fields in this LinkedIn Easy Apply dialog for '{job_title}', then click Next, Review, or Submit application.",
                max_steps=2,
            )
            if same_sig_count >= 3:
                print(f"  [Playwright-LinkedIn] ⚠️ Could not resolve validation after 3 retries on '{job_title}' — dismissing modal.", flush=True)
                break

        # 3. Submit if on final step
        submit_btn = modal.locator(
            "button[aria-label*='Submit application'], button:has-text('Submit application')"
        ).first
        if submit_btn.count() > 0 and submit_btn.is_visible():
            if os.environ.get("JOBAGENT_DRY_RUN") == "1" or config.get("dry_run"):
                print(f"  [Playwright-LinkedIn] 🧪 DRY_RUN: Ready to submit '{job_title}'", flush=True)
                _dismiss_modal(page)
                return False
            submit_btn.click(timeout=5000)
            time.sleep(3.0)
            _dismiss_modal(page)
            print(f"  [Playwright-LinkedIn] 🎉 Submitted application: {job_title}", flush=True)
            return True

        # 4. Otherwise click Review or Next
        next_btn = modal.locator(
            "button[aria-label*='Review your application'], button:has-text('Review'), "
            "button[aria-label*='Continue to next step'], button:has-text('Next')"
        ).first
        if next_btn.count() > 0 and next_btn.is_visible():
            next_btn.click(timeout=5000)
            continue

        # 5. Final fallback: VLM button discovery
        if not _playwright_som_step(
            page,
            config,
            f"Click the primary Next, Review, or Submit button inside the LinkedIn Easy Apply dialog for '{job_title}'.",
            max_steps=1,
        ):
            break

    _dismiss_modal(page)
    return False


def _collect_left_pane_cards(page) -> List[Dict[str, str]]:
    """Scroll the left job list container and return unique Easy Apply cards with job_ids."""
    return page.evaluate(
        """() => {
        const cards = Array.from(document.querySelectorAll('div[role="button"][componentkey^="job-card-component-ref-"]'));
        if (cards.length > 0) {
            // Find scrollable ancestor of first card and scroll smoothly to load more cards
            let scroller = cards[0].parentElement;
            while (scroller && scroller !== document.body) {
                const st = window.getComputedStyle(scroller);
                if ((st.overflowY === 'auto' || st.overflowY === 'scroll') && scroller.scrollHeight > scroller.clientHeight) {
                    scroller.scrollTop += 900;
                    break;
                }
                scroller = scroller.parentElement;
            }
        }
        const seen = new Set();
        const out = [];
        document.querySelectorAll('div[role="button"][componentkey^="job-card-component-ref-"]').forEach(el => {
            const ck = el.getAttribute('componentkey') || '';
            const jid = ck.replace('job-card-component-ref-', '').trim();
            if (!jid || seen.has(jid)) return;
            seen.add(jid);
            const lines = (el.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
            const title = (lines[0] || '').replace(/^Selected,\\s*/i, '').slice(0, 120);
            const company = (lines[2] || lines[1] || 'LinkedIn').slice(0, 100);
            out.push({job_id: jid, compkey: ck, title, company});
        });
        return out;
    }"""
    )


def _extract_detail_title_company(page, fallback_title: str, fallback_company: str) -> Tuple[str, str]:
    try:
        parsed = urllib.parse.urlparse(page.url)
        qs = urllib.parse.parse_qs(parsed.query)
        co = (qs.get("companyName") or [""])[0].strip()
    except Exception:
        co = ""
    try:
        info = page.evaluate(
            """() => {
            const link = document.querySelector('a[href*="/jobs/view/"]');
            const t = link ? (link.innerText || '').trim() : '';
            return {title: t.slice(0, 130)};
        }"""
        )
        title = info.get("title") or fallback_title
    except Exception:
        title = fallback_title
    return (title or fallback_title or "Software Engineer"), (co or fallback_company or "LinkedIn")


def run_playwright_linkedin(config: Dict[str, Any], applied_urls: Set[str]) -> int:
    """Run Phase 1 (LinkedIn Easy Apply) in Playwright Chrome up to max_jobs."""
    cookies_json = str(config.get("linkedin_cookies") or "")
    creds = config.get("linkedin") or {}
    max_jobs = max(int(config.get("max_jobs_per_day") or 20), 5)
    keywords = list(config.get("keywords") or ["Software Engineer", "AI Engineer", "Machine Learning Engineer"])
    locations = list(config.get("locations") or ["India"])
    headless = bool(config.get("headless", False))
    applied_count = 0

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
                _playwright_som_step(
                    page,
                    config,
                    "Sign in to LinkedIn using the candidate's email and __LINKEDIN_PASSWORD__, then click Sign in.",
                    max_steps=3,
                )
                time.sleep(3)
                if not any(x in page.url.lower() for x in ("/feed", "/jobs", "/mynetwork")):
                    print("  [Playwright-LinkedIn] 🔐 Waiting up to 90s for sign-in in open Chrome window...", flush=True)
                    deadline = time.time() + 90
                    while time.time() < deadline:
                        if any(x in page.url.lower() for x in ("/feed", "/jobs", "/mynetwork")):
                            break
                        time.sleep(2)
                    if not any(x in page.url.lower() for x in ("/feed", "/jobs", "/mynetwork")):
                        print(f"  [Playwright-LinkedIn] ❌ Login not completed within 90s (URL: {page.url}).", flush=True)
                        return 0

            print(f"🚀 [Playwright-LinkedIn] Logged into LinkedIn! URL: {page.url[:80]}", flush=True)

            # Location rule: Remote anywhere (Worldwide + f_WT=2), plus All-India & top Indian cities for On-site/Hybrid
            search_location_specs = [
                ("India", "&geoId=102713980"),
                ("Worldwide (Remote)", "&geoId=92000000&f_WT=2"),
                ("Bengaluru, Karnataka, India", ""),
                ("Hyderabad, Telangana, India", ""),
                ("Pune, Maharashtra, India", ""),
                ("Mumbai, Maharashtra, India", ""),
                ("Gurugram, Haryana, India", ""),
                ("Chennai, Tamil Nadu, India", ""),
            ]
            ordered_keywords = list(dict.fromkeys(
                list(keywords) if keywords else ["Game Developer", "Unity Developer", "Unreal Engine Developer", "Game Development"]
            ))
            search_targets = [
                (kw, loc_name, extra_params, start)
                for kw in ordered_keywords[:5]
                for loc_name, extra_params in search_location_specs
                for start in (0,)
            ]
            seen_job_ids: Set[str] = set()

            for kw, loc_name, extra_params, start in search_targets:
                if applied_count >= max_jobs:
                    break
                kw_q = urllib.parse.quote(str(kw), safe="")
                loc_param = "" if extra_params and "geoId=" in extra_params else f"&location={urllib.parse.quote(loc_name, safe='')}"
                search_url = f"https://www.linkedin.com/jobs/search/?keywords={kw_q}{loc_param}{extra_params}&f_AL=true&start={start}"

                print(f"🔍 [Playwright-LinkedIn] Searching '{kw}' in '{loc_name}' ({applied_count}/{max_jobs} applied)", flush=True)
                try:
                    resp = page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                except Exception as e:
                    print(f"  [Playwright-LinkedIn] ⚠️ Search load warning: {e}", flush=True)
                    continue
                time.sleep(5)

                status = resp.status if resp else 200
                body_head = ""
                try:
                    body_head = page.inner_text("body")[:400]
                except Exception:
                    pass
                if status == 429 or "HTTP ERROR 429" in body_head or "isn’t working" in body_head:
                    print("  [Playwright-LinkedIn] ⚠️ HTTP 429 on search URL — cooling down 10s...", flush=True)
                    time.sleep(10)
                    continue

                list_url = page.url

                # Scroll left pane 3 times to load ~20-25 cards on this single search page
                cards_meta: List[Dict[str, str]] = []
                for _ in range(3):
                    cards_meta = _collect_left_pane_cards(page)
                    time.sleep(1.2)

                print(f"✅ [Playwright-LinkedIn] Found {len(cards_meta)} visible Easy Apply job cards for '{kw}'.", flush=True)

                for card_info in cards_meta:
                    if applied_count >= max_jobs:
                        break
                    jid = card_info["job_id"]
                    if jid in seen_job_ids:
                        continue
                    seen_job_ids.add(jid)

                    canonical_url = applied_csv.normalize_url(f"https://www.linkedin.com/jobs/view/{jid}")
                    if canonical_url in applied_urls:
                        print(f"  [Playwright-LinkedIn] ⏭️ Already applied: {card_info['title']} ({jid})", flush=True)
                        continue

                    try:
                        # Ensure we are on the search list page before clicking the left-pane card
                        if "/jobs/view/" in page.url:
                            page.go_back(wait_until="domcontentloaded", timeout=15000)
                            time.sleep(2.5)
                            if "jobs" not in page.url:
                                page.goto(list_url, wait_until="domcontentloaded", timeout=25000)
                                time.sleep(4)

                        card_loc = page.locator(f'div[role="button"][componentkey="{card_info["compkey"]}"]').first
                        if card_loc.count() == 0:
                            # Scroll left pane once to bring card back into DOM
                            _collect_left_pane_cards(page)
                            time.sleep(1)
                        if card_loc.count() > 0:
                            card_loc.scroll_into_view_if_needed(timeout=4000)
                            card_loc.click(timeout=4000)
                            time.sleep(2.2)
                        else:
                            continue

                        title, company = _extract_detail_title_company(page, card_info["title"], card_info["company"])

                        # CV relevance gate before clicking Easy Apply
                        jd_snippet = ""
                        try:
                            jd_snippet = (page.inner_text("main") or "")[:2500]
                        except Exception:
                            pass
                        match = cv_match_scorer.score_job(title, jd_snippet, config)
                        if not match.apply:
                            print(f"  [Playwright-LinkedIn] ⏭️ Skipped ({match.score}/100): {title} — {match.reason}", flush=True)
                            continue
                        config["_last_fit"] = {"score": match.score, "missing": []}

                        # Pick the VISIBLE Easy Apply button (avoids hidden sticky duplicate)
                        easy_btn = page.locator(
                            "button[aria-label*='Easy Apply']:visible, button:has-text('Easy Apply'):visible"
                        ).first
                        if easy_btn.count() == 0:
                            continue

                        print(f"🚀 [Playwright-LinkedIn] APPLYING ({applied_count + 1}/{max_jobs}): {title} @ {company}", flush=True)
                        easy_btn.click(timeout=5000)
                        time.sleep(2.5)

                        # Update title/company now that /jobs/view/<id>/?companyName=... may be in URL
                        title, company = _extract_detail_title_company(page, title, company)

                        if _fill_easy_apply_modal(page, config, title):
                            applied_urls.add(canonical_url)
                            applied_count += 1
                            applied_csv.record_applied("linkedin", title, company, canonical_url, "applied")
                            try:
                                email_verifier.verify_application_email("linkedin", title, company, config, job_url=canonical_url, wait_seconds=10)
                            except Exception:
                                pass
                            try:
                                from backend.services.apply_decision import report_job
                                report_job(config, "applied", title=title, company=company, url=canonical_url)
                            except Exception:
                                pass
                            print(f"✅ [Playwright-LinkedIn] Applied ({applied_count}/{max_jobs}): {title} @ {company}", flush=True)

                        # Backtrack using browser Back button to return cleanly to the search results list
                        if "/jobs/view/" in page.url:
                            page.go_back(wait_until="domcontentloaded", timeout=15000)
                            time.sleep(2.2)
                    except Exception as e:
                        print(f"  [Playwright-LinkedIn] ⚠️ Card {jid} warning: {e}", flush=True)
                        try:
                            _dismiss_modal(page)
                            if "/jobs/view/" in page.url:
                                page.go_back(wait_until="domcontentloaded", timeout=15000)
                                time.sleep(2)
                        except Exception:
                            pass
                        continue
        finally:
            context.close()

    return applied_count
