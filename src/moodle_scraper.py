"""Playwright-based Moodle scraper with persistent SSO/2FA session support."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from src.config import Settings
from src.credential_vault import CredentialVault
from src.storage import (
    MoodleAnnouncement,
    MoodleCourse,
    MoodleMaterial,
    MoodleSnapshot,
    MoodleTask,
)

logger = logging.getLogger("moodle_briefing.scraper")


class SessionExpiredError(RuntimeError):
    """Raised when Moodle redirects to a login / SSO page or session is invalid."""


GERMAN_MONTHS: dict[str, int] = {
    "jan": 1,
    "jän": 1,
    "januar": 1,
    "jänner": 1,
    "feb": 2,
    "februar": 2,
    "mär": 3,
    "mar": 3,
    "märz": 3,
    "apr": 4,
    "april": 4,
    "mai": 5,
    "may": 5,
    "jun": 6,
    "juni": 6,
    "jul": 7,
    "juli": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "okt": 10,
    "oct": 10,
    "oktober": 10,
    "nov": 11,
    "november": 11,
    "dez": 12,
    "dec": 12,
    "dezember": 12,
}

MODTYPE_LABELS: dict[str, str] = {
    "resource": "Datei/Skript",
    "folder": "Ordner",
    "url": "Link",
    "page": "Textseite",
    "book": "Buch/Skript",
    "assign": "Aufgabe/Abgabe",
    "quiz": "Test/Quiz",
    "forum": "Forum",
    "h5pactivity": "Interaktive Aktivität",
    "lti": "Externes Tool",
    "choice": "Abstimmung",
    "feedback": "Feedback",
    "workshop": "Workshop",
    "bigbluebuttonbn": "Online-Meeting",
    "zoom": "Zoom-Meeting",
    "scorm": "Lernpaket",
    "label": "Textfeld",
    "glossary": "Glossar",
    "wiki": "Wiki",
    "questionnaire": "Fragebogen",
    "scheduler": "Terminplaner",
}


def parse_moodle_datetime(raw: str | int | float | None, tz: Any, now: datetime) -> datetime | None:
    """Parse Unix timestamps, ISO strings, or common German Moodle date formats."""
    if raw is None:
        return None

    if isinstance(raw, (int, float)):
        if raw <= 0:
            return None
        return datetime.fromtimestamp(raw, tz=tz)

    text = " ".join(str(raw).strip().split())
    if not text:
        return None

    # Pure Unix timestamp as string
    if text.isdigit() and len(text) >= 9:
        try:
            return datetime.fromtimestamp(int(text), tz=tz)
        except (ValueError, OSError):
            pass

    # ISO-8601 format (e.g. from <time datetime="...">)
    iso_candidate = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)
    except ValueError:
        pass

    lower = text.lower()

    # Relative German labels: "Heute, 14:30", "Gestern, 09:15", "Morgen, 23:59"
    rel_match = re.search(
        r"\b(heute|gestern|morgen|today|yesterday|tomorrow)\b(?:[^0-9]*(\d{1,2}):(\d{2}))?",
        lower,
    )
    if rel_match:
        keyword = rel_match.group(1)
        hour = int(rel_match.group(2)) if rel_match.group(2) else 23
        minute = int(rel_match.group(3)) if rel_match.group(3) else 59
        delta_days = 0
        if keyword in {"gestern", "yesterday"}:
            delta_days = -1
        elif keyword in {"morgen", "tomorrow"}:
            delta_days = 1
        target = now + timedelta(days=delta_days)
        return target.replace(hour=hour, minute=minute, second=0, microsecond=0)

    # Numeric format: "03.12.2026, 23:59" or "03.12.26 14:00"
    num_match = re.search(
        r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})(?:[^\d]*(\d{1,2}):(\d{2}))?",
        text,
    )
    if num_match:
        day, month, year_str = int(num_match.group(1)), int(num_match.group(2)), num_match.group(3)
        year = int(year_str) + 2000 if len(year_str) == 2 else int(year_str)
        hour = int(num_match.group(4)) if num_match.group(4) else 23
        minute = int(num_match.group(5)) if num_match.group(5) else 59
        try:
            return datetime(year, month, day, hour, minute, tzinfo=tz)
        except ValueError:
            pass

    # Written German month: "Donnerstag, 3. Dezember 2026, 23:59" or "3. Dez. 2026 14:15"
    word_match = re.search(
        r"(\d{1,2})\.?\s+([A-Za-zÄÖÜäöüß]+)\.?\s+(\d{4})(?:[^\d]*(\d{1,2}):(\d{2}))?",
        text,
    )
    if word_match:
        day = int(word_match.group(1))
        month_token = word_match.group(2).lower().rstrip(".")
        year = int(word_match.group(3))
        month = GERMAN_MONTHS.get(month_token) or GERMAN_MONTHS.get(month_token[:3])
        if month:
            hour = int(word_match.group(4)) if word_match.group(4) else 23
            minute = int(word_match.group(5)) if word_match.group(5) else 59
            try:
                return datetime(year, month, day, hour, minute, tzinfo=tz)
            except ValueError:
                pass

    return None


def format_dt_de(dt: datetime | None) -> str:
    if dt is None:
        return "Kein genaues Datum"
    weekdays = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
    return f"{weekdays[dt.weekday()]}, {dt.strftime('%d.%m.%Y %H:%M')}"


def _extract_query_id(url: str, key: str = "id") -> str:
    parsed = urlparse(url)
    vals = parse_qs(parsed.query).get(key)
    return vals[0] if vals else ""


def _clean_text(text: str) -> str:
    return " ".join(text.split()).strip()


def clean_course_name(name: str) -> str:
    """Strip university semester/module codes like '2026W_BP13DE0200_' from course names."""
    cleaned = _clean_text(name)
    stripped = re.sub(
        r"^(?:\d{4}[WSws][_-]+|[A-Z]{2,6}\d[A-Z0-9]{2,}[_-]+)+",
        "",
        cleaned,
    ).strip(" _-–:")
    return stripped or cleaned


def clean_task_title(title: str) -> str:
    """Remove redundant Moodle timeline suffixes like ' ist fällig.'."""
    cleaned = _clean_text(title)
    cleaned = re.sub(r"\s+(?:ist fällig|is due)\.?\s*$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip() or _clean_text(title)


def normalize_activity_url(url: str) -> str:
    """Strip '&action=editsubmission' so Moodle shows the status overview table instead of the edit form."""
    if not url:
        return ""
    if "/mod/assign/view.php" in url:
        cmid = _extract_query_id(url, "id")
        if cmid:
            parsed = urlparse(url)
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?id={cmid}"
    return url


class MoodleScraper:
    """Handles persistent browser login and data extraction from Moodle."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_host = urlparse(settings.moodle_base_url).netloc.lower()
        self.cookies_file = settings.profile_dir / "session_cookies.json"
        self.vault = CredentialVault(settings.vault_path)

    def _get_auto_login_credentials(self) -> tuple[str, str] | None:
        """Return Moodle credentials from env vars (GitHub Actions / cloud) or local Windows DPAPI vault."""
        env_user = os.getenv("MOODLE_USERNAME", "").strip()
        env_pass = os.getenv("MOODLE_PASSWORD", "")
        if env_user and env_pass:
            return env_user, env_pass
        return self.vault.load()

    def _save_cookies(self, context: BrowserContext) -> None:
        """Persist browser cookies (including MoodleSession session cookies) to disk."""
        try:
            cookies = context.cookies()
            self.settings.profile_dir.mkdir(parents=True, exist_ok=True)
            self.cookies_file.write_text(
                json.dumps(cookies, ensure_ascii=False), encoding="utf-8"
            )
            logger.debug("%d Browser-Cookies gespeichert.", len(cookies))
        except Exception as exc:
            logger.debug("Cookies konnten nicht gespeichert werden: %s", exc)

    def _restore_cookies(self, context: BrowserContext) -> None:
        """Restore previously saved session cookies (e.g. MoodleSession) into the browser."""
        if not self.cookies_file.exists():
            return
        try:
            raw_cookies = json.loads(self.cookies_file.read_text(encoding="utf-8"))
            if not isinstance(raw_cookies, list) or not raw_cookies:
                return
            sanitized: list[dict[str, Any]] = []
            for c in raw_cookies:
                item: dict[str, Any] = {
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c["domain"],
                    "path": c.get("path", "/"),
                    "httpOnly": bool(c.get("httpOnly", False)),
                    "secure": bool(c.get("secure", False)),
                }
                if c.get("sameSite") in {"Strict", "Lax", "None"}:
                    item["sameSite"] = c["sameSite"]
                # Preserve non-session expiry; omit expires=-1 so Playwright treats it as a valid session cookie
                exp = c.get("expires")
                if isinstance(exp, (int, float)) and exp > 0:
                    item["expires"] = exp
                sanitized.append(item)
            if sanitized:
                context.add_cookies(sanitized)
                logger.debug("%d gespeicherte Cookies wiederhergestellt.", len(sanitized))
        except Exception as exc:
            logger.debug("Cookies konnten nicht wiederhergestellt werden: %s", exc)

    def _launch_context(self, playwright: Any, headless: bool, restore_cookies: bool = True) -> BrowserContext:
        self.settings.profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.settings.profile_dir),
                headless=headless,
                locale="de-AT",
                timezone_id=self.settings.timezone_name,
                viewport={"width": 1366, "height": 900},
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
            )
            context.set_default_timeout(20_000)
            if restore_cookies:
                self._restore_cookies(context)
            return context
        except Exception as exc:
            raise RuntimeError(
                "Chromium konnte mit dem persistenten Profil nicht gestartet werden. "
                "Falls noch ein Moodle-Login-Fenster offen ist, schließe es bitte zuerst. "
                f"Details: {exc}"
            ) from exc

    def _is_logged_in(self, page: Page) -> bool:
        """Check whether the current page represents an authenticated Moodle session."""
        current_url = (page.url or "").lower()
        parsed = urlparse(current_url)

        # Redirected to external SSO provider (Microsoft Entra ID, Shibboleth, ADFS, etc.)
        if parsed.netloc and parsed.netloc != self.base_host:
            return False

        # On Moodle login or auth route
        if any(token in parsed.path for token in ("/login/", "/auth/", "/enrol/")):
            return False

        try:
            state = page.evaluate(
                """() => {
                    const hasPassword = !!document.querySelector('input[type="password"]');
                    const hasLoginForm = !!document.querySelector('form#login, form.login-form, #loginbtn');
                    const bodyClass = document.body ? document.body.className : '';
                    const isLoginLayout = bodyClass.includes('pagelayout-login') || bodyClass.includes('notloggedin');
                    const hasGuestLoginBtn = !!document.querySelector('.usermenu .login a, .logininfo a[href*="login/index.php"]');
                    const hasSesskey = !!(window.M && window.M.cfg && window.M.cfg.sesskey);
                    const hasUserMenu = !!document.querySelector(
                        '.usermenu, #user-menu-toggle, a[href*="login/logout.php"], [data-region="usermenu"]'
                    );
                    const isGuest = !!(window.M && window.M.cfg && window.M.cfg.userId === 1);
                    return { hasPassword, hasLoginForm, isLoginLayout, hasGuestLoginBtn, hasSesskey, hasUserMenu, isGuest };
                }"""
            )
        except Exception:
            return False

        if (
            state["hasPassword"]
            or state["hasLoginForm"]
            or state["isLoginLayout"]
            or state["hasGuestLoginBtn"]
            or state["isGuest"]
        ):
            return False

        return bool(state["hasSesskey"] and state["hasUserMenu"])

    def _mark_session_verified(self, verified: bool) -> None:
        marker = self.settings.profile_dir / ".session_verified"
        try:
            if verified:
                self.settings.profile_dir.mkdir(parents=True, exist_ok=True)
                marker.write_text(datetime.now(self.settings.tz).isoformat(), encoding="utf-8")
            elif marker.exists():
                marker.unlink()
        except OSError:
            pass

    def interactive_login(self, timeout_seconds: int = 300) -> bool:
        """Open a visible browser window so the user can complete Moodle/SSO/2FA login."""
        logger.info("Starte interaktiven Login-Modus (Browserfenster sichtbar)...")
        login_target = f"{self.settings.moodle_base_url}/login/index.php"
        with sync_playwright() as p:
            context = self._launch_context(p, headless=False)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                logger.info("Öffne Moodle-Login-Seite: %s", login_target)
                page.goto(login_target, wait_until="domcontentloaded", timeout=45_000)
                try:
                    page.bring_to_front()
                except Exception:
                    pass

                print("\n" + "=" * 68)
                print("MOODLE LOGIN-MODUS")
                print("Bitte logge dich jetzt im geöffneten Chromium-Fenster in Moodle ein.")
                print("Das Fenster schließt sich automatisch, sobald der Login erkannt wird.")
                print("=" * 68 + "\n")

                deadline = time.monotonic() + timeout_seconds
                while time.monotonic() < deadline:
                    open_pages = [pg for pg in context.pages if not pg.is_closed()]
                    if not open_pages:
                        logger.warning("Browserfenster wurde vor Abschluss des Logins geschlossen.")
                        return False

                    for pg in open_pages:
                        if self._is_logged_in(pg):
                            logger.info("Erfolgreicher Moodle-Login erkannt (%s)! Prüfe Dashboard...", pg.url)
                            try:
                                pg.goto(
                                    f"{self.settings.moodle_base_url}/my/",
                                    wait_until="networkidle",
                                    timeout=30_000,
                                )
                            except PlaywrightTimeoutError:
                                pass
                            pg.wait_for_timeout(1500)
                            self._save_cookies(context)
                            self._mark_session_verified(True)
                            logger.info(
                                "Session erfolgreich im persistenten Profil gespeichert (%s).",
                                self.settings.profile_dir,
                            )
                            return True

                    time.sleep(1.0)

                logger.error("Zeitüberschreitung beim Login (%s Sekunden).", timeout_seconds)
                return False
            finally:
                context.close()

    def _submit_login_form(
        self, page: Page, context: BrowserContext, username: str, password: str
    ) -> tuple[bool, str]:
        """Fill and submit the Moodle login form on an already open browser page."""
        login_url = f"{self.settings.moodle_base_url}/login/index.php"
        page.goto(login_url, wait_until="domcontentloaded", timeout=30_000)

        if self._is_logged_in(page):
            self._save_cookies(context)
            self._mark_session_verified(True)
            return True, "Du bist bereits in Moodle eingeloggt – Session bestätigt."

        page.fill("#username", username)
        page.fill("#password", password)
        with page.expect_navigation(wait_until="domcontentloaded", timeout=30_000):
            page.click("#loginbtn")
        try:
            page.wait_for_load_state("networkidle", timeout=10_000)
        except PlaywrightTimeoutError:
            pass

        if self._is_logged_in(page):
            try:
                page.goto(
                    f"{self.settings.moodle_base_url}/my/",
                    wait_until="networkidle",
                    timeout=25_000,
                )
            except PlaywrightTimeoutError:
                pass
            page.wait_for_timeout(1000)
            self._save_cookies(context)
            self._mark_session_verified(True)
            logger.info("Direkt-Login erfolgreich! Session-Cookies gespeichert.")
            return True, "Moodle-Login erfolgreich! Deine Session ist jetzt gespeichert."

        soup = BeautifulSoup(page.content(), "html.parser")
        err_el = soup.select_one(
            ".alert-danger, #loginerrormessage, .loginerrors, [role='alert']"
        )
        err_text = _clean_text(err_el.get_text(" ", strip=True)) if err_el else ""
        self._mark_session_verified(False)

        if err_text:
            logger.warning("Moodle-Direkt-Login abgelehnt: %s", err_text)
            return False, f"Moodle-Anmeldung fehlgeschlagen: {err_text}"

        cur_url = page.url
        logger.warning("Moodle-Login nicht abgeschlossen (aktuelle URL: %s).", cur_url)
        return (
            False,
            f"Login konnte nicht automatisch abgeschlossen werden (weitergeleitet zu: {cur_url}). "
            "Falls eine 2FA/Bestätigung nötig ist, starte bitte moodle_login.bat per Doppelklick.",
        )

    def login_with_credentials(
        self, username: str, password: str, remember: bool = True
    ) -> tuple[bool, str]:
        """Log in headlessly via Moodle's standard login form and save session cookies.

        If remember=True, credentials are encrypted via Windows DPAPI for automatic
        re-login after PPH Moodle's 2-hour server-side session timeout.
        """
        logger.info("Starte Direkt-Login auf %s/login/index.php...", self.settings.moodle_base_url)
        with sync_playwright() as p:
            context = self._launch_context(p, headless=True, restore_cookies=False)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                ok, msg = self._submit_login_form(page, context, username, password)
                if ok:
                    if remember:
                        self.vault.save(username, password)
                        msg = (
                            "Moodle-Login erfolgreich! Session gespeichert & automatischer "
                            "Re-Login (Windows-verschlüsselt) für das 08:00-Briefing aktiviert."
                        )
                    else:
                        self.vault.clear()
                return ok, msg
            finally:
                context.close()

    def _call_moodle_ajax(
        self, page: Page, methodname: str, args: dict[str, Any]
    ) -> Any | None:
        """Invoke Moodle's internal AJAX endpoint using the authenticated browser session."""
        try:
            result = page.evaluate(
                """async ({ methodname, args }) => {
                    if (!window.M || !window.M.cfg || !window.M.cfg.sesskey) {
                        return { ok: false, error: 'no_sesskey' };
                    }
                    const sesskey = window.M.cfg.sesskey;
                    const wwwroot = (window.M.cfg.wwwroot || window.location.origin).replace(/\\/$/, '');
                    const url = `${wwwroot}/lib/ajax/service.php?sesskey=${encodeURIComponent(sesskey)}&info=${encodeURIComponent(methodname)}`;
                    const resp = await fetch(url, {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify([{ index: 0, methodname, args }])
                    });
                    if (!resp.ok) {
                        return { ok: false, error: `http_${resp.status}` };
                    }
                    const payload = await resp.json();
                    if (!Array.isArray(payload) || !payload[0]) {
                        return { ok: false, error: 'invalid_payload' };
                    }
                    if (payload[0].error) {
                        return { ok: false, error: payload[0].exception?.message || 'moodle_error' };
                    }
                    return { ok: true, data: payload[0].data };
                }""",
                {"methodname": methodname, "args": args},
            )
            if isinstance(result, dict) and result.get("ok"):
                return result.get("data")
            logger.debug("Moodle AJAX %s fehlgeschlagen: %s", methodname, result)
            return None
        except Exception as exc:
            logger.debug("Moodle AJAX %s Exception: %s", methodname, exc)
            return None

    def _fetch_courses(self, page: Page) -> list[MoodleCourse]:
        """Fetch active courses via Moodle AJAX API with DOM fallback."""
        classification = self.settings.moodle_course_filter
        logger.info("Lade Kurse (Filter: %s)...", classification)

        data = self._call_moodle_ajax(
            page,
            "core_course_get_enrolled_courses_by_timeline_classification",
            {
                "offset": 0,
                "limit": 50,
                "classification": classification,
                "sort": "fullname",
                "customfieldname": "",
                "customfieldvalue": "",
            },
        )

        courses: list[MoodleCourse] = []
        seen_ids: set[str] = set()

        if isinstance(data, dict) and isinstance(data.get("courses"), list):
            for item in data["courses"]:
                cid = str(item.get("id", "")).strip()
                name = clean_course_name(
                    str(item.get("fullname") or item.get("fullnamedisplay") or "")
                )
                url = str(item.get("viewurl") or f"{self.settings.moodle_base_url}/course/view.php?id={cid}")
                if cid and name and cid not in seen_ids:
                    seen_ids.add(cid)
                    courses.append(
                        MoodleCourse(
                            course_id=cid,
                            name=name,
                            url=url,
                            short_name=_clean_text(str(item.get("shortname") or "")),
                            category=_clean_text(str(item.get("coursecategory") or "")),
                        )
                    )
            if courses:
                logger.info("%d aktive Kurse über Moodle-API geladen.", len(courses))
                return courses

        # Fallback: inspect /my/courses.php and /my/ DOM
        logger.info("Nutze DOM-Fallback für Kursübersicht...")
        for path in ("/my/courses.php", "/my/"):
            try:
                page.goto(f"{self.settings.moodle_base_url}{path}", wait_until="networkidle", timeout=25_000)
                page.wait_for_timeout(1500)
            except PlaywrightTimeoutError:
                pass

            if not self._is_logged_in(page):
                raise SessionExpiredError(
                    "Bitte Session neu anmelden (Moodle-Login-Seite erkannt). "
                    "Starte: python main.py --login"
                )

            soup = BeautifulSoup(page.content(), "html.parser")
            for link in soup.select('a[href*="course/view.php?id="]'):
                href = link.get("href") or ""
                full_url = urljoin(self.settings.moodle_base_url, href)
                cid = _extract_query_id(full_url, "id")
                name = _clean_text(link.get_text(" ", strip=True))
                # Skip tiny/duplicate UI links like "Kurs aufrufen"
                if not cid or cid in seen_ids or len(name) < 3:
                    continue
                if name.lower() in {"kurs", "course", "startseite"}:
                    continue
                seen_ids.add(cid)
                courses.append(MoodleCourse(course_id=cid, name=clean_course_name(name), url=full_url))
            if courses:
                break

        logger.info("%d Kurse über DOM-Fallback geladen.", len(courses))
        return courses

    def _fetch_timeline_and_calendar_tasks(
        self, page: Page, now: datetime
    ) -> list[MoodleTask]:
        """Extract upcoming tasks, assignments, quizzes, and deadlines from Timeline & Calendar."""
        tz = self.settings.tz
        tasks_by_key: dict[str, MoodleTask] = {}

        # 1) Moodle Timeline Action Events (2 days past for overdue -> 30 days ahead)
        from_ts = int((now - timedelta(days=2)).timestamp())
        to_ts = int((now + timedelta(days=30)).timestamp())
        timeline_data = self._call_moodle_ajax(
            page,
            "core_calendar_get_action_events_by_timesort",
            {
                "limitnum": 50,
                "timesortfrom": from_ts,
                "timesortto": to_ts,
                "limittononsuspendedevents": True,
            },
        )

        if isinstance(timeline_data, dict) and isinstance(timeline_data.get("events"), list):
            for ev in timeline_data["events"]:
                ev_id = str(ev.get("id", ""))
                instance_id = str(ev.get("instance", ""))
                mod_name = str(ev.get("modulename") or ev.get("eventtype") or "event")
                course = ev.get("course") or {}
                cid = str(course.get("id", "0"))
                cname = clean_course_name(
                    str(course.get("fullname") or course.get("shortname") or "Allgemein")
                )
                title = clean_task_title(
                    str(ev.get("name") or ev.get("activityname") or "Unbenannte Aufgabe")
                )
                timesort = ev.get("timesort") or ev.get("timestart")
                due_dt = parse_moodle_datetime(timesort, tz, now)
                action = ev.get("action") or {}
                url = normalize_activity_url(str(action.get("url") or ev.get("url") or ""))
                overdue = bool(ev.get("overdue"))
                status = "Überfällig" if overdue else "Offen"

                cmid = _extract_query_id(url, "id")
                key = f"task:{mod_name}:{cmid or instance_id or ev_id}"
                tasks_by_key[key] = MoodleTask(
                    task_key=key,
                    course_id=cid,
                    course_name=cname,
                    title=title,
                    activity_type=MODTYPE_LABELS.get(mod_name, mod_name),
                    due_at=due_dt.isoformat() if due_dt else None,
                    due_label=format_dt_de(due_dt),
                    status=status,
                    url=url,
                    description=_clean_text(BeautifulSoup(str(ev.get("description") or ""), "html.parser").get_text(" "))[:220],
                    source="timeline",
                )
            logger.info("%d Einträge aus der Moodle-Zeitleiste geladen.", len(tasks_by_key))

        # 2) Moodle Upcoming Calendar View (catches exams/events not in action timeline)
        upcoming_data = self._call_moodle_ajax(
            page,
            "core_calendar_get_calendar_upcoming_view",
            {},
        )
        if isinstance(upcoming_data, dict) and isinstance(upcoming_data.get("events"), list):
            added_cal = 0
            for ev in upcoming_data["events"]:
                ev_id = str(ev.get("id", ""))
                instance_id = str(ev.get("instance", ""))
                mod_name = str(ev.get("modulename") or ev.get("eventtype") or "calendar")
                course = ev.get("course") or {}
                cid = str(course.get("id", "0"))
                cname = clean_course_name(
                    str(course.get("fullname") or course.get("shortname") or "Kalender")
                )
                title = clean_task_title(
                    str(ev.get("name") or ev.get("activityname") or "Termin")
                )
                ts_raw = ev.get("timesort") or ev.get("timestart")
                due_dt = parse_moodle_datetime(ts_raw, tz, now)
                action = ev.get("action") or {}
                url = normalize_activity_url(str(action.get("url") or ev.get("url") or ""))
                cmid = _extract_query_id(url, "id")
                key = f"task:{mod_name}:{cmid or instance_id or ev_id}"
                if key not in tasks_by_key:
                    tasks_by_key[key] = MoodleTask(
                        task_key=key,
                        course_id=cid,
                        course_name=cname,
                        title=title,
                        activity_type=MODTYPE_LABELS.get(mod_name, mod_name),
                        due_at=due_dt.isoformat() if due_dt else None,
                        due_label=format_dt_de(due_dt),
                        status="Offen",
                        url=url,
                        description=_clean_text(BeautifulSoup(str(ev.get("description") or ""), "html.parser").get_text(" "))[:220],
                        source="calendar",
                    )
                    added_cal += 1
            if added_cal:
                logger.info("%d zusätzliche Einträge aus dem Moodle-Kalender geladen.", added_cal)

        # 3) DOM fallback if AJAX returned nothing at all
        if not tasks_by_key:
            logger.info("Nutze DOM-Fallback für anstehende Termine (/calendar/view.php?view=upcoming)...")
            try:
                page.goto(
                    f"{self.settings.moodle_base_url}/calendar/view.php?view=upcoming",
                    wait_until="domcontentloaded",
                    timeout=25_000,
                )
                page.wait_for_timeout(1200)
                soup = BeautifulSoup(page.content(), "html.parser")
                for idx, card in enumerate(soup.select(".event, [data-type='event']")):
                    title_el = card.select_one("h3, .name, .card-title")
                    if not title_el:
                        continue
                    title = clean_task_title(title_el.get_text(" ", strip=True))
                    link_el = card.select_one("a[href*='mod/'], .card-footer a")
                    url = urljoin(self.settings.moodle_base_url, link_el["href"]) if link_el and link_el.get("href") else ""
                    course_el = card.select_one("a[href*='course/view.php']")
                    cname = clean_course_name(course_el.get_text(" ", strip=True)) if course_el else "Allgemein"
                    cid = _extract_query_id(course_el["href"], "id") if course_el and course_el.get("href") else "0"
                    date_text = _clean_text(card.get_text(" ", strip=True))
                    due_dt = parse_moodle_datetime(date_text, tz, now)
                    cmid = _extract_query_id(url, "id")
                    key = f"task:dom:{cmid or idx}:{title[:40]}"
                    tasks_by_key[key] = MoodleTask(
                        task_key=key,
                        course_id=cid,
                        course_name=cname,
                        title=title,
                        activity_type="Termin/Aufgabe",
                        due_at=due_dt.isoformat() if due_dt else None,
                        due_label=format_dt_de(due_dt),
                        status="Offen",
                        url=url,
                        source="calendar_dom",
                    )
            except Exception as exc:
                logger.warning("Kalender-DOM-Fallback fehlgeschlagen: %s", exc)

        return list(tasks_by_key.values())

    @staticmethod
    def _extract_task_description(soup: BeautifulSoup) -> str:
        """Extract lecturer instructions and attached briefing filenames from an activity page."""
        parts: list[str] = []
        for selector in (".activity-description", "#intro", ".mod_introbox"):
            el = soup.select_one(selector)
            if el:
                txt = _clean_text(el.get_text(" ", strip=True))
                if txt and txt not in parts:
                    parts.append(txt)
                    break

        attachments: list[str] = []
        for link in soup.select(
            "a[href*='introattachment'], #intro a[href*='pluginfile.php'], .activity-description a[href*='pluginfile.php']"
        ):
            name = _clean_text(link.get_text(" ", strip=True))
            if name and name not in attachments:
                attachments.append(name)

        if attachments:
            parts.append("Angehängte Dateien: " + ", ".join(attachments[:8]))

        return "\n".join(parts)[:3000]

    @staticmethod
    def _detect_status_from_soup(url: str, soup: BeautifulSoup, current_status: str) -> str:
        text_lower = soup.get_text(" ", strip=True).lower()
        if "/mod/assign/" in url:
            submitted_cell = soup.select_one(
                "td.submissionstatussubmitted, .submissionstatussubmitted, td.earlysubmission"
            )
            if submitted_cell or any(
                phrase in text_lower
                for phrase in (
                    "zur bewertung abgegeben",
                    "abgegeben zur bewertung",
                    "submitted for grading",
                    "vor dem abgabeende abgegeben",
                )
            ):
                return "Abgegeben"
            if any(
                phrase in text_lower
                for phrase in ("entwurf (nicht abgegeben)", "draft (not submitted)")
            ):
                return "Entwurf (nicht abgegeben)"
            if any(
                phrase in text_lower
                for phrase in (
                    "kein versuch",
                    "nichts abgegeben",
                    "bisher wurden keine aufgaben abgegeben",
                    "no attempt",
                    "nothing has been submitted",
                )
            ):
                return current_status if current_status == "Überfällig" else "Offen"
        elif "/mod/quiz/" in url:
            if soup.select_one("table.quizattemptsummary") and any(
                phrase in text_lower
                for phrase in ("beendet", "abgegeben", "finished")
            ):
                return "Abgegeben"
            if any(
                phrase in text_lower
                for phrase in ("in bearbeitung", "in progress")
            ):
                return "In Bearbeitung"
            return current_status if current_status == "Überfällig" else "Offen"
        return current_status

    def fetch_task_details(self, url: str, current_status: str = "Offen") -> tuple[str, str]:
        """Open a single Moodle task URL headlessly and extract full instructions + live status."""
        target_url = normalize_activity_url(url)
        if not target_url:
            return "", current_status
        with sync_playwright() as p:
            context = self._launch_context(p, headless=True)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=20_000)
                if not self._is_logged_in(page):
                    creds = self._get_auto_login_credentials()
                    if creds:
                        re_ok, _ = self._submit_login_form(page, context, creds[0], creds[1])
                        if re_ok:
                            page.goto(target_url, wait_until="domcontentloaded", timeout=20_000)
                    if not self._is_logged_in(page):
                        raise SessionExpiredError(
                            "Bitte Session neu anmelden, um die Aufgabenbeschreibung zu laden."
                        )
                page.wait_for_timeout(500)
                soup = BeautifulSoup(page.content(), "html.parser")
                description = self._extract_task_description(soup)
                new_status = self._detect_status_from_soup(target_url, soup, current_status)
                self._save_cookies(context)
                return description, new_status
            finally:
                context.close()

    def _enrich_submission_statuses(
        self, page: Page, tasks: list[MoodleTask], now: datetime, max_checks: int = 25
    ) -> None:
        """Visit upcoming assignment/quiz pages to verify exact status and capture full instructions."""
        horizon = now + timedelta(days=90)
        candidates: list[MoodleTask] = []
        for task in tasks:
            if not task.url:
                continue
            task.url = normalize_activity_url(task.url)
            if not any(part in task.url for part in ("/mod/assign/", "/mod/quiz/", "/mod/workshop/")):
                continue
            if task.due_at:
                try:
                    due_dt = datetime.fromisoformat(task.due_at)
                    if due_dt > horizon:
                        continue
                except ValueError:
                    pass
            candidates.append(task)

        for task in candidates[:max_checks]:
            try:
                page.goto(task.url, wait_until="domcontentloaded", timeout=15_000)
                if not self._is_logged_in(page):
                    raise SessionExpiredError(
                        "Bitte Session neu anmelden (Session während Statusprüfung abgelaufen)."
                    )
                soup = BeautifulSoup(page.content(), "html.parser")
                full_desc = self._extract_task_description(soup)
                if full_desc:
                    task.description = full_desc

                new_status = self._detect_status_from_soup(task.url, soup, task.status)
                if new_status == "Abgegeben" and task.status != "Abgegeben":
                    logger.info("Aufgabe als Abgegeben erkannt: %s (%s)", task.title, task.course_name)
                task.status = new_status
            except SessionExpiredError:
                raise
            except Exception as exc:
                logger.debug("Statusprüfung für '%s' übersprungen: %s", task.title, exc)

    @staticmethod
    def _discover_hidden_tile_urls(
        soup: BeautifulSoup, course_id: str, base_url: str
    ) -> list[tuple[str, str]]:
        """Discover hidden section URLs in Moodle format-tiles / format-grid courses.

        In `format-tiles`, `course/view.php?id=<cid>` only renders Section 0; each tile
        is loaded separately via `course/section.php?id=<sec_id>` or
        `course/view.php?id=<cid>&section=<num>`.
        """
        tiles: list[tuple[str, str]] = []  # (tile_title, tile_url)
        seen_sections: set[str] = {"0"}
        seen_urls: set[str] = set()

        for el in soup.select("a.tile-link[data-section], li.tile[data-section]"):
            sec_num = (el.get("data-section") or "").strip()
            if not sec_num or sec_num in seen_sections:
                continue
            link_el = el if el.name == "a" else el.select_one("a[href*='course/section.php'], a.tile-link, a[href*='section=']")
            href = (link_el.get("href") if link_el else "") or ""
            if href and ("course/section.php" in href or "section=" in href):
                tile_url = urljoin(base_url, href)
            else:
                tile_url = f"{base_url}/course/view.php?id={course_id}&section={sec_num}"

            title_el = el.select_one(".tile-text, h3, .sectionname") or link_el or el
            tile_title = _clean_text(title_el.get_text(" ", strip=True)) or f"Abschnitt {sec_num}"
            seen_sections.add(sec_num)
            if tile_url not in seen_urls:
                seen_urls.add(tile_url)
                tiles.append((tile_title, tile_url))

        return tiles

    def _scan_course(
        self,
        page: Page,
        course: MoodleCourse,
        now: datetime,
        existing_task_keys: set[str],
    ) -> tuple[list[MoodleMaterial], list[MoodleAnnouncement], list[MoodleTask]]:
        """Scan an active course (including hidden format-tiles sections) for materials, forums, and inline deadlines."""
        materials: list[MoodleMaterial] = []
        announcements: list[MoodleAnnouncement] = []
        extra_tasks: list[MoodleTask] = []
        forum_links: list[tuple[str, str, bool]] = []  # (forum_name, url, is_announcement_forum)

        try:
            page.goto(course.url, wait_until="domcontentloaded", timeout=20_000)
            page.wait_for_timeout(600)
        except Exception as exc:
            logger.warning("Kurs '%s' konnte nicht geladen werden: %s", course.name, exc)
            return materials, announcements, extra_tasks

        if not self._is_logged_in(page):
            raise SessionExpiredError(
                "Bitte Session neu anmelden (Moodle-Login-Seite beim Kurs-Scan erkannt)."
            )

        main_soup = BeautifulSoup(page.content(), "html.parser")
        tz = self.settings.tz
        seen_cmids: set[str] = set()

        soups_to_parse: list[tuple[str, BeautifulSoup]] = [("", main_soup)]
        hidden_tiles = self._discover_hidden_tile_urls(
            main_soup, course.course_id, self.settings.moodle_base_url
        )
        if hidden_tiles:
            logger.info(
                "Kurs '%s' nutzt Kachelformat – lade %d versteckte Kacheln...",
                course.name,
                len(hidden_tiles),
            )
            for tile_title, tile_url in hidden_tiles:
                try:
                    page.goto(tile_url, wait_until="domcontentloaded", timeout=18_000)
                    page.wait_for_timeout(300)
                    if not self._is_logged_in(page):
                        raise SessionExpiredError(
                            "Bitte Session neu anmelden (Session während Kachel-Scan abgelaufen)."
                        )
                    soups_to_parse.append((tile_title, BeautifulSoup(page.content(), "html.parser")))
                except SessionExpiredError:
                    raise
                except Exception as exc:
                    logger.debug("Kachel '%s' (%s) nicht ladbar: %s", tile_title, course.name, exc)

        for fallback_sec_name, soup in soups_to_parse:
            sections = soup.select("li.section.main, section.course-section, .course-content .section")
            if not sections:
                sections = [soup]

            for section in sections:
                sec_title_el = section.select_one(".sectionname, h3.section-title, h2, h3")
                section_name = (
                    _clean_text(sec_title_el.get_text(" ", strip=True))
                    if sec_title_el
                    else (fallback_sec_name or "Allgemein")
                )

                for act in section.select("li.activity, .activity-wrapper"):
                    act_id = act.get("id") or act.get("data-id") or ""
                    cmid = act_id.replace("module-", "").strip()

                    link_el = act.select_one("a.aalink, .activityname a, a[href*='/mod/']")
                    href = link_el.get("href") if link_el else ""
                    full_url = urljoin(self.settings.moodle_base_url, href) if href else ""
                    if not cmid and full_url:
                        cmid = _extract_query_id(full_url, "id")
                    if not cmid or cmid in seen_cmids:
                        continue
                    seen_cmids.add(cmid)

                    # Determine Moodle module type from CSS classes or URL
                    classes = act.get("class") or []
                    modtype = ""
                    for cls in classes:
                        if cls.startswith("modtype_"):
                            modtype = cls.replace("modtype_", "").strip()
                            break
                    if not modtype and "/mod/" in full_url:
                        m = re.search(r"/mod/([a-z0-9_]+)/", full_url)
                        if m:
                            modtype = m.group(1)

                    # Extract clean title (remove Moodle's hidden screenreader " Aufgabe" / " Datei" suffixes)
                    title_el = act.select_one(".instancename") or link_el
                    if title_el:
                        title_clone = BeautifulSoup(str(title_el), "html.parser")
                        for sr in title_clone.select(".accesshide, .sr-only"):
                            sr.decompose()
                        title = _clean_text(title_clone.get_text(" ", strip=True))
                    else:
                        title = ""

                    if not title or modtype == "label":
                        continue

                    resource_label = MODTYPE_LABELS.get(modtype, modtype or "Aktivität")

                    # Track course materials & activities for "Neu in Moodle" diffing
                    materials.append(
                        MoodleMaterial(
                            material_key=f"mat:{course.course_id}:{cmid}",
                            course_id=course.course_id,
                            course_name=course.name,
                            section_name=section_name,
                            title=title,
                            resource_type=resource_label,
                            url=full_url,
                        )
                    )

                    # Collect forums for checking recent announcements/posts
                    if modtype == "forum" and full_url:
                        title_low = title.lower()
                        is_news = any(
                            kw in title_low
                            for kw in ("ankündigung", "nachricht", "announcement", "news", "aktuell")
                        )
                        forum_links.append((title, full_url, is_news))

                    # Also capture Moodle 4.x inline activity due dates if not already in timeline
                    if modtype in {"assign", "quiz", "workshop"}:
                        dates_el = act.select_one(".activity-dates, [data-region='activity-dates']")
                        if dates_el:
                            dates_text = _clean_text(dates_el.get_text(" ", strip=True))
                            due_match = re.search(
                                r"(?:fällig|due|schließt|closes)\s*:?\s*(.+?)(?:$|\s+(?:geöffnet|opened|erledigt))",
                                dates_text,
                                re.IGNORECASE,
                            )
                            if due_match:
                                due_dt = parse_moodle_datetime(due_match.group(1), tz, now)
                                if due_dt and due_dt >= (now - timedelta(days=2)):
                                    task_key = f"task:{modtype}:{cmid}"
                                    if task_key not in existing_task_keys:
                                        # Check inline completion badge if present (ignore "Als erledigt kennzeichnen" button!)
                                        act_text_low = act.get_text(" ", strip=True).lower().replace("als erledigt kennzeichnen", "")
                                        status = "Offen"
                                        if "abgegeben" in act_text_low or re.search(r"\berledigt\b", act_text_low):
                                            status = "Abgegeben"
                                        elif due_dt < now:
                                            status = "Überfällig"
                                        extra_tasks.append(
                                            MoodleTask(
                                                task_key=task_key,
                                                course_id=course.course_id,
                                                course_name=course.name,
                                                title=title,
                                                activity_type=resource_label,
                                                due_at=due_dt.isoformat(),
                                                due_label=format_dt_de(due_dt),
                                                status=status,
                                                url=full_url,
                                                source="course_page",
                                            )
                                        )
                                        existing_task_keys.add(task_key)

        # Sort forums so Announcement/News forums are always scanned first; cap at 3 per course
        forum_links.sort(key=lambda item: (not item[2], item[0]))
        for forum_name, forum_url, _is_news in forum_links[:3]:
            posts = self._scan_forum(page, course, forum_name, forum_url, now)
            announcements.extend(posts)

        return materials, announcements, extra_tasks

    def _scan_forum(
        self,
        page: Page,
        course: MoodleCourse,
        forum_name: str,
        forum_url: str,
        now: datetime,
    ) -> list[MoodleAnnouncement]:
        """Extract recent discussions from a Moodle forum page."""
        results: list[MoodleAnnouncement] = []
        tz = self.settings.tz
        cutoff = now - timedelta(hours=max(self.settings.lookback_hours, 72))

        try:
            page.goto(forum_url, wait_until="domcontentloaded", timeout=15_000)
        except Exception as exc:
            logger.debug("Forum '%s' (%s) nicht ladbar: %s", forum_name, course.name, exc)
            return results

        if not self._is_logged_in(page):
            raise SessionExpiredError(
                "Bitte Session neu anmelden (Session während Forum-Scan abgelaufen)."
            )

        soup = BeautifulSoup(page.content(), "html.parser")
        rows = soup.select("table.discussion-list tbody tr.discussion, table.forumheaderlist tbody tr")

        for row in rows[:8]:  # Top 8 most recent discussions in the forum
            topic_link = row.select_one(
                "th.topic a[href*='discuss.php'], td.topic a[href*='discuss.php'], a[href*='mod/forum/discuss.php']"
            )
            if not topic_link:
                continue

            title = _clean_text(topic_link.get_text(" ", strip=True))
            href = topic_link.get("href") or ""
            post_url = urljoin(self.settings.moodle_base_url, href)
            disc_id = _extract_query_id(post_url, "d") or _extract_query_id(post_url, "id")

            # Extract author
            author_el = row.select_one(".author-info, td.author, .started-by")
            author = _clean_text(author_el.get_text(" ", strip=True)) if author_el else ""

            # Extract most recent post date / timestamp
            pub_dt: datetime | None = None
            time_els = row.select("time[datetime]")
            if time_els:
                # Last <time> element in Moodle's discussion table is usually "Letzter Beitrag"
                for tel in reversed(time_els):
                    parsed_dt = parse_moodle_datetime(tel.get("datetime"), tz, now)
                    if parsed_dt:
                        pub_dt = parsed_dt
                        break
            if pub_dt is None:
                # Check data-timestamp or text in lastpost/created cells
                ts_el = row.select_one("[data-timestamp]")
                if ts_el:
                    pub_dt = parse_moodle_datetime(ts_el.get("data-timestamp"), tz, now)
            if pub_dt is None:
                date_cells = row.select("td.lastpost, td.created, .author-info")
                for cell in reversed(date_cells):
                    parsed_dt = parse_moodle_datetime(cell.get_text(" ", strip=True), tz, now)
                    if parsed_dt:
                        pub_dt = parsed_dt
                        break

            # Skip very old posts (> max(lookback_hours, 72h)) to keep noise down, unless date unknown
            if pub_dt is not None and pub_dt < cutoff:
                continue

            # Fetch a brief snippet for genuinely recent discussions (<= lookback_hours)
            snippet = ""
            if pub_dt is not None and pub_dt >= (now - timedelta(hours=self.settings.lookback_hours)):
                snippet = self._fetch_discussion_snippet(page, post_url)

            ann_key = f"ann:{course.course_id}:{disc_id or title[:40]}"
            results.append(
                MoodleAnnouncement(
                    announcement_key=ann_key,
                    course_id=course.course_id,
                    course_name=course.name,
                    forum_name=forum_name,
                    title=title,
                    author=author[:80],
                    published_at=pub_dt.isoformat() if pub_dt else None,
                    published_label=format_dt_de(pub_dt),
                    url=post_url,
                    snippet=snippet,
                )
            )

        return results

    def _fetch_discussion_snippet(self, page: Page, post_url: str) -> str:
        """Load a recent forum discussion to grab a short preview text."""
        try:
            page.goto(post_url, wait_until="domcontentloaded", timeout=12_000)
            soup = BeautifulSoup(page.content(), "html.parser")
            content_el = soup.select_one(".post-content-container, .posting.fullpost, .forumpost .content")
            if content_el:
                return _clean_text(content_el.get_text(" ", strip=True))[:280]
        except Exception:
            pass
        return ""

    def scrape(self, headless: bool = True, max_courses: int = 25) -> MoodleSnapshot:
        """Run a full Moodle scan in headless (default) or visible mode."""
        now = datetime.now(self.settings.tz)
        logger.info("Starte Moodle-Scan (headless=%s)...", headless)

        with sync_playwright() as p:
            context = self._launch_context(p, headless=headless)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                dashboard_url = f"{self.settings.moodle_base_url}/my/"
                logger.info("Öffne Moodle-Dashboard: %s", dashboard_url)
                try:
                    page.goto(dashboard_url, wait_until="networkidle", timeout=35_000)
                except PlaywrightTimeoutError:
                    logger.debug("networkidle-Timeout auf Dashboard, prüfe DOM...")
                    page.wait_for_timeout(2000)

                if not self._is_logged_in(page):
                    creds = self._get_auto_login_credentials()
                    if creds:
                        logger.info(
                            "Moodle-Session nicht aktiv – führe automatischen Login aus..."
                        )
                        re_ok, re_msg = self._submit_login_form(page, context, creds[0], creds[1])
                        if not re_ok:
                            self._mark_session_verified(False)
                            raise SessionExpiredError(
                                f"Automatischer Re-Login fehlgeschlagen ({re_msg}). "
                                "Bitte Session neu anmelden!"
                            )
                    else:
                        self._mark_session_verified(False)
                        raise SessionExpiredError(
                            "Bitte Session neu anmelden! Moodle hat auf die Login-/SSO-Seite "
                            f"weitergeleitet ({page.url}). Starte: python main.py --login"
                        )
                self._save_cookies(context)
                self._mark_session_verified(True)

                courses = self._fetch_courses(page)
                tasks = self._fetch_timeline_and_calendar_tasks(page, now)

                # Filter tasks to active courses if MOODLE_COURSE_FILTER != all and courses were found
                active_course_ids = {c.course_id for c in courses}
                if self.settings.moodle_course_filter != "all" and active_course_ids:
                    tasks = [
                        t for t in tasks if t.course_id in active_course_ids or t.course_id == "0"
                    ]

                existing_task_keys = {t.task_key for t in tasks}
                all_materials: list[MoodleMaterial] = []
                all_announcements: list[MoodleAnnouncement] = []

                for idx, course in enumerate(courses[:max_courses], start=1):
                    logger.info(
                        "Scanne Kurs %d/%d: %s",
                        idx,
                        min(len(courses), max_courses),
                        course.name,
                    )
                    mats, anns, extra_tasks = self._scan_course(
                        page, course, now, existing_task_keys
                    )
                    all_materials.extend(mats)
                    all_announcements.extend(anns)
                    tasks.extend(extra_tasks)

                # Verify exact submission status for upcoming assignments & quizzes
                self._enrich_submission_statuses(page, tasks, now)

                # Sort tasks chronologically (earliest due date first)
                tasks.sort(key=lambda t: t.due_at or "9999-12-31T23:59:59")

                snapshot = MoodleSnapshot(
                    scraped_at=now.isoformat(),
                    courses=courses,
                    tasks=tasks,
                    announcements=all_announcements,
                    materials=all_materials,
                )
                logger.info(
                    "Scan abgeschlossen: %d Kurse, %d Aufgaben/Termine, %d Forenbeiträge, %d Materialien.",
                    len(snapshot.courses),
                    len(snapshot.tasks),
                    len(snapshot.announcements),
                    len(snapshot.materials),
                )
                # Refresh stored session cookies at the end of a successful scan
                self._save_cookies(context)
                return snapshot
            finally:
                context.close()
