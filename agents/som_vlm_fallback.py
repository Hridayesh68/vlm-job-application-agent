"""
Set-of-Mark (SoM) VLM Fallback Agent
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Invoked when deterministic DOM form filling gets stuck on unknown ATS pages,
custom widgets, or dynamic login/sign-out screens.

Flow:
  1. Inject JS to tag every visible interactive element with a numbered red box
     and `data-som-id="<id>"`.
  2. Capture screenshot + compact element metadata.
  3. Send to OmniRoute VLM (`llm_router.generate_vision`) with candidate profile.
  4. Parse strict JSON action array (`fill`, `click`, `upload`, `scroll`, `done`)
     and execute on the page.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List

from selenium.webdriver.common.by import By

SOM_INJECT_JS = """
(() => {
  document.querySelectorAll('.som-tag-overlay').forEach(el => el.remove());
  const selectors = 'input, textarea, select, button, a[href], [role="button"], [role="combobox"]';
  const els = Array.from(document.querySelectorAll(selectors)).filter(el => {
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4 && r.top >= 0 && r.top < window.innerHeight + 200;
  });
  const meta = [];
  els.forEach((el, idx) => {
    const id = idx + 1;
    el.setAttribute('data-som-id', String(id));
    const r = el.getBoundingClientRect();
    const box = document.createElement('div');
    box.className = 'som-tag-overlay';
    box.textContent = '[' + id + ']';
    Object.assign(box.style, {
      position: 'fixed', left: r.left + 'px', top: r.top + 'px',
      border: '2px solid #ef4444', background: 'rgba(239,68,68,0.85)',
      color: '#fff', fontSize: '11px', fontWeight: 'bold',
      padding: '0 3px', zIndex: 2147483647, pointerEvents: 'none'
    });
    document.body.appendChild(box);
    meta.push({
      id,
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || '',
      label: (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.innerText || '').trim().slice(0, 80)
    });
  });
  return meta;
})();
"""

SOM_CLEANUP_JS = "document.querySelectorAll('.som-tag-overlay').forEach(el => el.remove());"


def _parse_actions(raw: str) -> List[Dict[str, Any]]:
    if not raw:
        return []
    m = re.search(r"\[[\s\S]*\]", raw)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def run_som_fallback(driver, config: Dict[str, Any], *, max_steps: int = 4) -> bool:
    """Run up to `max_steps` of Set-of-Mark VLM reasoning on the current page."""
    try:
        import llm_router
    except ImportError:
        return False

    profile_summary = {
        "name": config.get("name", ""),
        "email": config.get("email", ""),
        "phone": config.get("phone", ""),
        "resume_path": config.get("resume_path", ""),
    }

    for step in range(max_steps):
        try:
            meta = driver.execute_script(SOM_INJECT_JS) or []
            png_bytes = driver.get_screenshot_as_png()
        except Exception as e:
            print(f"  [SoM-VLM] Capture error: {e}")
            return False
        finally:
            try:
                driver.execute_script(SOM_CLEANUP_JS)
            except Exception:
                pass

        prompt = (
            "You are a browser automation agent completing a job application.\n"
            f"Candidate profile: {json.dumps(profile_summary)}\n"
            f"Tagged elements: {json.dumps(meta[:60])}\n"
            "Return ONLY a JSON array of next actions using the numeric [id] tags, e.g.:\n"
            '[{"action":"fill","id":12,"value":"..."},{"action":"click","id":15},{"action":"upload","id":8},{"action":"done"}]\n'
            "If the application is already submitted, return [{\"action\":\"done\"}]."
        )
        raw = llm_router.generate_vision(prompt, png_bytes, max_tokens=400, temperature=0.1)
        actions = _parse_actions(raw or "")
        if not actions:
            return False

        for act in actions:
            kind = str(act.get("action", "")).lower()
            if kind == "done":
                return True
            if kind == "scroll":
                driver.execute_script("window.scrollBy(0, 500);")
                continue
            som_id = act.get("id")
            if som_id is None:
                continue
            try:
                el = driver.find_element(By.CSS_SELECTOR, f'[data-som-id="{som_id}"]')
                if kind == "fill":
                    el.clear()
                    el.send_keys(str(act.get("value", "")))
                elif kind == "click":
                    el.click()
                elif kind == "upload" and config.get("resume_path"):
                    el.send_keys(str(config["resume_path"]))
            except Exception as e:
                print(f"  [SoM-VLM] Action {kind} on [{som_id}] failed: {e}")
        time.sleep(1.5)

    return False
