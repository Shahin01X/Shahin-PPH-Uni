"""PH-Online (CAMPUSonline / PPH Augustinum) scraper for registered exams."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from datetime import datetime
from typing import Any

from bs4 import BeautifulSoup
from google import genai
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from src.config import Settings
from src.credential_vault import CredentialVault
from src.moodle_scraper import clean_course_name

logger = logging.getLogger("moodle_briefing.phonline")

PHONLINE_BASE_URL = "https://www.ph-online.ac.at/pph-augustinum"

PHONLINE_EXAM_PARSE_INSTRUCTION = """Du erhältst Rohdaten (JSON-API-Antworten und/oder Seitentext) aus PH-Online (CAMPUSonline der PPH Augustinum) für einen eingeloggten Studierenden.

Extrahiere AUSSCHLIESSLICH Prüfungen, zu denen der/die Studierende AKTIV ANGEMELDET ist (z.B. Status „Angemeldet“, „Fixplatz“, „Bestätigt“, „REGISTERED“, „confirmed“).
IGNORIERE STRIKT:
- Prüfungen mit Status „Nicht angemeldet“, „Abgemeldet“, „DEREGISTERED“, „Storniert“, „Anmeldung möglich“ oder reine Angebotslisten ohne Anmeldung!
- Bereits benotete / abgeschlossene Prüfungen aus vergangenen Semestern (vor Oktober 2026).

Gib AUSSCHLIESSLICH ein gültiges JSON-Array zurück (kein Markdown, kein Text davor oder danach).
Jedes Objekt im Array hat exakt diese Felder:
{
  "course_name": "Kurzer, sauberer Fachname ohne LV-Nummern (z.B. 'Linguistische Grundlagen')",
  "title": "Prüfungstitel (z.B. 'Prüfung: Linguistische Grundlagen')",
  "date_iso": "YYYY-MM-DDTHH:MM" oder "YYYY-MM-DD",
  "date_label": "Lesbares deutsches Datum, z.B. 'Di, 02.02.2027'",
  "time_label": "Uhrzeit, z.B. '10:00–11:30 Uhr' oder ''",
  "location": "Hörsaal / Raum / Online falls angegeben, sonst ''",
  "examiner": "Prüfer*in falls angegeben, sonst ''",
  "status": "Angemeldet"
}

