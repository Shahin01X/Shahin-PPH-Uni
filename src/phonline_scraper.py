"""PH-Online (CAMPUSonline / PPH Augustinum) scraper for registered exams.

Combines:
1. Personal Calendar CSV export (`wbKalender.wbExport`, EREIGNIS_TYP == 'Prüfungstermin')
   for exact dates, start/end times, and rooms.
2. `slc.xm.exr/registered-exams` JSON (`examOffers`) for exam mode (Mündlich/Schriftlich),
   permitted tools/materials (Hilfsmittel), comments, and deregistration deadlines.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
from datetime import datetime
from typing import Any

from bs4 import BeautifulSoup
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from src.config import Settings
from src.credential_vault import CredentialVault
from src.moodle_scraper import clean_course_name

logger = logging.getLogger("moodle_briefing.phonline")

PHONLINE_BASE_URL = "https://www.ph-online.ac.at/pph-augustinum"
WEEKDAYS_DE = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


class PHOnlineAuthError(RuntimeError):
    """Raised when PH-Online authentication fails."""


def _clean(text: Any) -> str:
    return " ".join(str(text or "").split()).strip()


def _lang_val(obj: Any) -> str:
    """Extract German value from a CAMPUSonline langdata object."""
    if isinstance(obj, str):
        return _clean(obj)
    if not isinstance(obj, dict):
        return ""
    if obj.get("value"):
        return _clean(obj["value"])
    trans = (obj.get("translations") or {}).get("translation") or []
    for t in trans:
        if isinstance(t, dict) and t.get("lang") == "de" and t.get("value"):
            return _clean(t["value"])
    for t in trans:
        if isinstance(t, dict) and t.get("value"):
            return _clean(t["value"])
    return ""


def _fmt_iso_date_de(date_iso: str) -> str:
    try:
        dt = datetime.fromisoformat(date_iso[:10])
        return f"{WEEKDAYS_DE[dt.weekday()]}, {dt.strftime('%d.%m.%Y')}"
    except ValueError:
        return date_iso


def _fmt_iso_dt_de(dt_iso: str) -> str:
    try:
        dt = datetime.fromisoformat(dt_iso[:19])
        return dt.strftime("%d.%m.%Y %H:%M Uhr")
    except ValueError:
        return dt_iso


class PHOnlineScraper:
    """Logs into PH-Online (PPH Augustinum) and extracts all actively registered exams."""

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
            return page.locator("#kc-login, input[name='password'], #username").count() > 0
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
        page.wait_for_timeout(1500)

        if self._is_on_login_page(page):
            soup = BeautifulSoup(page.content(), "html.parser")
            err_el = soup.select_one(
                ".alert-error, .kc-feedback-text, #input-error, .pf-c-alert__title, [role='alert']"
            )
            err_txt = _clean(err_el.get_text(" ", strip=True)) if err_el else ""
            if err_txt:
                return False, f"PH-Online Anmeldung fehlgeschlagen: {err_txt}"
            if page.locator("input[name='otp'], #otp").count() > 0:
                return (
                    False,
                    "PH-Online verlangt einen 2FA-Code (OTP). Automatischer Headless-Login ist hier nicht direkt möglich.",
                )
            return False, f"PH-Online Anmeldung nicht erfolgreich (URL: {page.url})."

        logger.info("PH-Online Login erfolgreich!")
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

    def _fetch_exam_offers_json(self, page: Page) -> list[dict[str, Any]]:
        """Navigate to 'Meine Prüfungen' and intercept the full slc.xm.exr/registered-exams JSON."""
        try:
            page.goto(
                f"{self.base_url}/ee/ui/ca2/app/desktop/#/home",
                wait_until="networkidle",
                timeout=25_000,
            )
            page.wait_for_timeout(800)
            with page.expect_response(
                lambda r: "slc.xm.exr/registered-exams" in r.url
                and "$filter" in r.url
                and r.status == 200,
                timeout=25_000,
            ) as resp_info:
                page.locator("a", has_text="Meine Prüfungen").first.click()
            payload = resp_info.value.json()
            offers = payload.get("examOffers") if isinstance(payload, dict) else []
            if isinstance(offers, list):
                logger.info("PH-Online examOffers geladen: %d Einträge.", len(offers))
                return offers
        except Exception as exc:
            logger.warning("PH-Online examOffers Abruf fehlgeschlagen (nutze Kalender-CSV): %s", exc)
        return []

    def _fetch_calendar_csv_exams(self, page: Page) -> list[dict[str, Any]]:
        """Download the Personal Calendar UTF-8 CSV export and extract all 'Prüfungstermin' rows."""
        try:
            page.goto(
                f"{self.base_url}/wbKalender.wbExport?pMode=I",
                wait_until="domcontentloaded",
                timeout=25_000,
            )
            page.wait_for_timeout(800)
            page.locator("input[name='pOutputFormat'][value='2']").check()
            page.locator("input[name='pCharset'][value='UTF8']").check()
            with page.expect_download(timeout=20_000) as dl_info:
                page.locator("a, button, input[type='submit'], input[type='button']").filter(
                    has_text="Download"
                ).last.click()
            dl_path = dl_info.value.path()
            if not dl_path:
                return []
            csv_text = open(dl_path, encoding="utf-8-sig", errors="replace").read()
            reader = csv.DictReader(io.StringIO(csv_text))
            rows = []
            for row in reader:
                ev_type = _clean(row.get("EREIGNIS_TYP") or "").lower()
                if "prüf" in ev_type or "pruef" in ev_type:
                    rows.append(row)
            logger.info("PH-Online Kalender-CSV geladen: %d Prüfungszeilen.", len(rows))
            return rows
        except Exception as exc:
            logger.warning("PH-Online Kalender-CSV Export fehlgeschlagen: %s", exc)
            return []

    def _merge_offers_and_calendar(
        self,
        offers: list[dict[str, Any]],
        cal_rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Deterministically combine Personal Calendar exam slots with examOffers metadata."""
        # Index examOffers by normalized course name (for mode, tools, comment, deregistration deadline)
        offers_by_course: dict[str, dict[str, Any]] = {}
        for off in offers:
            cname = clean_course_name(_lang_val(off.get("courseName")))
            if not cname:
                continue
            offers_by_course[cname.lower()] = off

        # Group calendar rows by (course_name, date, start_time, end_time) to merge multi-room exams cleanly
        grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for row in cal_rows:
            raw_title = _clean(row.get("TITEL") or "")
            cname = clean_course_name(raw_title)
            datum = _clean(row.get("DATUM") or "")  # DD.MM.YYYY
            von = _clean(row.get("VON") or "")      # HH:MM
            bis = _clean(row.get("BIS") or "")      # HH:MM
            ort = _clean(row.get("ORT") or "")
            note = _clean(row.get("ANMERKUNG") or "")
            lecturer = _clean(row.get("VORTRAGENDER_KONTAKTPERSON") or "")
            if not cname or not datum:
                continue

            try:
                dt = datetime.strptime(datum, "%d.%m.%Y")
                date_part = dt.strftime("%Y-%m-%d")
                date_label = f"{WEEKDAYS_DE[dt.weekday()]}, {datum}"
            except ValueError:
                date_part = ""
                date_label = datum

            is_all_day = (von == "00:00" and bis in {"23:59", "23:55", "00:00"})
            date_iso = (
                f"{date_part}T{von}"
                if (date_part and von and not is_all_day)
                else (date_part or None)
            )
            time_label = "" if is_all_day else (f"{von}–{bis} Uhr" if (von and bis) else (f"{von} Uhr" if von else ""))

            key = (cname.lower(), date_part, von, bis)
            if key not in grouped:
                grouped[key] = {
                    "course_name": cname,
                    "date_iso": date_iso,
                    "date_label": date_label,
                    "time_label": time_label,
                    "rooms": [ort] if ort else [],
                    "note": note,
                    "lecturer": lecturer,
                }
            else:
                if ort and ort not in grouped[key]["rooms"]:
                    grouped[key]["rooms"].append(ort)

        results: list[dict[str, Any]] = []
        seen_courses: set[str] = set()

        for entry in grouped.values():
            cname = entry["course_name"]
            seen_courses.add(cname.lower())
            offer = offers_by_course.get(cname.lower(), {})

            mode = _lang_val(offer.get("examMode"))
            tools = _clean(offer.get("exExamPlanningTools") or "")
            comment = _clean(offer.get("exExamPlanningComment") or "")
            dereg_iso = (offer.get("deRegistrationEnd") or {}).get("value") or ""

            title = f"Prüfung: {cname}"
            if mode:
                title += f" ({mode})"

            needs: list[str] = ["✅ In PH-Online verbindlich angemeldet (Studierendenausweis/Lichtbildausweis mitnehmen)."]
            if tools:
                needs.append(f"Erlaubte Hilfsmittel: {tools}.")
            if comment:
                needs.append(f"Hinweis: {comment}.")
            if entry["note"]:
                needs.append(entry["note"])

            desc_parts = ["Angemeldeter Prüfungstermin aus deinem persönlichen PH-Online-Kalender."]
            if entry["lecturer"]:
                desc_parts.append(f"Prüfer*in: {entry['lecturer']}.")
            if dereg_iso:
                desc_parts.append(f"Abmeldefrist bis {_fmt_iso_dt_de(dereg_iso)}.")

            sig = f"phonline|{cname.lower()}|{entry['date_iso'] or entry['date_label']}"
            results.append(
                {
                    "event_key": "ev:ph:" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16],
                    "course_id": "phonline",
                    "course_name": cname,
                    "title": title,
                    "category": "Prüfung",
                    "date_iso": entry["date_iso"],
                    "date_label": entry["date_label"],
                    "time_label": entry["time_label"],
                    "location": " / ".join(entry["rooms"]),
                    "what_i_need": " ".join(needs),
                    "description": " ".join(desc_parts),
                    "source_name": "PH-Online Kalender (Angemeldete Prüfung)",
                    "source_url": f"{self.base_url}/ee/ui/ca2/app/desktop/#/slc.xm.exr/exExamMyRegistration?$ctx=lang=DE",
                }
            )

        # Fallback: include any registered examOffer that was NOT yet in the Personal Calendar CSV
        for cname_low, offer in offers_by_course.items():
            if cname_low in seen_courses:
                continue
            cname = clean_course_name(_lang_val(offer.get("courseName")))
            exam_date_raw = (
                (offer.get("examDate") or {}).get("value")
                or (offer.get("exExamDate") or {}).get("value")
                or (offer.get("dateFrom") or {}).get("value")
                or ""
            )
            if not exam_date_raw:
                continue
            date_iso = str(exam_date_raw)[:16]
            date_label = _fmt_iso_date_de(date_iso)
            time_label = f"{date_iso[11:16]} Uhr" if len(date_iso) >= 16 and date_iso[11:16] != "00:00" else ""
            mode = _lang_val(offer.get("examMode"))
            tools = _clean(offer.get("exExamPlanningTools") or "")
            comment = _clean(offer.get("exExamPlanningComment") or "")
            dereg_iso = (offer.get("deRegistrationEnd") or {}).get("value") or ""

            title = f"Prüfung: {cname}" + (f" ({mode})" if mode else "")
            needs = ["✅ In PH-Online verbindlich angemeldet (Studierendenausweis mitnehmen)."]
            if tools:
                needs.append(f"Hilfsmittel: {tools}.")
            if comment:
                needs.append(f"Hinweis: {comment}.")
            desc = "Verbindlich angemeldete Prüfung aus PH-Online."
            if dereg_iso:
                desc += f" Abmeldefrist bis {_fmt_iso_dt_de(dereg_iso)}."

            sig = f"phonline|{cname.lower()}|{date_iso}"
            results.append(
                {
                    "event_key": "ev:ph:" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16],
                    "course_id": "phonline",
                    "course_name": cname,
                    "title": title,
                    "category": "Prüfung",
                    "date_iso": date_iso,
                    "date_label": date_label,
                    "time_label": time_label,
                    "location": _clean(_lang_val(offer.get("roomName") or offer.get("location"))),
                    "what_i_need": " ".join(needs),
                    "description": desc,
                    "source_name": "PH-Online (Angemeldete Prüfung)",
                    "source_url": f"{self.base_url}/ee/ui/ca2/app/desktop/#/slc.xm.exr/exExamMyRegistration?$ctx=lang=DE",
                }
            )

        results.sort(key=lambda x: x.get("date_iso") or "9999-12-31")
        return results

    def fetch_registered_exams(self) -> list[dict[str, Any]]:
        """Log into PH-Online and return ALL actively registered upcoming exams."""
        creds = self._get_credentials()
        if not creds:
            raise PHOnlineAuthError(
                "Noch kein PH-Online Login gespeichert. Klicke im Reiter „Termine“ auf „🎓 PH-Online verbinden“."
            )

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=True,
                locale="de-AT",
                timezone_id=self.settings.timezone_name,
                viewport={"width": 1366, "height": 900},
                accept_downloads=True,
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                ok, msg = self._perform_login(page, creds[0], creds[1])
                if not ok:
                    raise PHOnlineAuthError(msg)

                offers = self._fetch_exam_offers_json(page)
                cal_rows = self._fetch_calendar_csv_exams(page)
            finally:
                context.close()

        exams = self._merge_offers_and_calendar(offers, cal_rows)
        logger.info("PH-Online Sync abgeschlossen: %d angemeldete Prüfungen übernommen.", len(exams))
        return exams