Wenn der/die Studierende aktuell zu KEINER Prüfung angemeldet ist, gib exakt `[]` zurück!
"""


class PHOnlineAuthError(RuntimeError):
    """Raised when PH-Online authentication fails."""


def _clean(text: str) -> str:
    return " ".join(str(text or "").split()).strip()


def _parse_json_array(raw_text: str) -> list[dict[str, Any]]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            text = "\n".join(lines[1:-1]).strip()
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end < start:
        return []
    try:
        parsed = json.loads(text[start : end + 1])
        return [x for x in parsed if isinstance(x, dict)] if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


class PHOnlineScraper:
    """Logs into PH-Online (PPH Augustinum) and extracts only actively registered exams."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.profile_dir = settings.phonline_profile_dir
        self.vault = CredentialVault(settings.phonline_vault_path)
        self.base_url = os.getenv("PHONLINE_BASE_URL", PHONLINE_BASE_URL).rstrip("/")

    def _get_credentials(self) -> tuple[str, str] | None:
        u = os.getenv("PHONLINE_USERNAME", "").strip()
        p = os.getenv("PHONLINE_PASSWORD", "")
        if u and p:
            return u, p
        return self.vault.load()

    def _is_on_login_page(self, page: Page) -> bool:
        url = (page.url or "").lower()
        if "/auth/" in url or "#/login" in url:
            return True
        try:
            has_kc = page.locator("#kc-login, input[name='password'], #username").count() > 0
            return bool(has_kc)
        except Exception:
            return False

    def _perform_login(self, page: Page, username: str, password: str) -> tuple[bool, str]:
        """Fill and submit the PH-Online Keycloak LDAP login form."""
        logger.info("Öffne PH-Online Login (%s)...", self.base_url)
        page.goto(f"{self.base_url}/", wait_until="domcontentloaded", timeout=35_000)
        try:
            page.wait_for_load_state("networkidle", timeout=12_000)
        except PlaywrightTimeoutError:
            pass

        if not self._is_on_login_page(page):
            return True, "Bereits in PH-Online angemeldet."

        try:
            page.wait_for_selector("#username", timeout=15_000)
            page.fill("#username", username)
            page.fill("#password", password)
            if page.locator("#kc-login").count() > 0:
                page.click("#kc-login")
            else:
                page.click("button[type='submit'], input[type='submit']")
        except Exception as exc:
            return False, f"PH-Online Login-Formular konnte nicht ausgefüllt werden: {exc}"

        try:
            page.wait_for_load_state("networkidle", timeout=20_000)
        except PlaywrightTimeoutError:
            pass
        page.wait_for_timeout(2000)

        if self._is_on_login_page(page):
            soup = BeautifulSoup(page.content(), "html.parser")
            err_el = soup.select_one(
                ".alert-error, .kc-feedback-text, #input-error, .pf-c-alert__title, [role='alert']"
            )
            err_txt = _clean(err_el.get_text(" ", strip=True)) if err_el else ""
            if err_txt:
                return False, f"PH-Online Anmeldung fehlgeschlagen: {err_txt}"
            # Check if 2FA / OTP is requested
            if page.locator("input[name='otp'], #otp").count() > 0:
                return (
                    False,
                    "PH-Online verlangt einen 2FA-Code (OTP). Automatischer Headless-Login ist hier nicht direkt möglich.",
                )
            return False, f"PH-Online Anmeldung nicht erfolgreich (URL: {page.url})."

        logger.info("PH-Online Login erfolgreich! Aktuelle URL: %s", page.url)
        return True, "PH-Online erfolgreich verbunden!"

    def login_and_save(self, username: str, password: str, remember: bool = True) -> tuple[bool, str]:
        """Verify PH-Online credentials via headless login and store them Windows-DPAPI-encrypted."""
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=True,
                locale="de-AT",
                timezone_id=self.settings.timezone_name,
                viewport={"width": 1366, "height": 900},
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                ok, msg = self._perform_login(page, username, password)
                if ok and remember:
                    self.vault.save(username, password)
                elif not ok:
                    return False, msg
                return True, msg
            finally:
                context.close()

    def _collect_exam_evidence(self, page: Page) -> dict[str, Any]:
        """Navigate CAMPUSonline exam views and capture both JSON REST payloads and rendered DOM text."""
        captured_json: list[dict[str, Any]] = []
        captured_texts: list[dict[str, str]] = []

        def on_response(resp: Any) -> None:
            try:
                url = resp.url
                ct = (resp.headers.get("content-type") or "").lower()
                if "json" not in ct or resp.status != 200:
                    return
                url_low = url.lower()
                if any(
                    kw in url_low
                    for kw in ("exam", "pruef", "registr", "anmeld", "slc.xm", "assessment", "student")
                ):
                    body = resp.text()
                    if body and len(body) > 20:
                        captured_json.append(
                            {
                                "url": url[:220],
                                "body": body[:16000],
                            }
                        )
            except Exception:
                pass

        page.on("response", on_response)

        # Try known CAMPUSonline exam registration routes & classic PL exam pages
        candidate_urls = [
            f"{self.base_url}/ee/ui/ca2/app/desktop/#/slc.xm.ex/student/exams",
            f"{self.base_url}/ee/ui/ca2/app/desktop/#/slc.xm.ex/student/exam-registrations",
            f"{self.base_url}/ee/ui/ca2/app/desktop/#/pl/ui/$ctx/wbAnmeldung.pruefAnmeldung",
            f"{self.base_url}/ee/ui/ca2/app/desktop/#/pl/ui/$ctx/wbstpcs.showSpoTree",
            f"{self.base_url}/wbAnmeldung.pruefAnmeldung",
        ]

        # Also inspect desktop home tiles to find exact exam registration link dynamically!
        try:
            page.goto(
                f"{self.base_url}/ee/ui/ca2/app/desktop/#/home",
                wait_until="domcontentloaded",
                timeout=25_000,
            )
            page.wait_for_timeout(3000)
            # Click any tile or menu item mentioning "Prüfung" / "Prüfungsanmeldung"
            tile_links = page.evaluate(
                """() => {
                    const out = [];
                    for (const el of document.querySelectorAll('a, button')) {
                        const txt = (el.innerText || el.getAttribute('aria-label') || '').trim();
                        if (/pr[üu]fungsanmeldung|meine pr[üu]fungen|pr[üu]fungstermine/i.test(txt)) {
                            out.push({ text: txt.slice(0, 80), href: el.href || '' });
                        }
                    }
                    return out;
                }"""
            )
            for item in tile_links:
                if item.get("href") and item["href"] not in candidate_urls:
                    candidate_urls.insert(0, item["href"])
            logger.info("PH-Online Desktop Prüfungs-Links gefunden: %s", [t["text"] for t in tile_links[:5]])
        except Exception as exc:
            logger.debug("PH-Online Home-Tile-Suche: %s", exc)

        visited: set[str] = set()
        for url in candidate_urls:
            if url in visited:
                continue
            visited.add(url)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=8_000)
                except PlaywrightTimeoutError:
                    pass
                page.wait_for_timeout(2000)

                # Capture main document text AND any embedded iframe text (CAMPUSonline wraps classic pages in iframes!)
                texts = []
                for frame in page.frames:
                    try:
                        ftxt = _clean(frame.inner_text("body"))
                        if ftxt and len(ftxt) > 40:
                            texts.append(ftxt)
                    except Exception:
                        pass
                combined = "\n---\n".join(texts)
                if combined and any(
                    kw in combined.lower()
                    for kw in ("prüfung", "angemeldet", "termin", "anmeldung", "datum")
                ):
                    captured_texts.append(
                        {
                            "url": page.url[:220],
                            "text": combined[:14000],
                        }
                    )
            except Exception as exc:
                logger.debug("PH-Online Route %s übersprungen: %s", url, exc)

        # Also attempt direct authenticated fetch against standard CAMPUSonline REST endpoints
        direct_rest_endpoints = [
            f"{self.base_url}/ee/rest/slc.xm.ex/student/examRegistrations",
            f"{self.base_url}/ee/rest/slc.xm.ex/student/exams",
            f"{self.base_url}/ee/rest/slc.xm.ex/exam-registrations",
        ]
        for ep in direct_rest_endpoints:
            try:
                res = page.evaluate(
                    """async (url) => {
                        try {
                            const r = await fetch(url, { credentials: 'include', headers: { 'Accept': 'application/json' } });
                            if (!r.ok) return null;
                            const txt = await r.text();
                            return txt.slice(0, 16000);
                        } catch (_) { return null; }
                    }""",
                    ep,
                )
                if res and len(res) > 20 and not res.lstrip().startswith("<"):
                    captured_json.append({"url": ep, "body": res})
            except Exception:
                pass

        logger.info(
            "PH-Online Rohdaten gesammelt: %d JSON-Antworten, %d Seitenansichten.",
            len(captured_json),
            len(captured_texts),
        )
        return {
            "json_responses": captured_json[:12],
            "page_texts": captured_texts[:6],
        }

    def _extract_registered_exams_ai(
        self, evidence: dict[str, Any], now: datetime
    ) -> list[dict[str, Any]]:
        """Use Gemini to parse ONLY actively registered exams from PH-Online JSON/DOM evidence."""
        if not evidence.get("json_responses") and not evidence.get("page_texts"):
            return []

        self.settings.validate_for_ai()
        client = genai.Client(api_key=self.settings.gemini_api_key)

        prompt = (
            f"Heutiges Datum: {now.strftime('%d.%m.%Y')} (Studienjahr 2026/27).\n"
            "Extrahiere ausschließlich AKTIV ANGEMELDETE Prüfungen aus diesen PH-Online-Daten als JSON-Array:\n\n"
            + json.dumps(evidence, ensure_ascii=False, indent=1)[:45000]
        )

        raw_response = ""
        for model_name in ("gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-4-carbon"):
            try:
                box: dict[str, Any] = {}

                def _invoke(m: str = model_name) -> None:
                    try:
                        box["interaction"] = client.interactions.create(
                            model=m,
                            input=prompt,
                            system_instruction=PHONLINE_EXAM_PARSE_INSTRUCTION,
                            generation_config={"temperature": 0.0},
                            store=False,
                            timeout=30.0,
                        )
                    except Exception as exc:
                        box["error"] = exc

                t = threading.Thread(target=_invoke, daemon=True)
                t.start()
                t.join(timeout=35.0)
                if t.is_alive():
                    raise TimeoutError(f"Timeout bei {model_name}")
                if "error" in box:
                    raise box["error"]
                txt = (box["interaction"].output_text or "").strip()
                if txt:
                    raw_response = txt
                    break
            except Exception as exc:
                logger.warning("PH-Online Prüfungs-Parsing mit %s fehlgeschlagen: %s", model_name, exc)

        parsed = _parse_json_array(raw_response)
        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        for item in parsed:
            cname = clean_course_name(str(item.get("course_name") or ""))
            title = _clean(str(item.get("title") or ""))
            date_label = _clean(str(item.get("date_label") or ""))
            if not title or not date_label:
                continue
            date_iso = str(item.get("date_iso") or "").strip() or None
            if date_iso and not re.match(r"^202[6-8]-\d{2}-\d{2}", date_iso):
                if re.match(r"^\d{4}-", date_iso):
                    continue
                date_iso = None

            sig = f"phonline|{cname.lower()}|{title.lower()[:40]}|{date_iso or date_label}"
            if sig in seen:
                continue
            seen.add(sig)

            examiner = _clean(str(item.get("examiner") or ""))
            desc = "Verbindlich angemeldete Prüfung laut PH-Online."
            if examiner:
                desc += f" Prüfer*in: {examiner}."

            results.append(
                {
                    "event_key": "ev:ph:" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16],
                    "course_id": "phonline",
                    "course_name": cname or title,
                    "title": title,
                    "category": "Prüfung",
                    "date_iso": date_iso,
                    "date_label": date_label,
                    "time_label": _clean(str(item.get("time_label") or "")),
                    "location": _clean(str(item.get("location") or "")),
                    "what_i_need": "✅ In PH-Online verbindlich angemeldet (Lichtbildausweis / Studierendenausweis mitnehmen).",
                    "description": desc,
                    "source_name": "PH-Online (Angemeldete Prüfung)",
                    "source_url": f"{self.base_url}/",
                }
            )
        return results

    def fetch_registered_exams(self) -> list[dict[str, Any]]:
        """Log into PH-Online and return all actively registered upcoming exams."""
        creds = self._get_credentials()
        if not creds:
            raise PHOnlineAuthError(
                "Noch kein PH-Online Login gespeichert. Klicke im Reiter „Termine“ auf „🎓 PH-Online verbinden“."
            )

        now = datetime.now(self.settings.tz)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=True,
                locale="de-AT",
                timezone_id=self.settings.timezone_name,
                viewport={"width": 1366, "height": 900},
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                ok, msg = self._perform_login(page, creds[0], creds[1])
                if not ok:
                    raise PHOnlineAuthError(msg)

                evidence = self._collect_exam_evidence(page)
                # Save debug snapshot locally (gitignored in data/) to inspect if needed
                debug_path = self.settings.data_dir / "phonline_last_debug.json"
                debug_path.write_text(
                    json.dumps(
                        {
                            "fetched_at": now.isoformat(),
                            "json_urls": [j["url"] for j in evidence["json_responses"]],
                            "page_urls": [t["url"] for t in evidence["page_texts"]],
                            "json_count": len(evidence["json_responses"]),
                            "page_count": len(evidence["page_texts"]),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            finally:
                context.close()

        exams = self._extract_registered_exams_ai(evidence, now)
        logger.info("PH-Online Sync abgeschlossen: %d angemeldete Prüfungen gefunden.", len(exams))
        return exams
