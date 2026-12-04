"""Shared orchestration service and background job manager for CLI and Web UI."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from src.ai_briefing import BriefingResult, generate_briefing
from src.config import Settings, load_settings
from src.event_analyzer import run_deep_event_scan
from src.mailer import send_briefing_email
from src.moodle_scraper import MoodleScraper, SessionExpiredError
from src.phonline_scraper import PHOnlineScraper
from src.storage import StateStore

logger = logging.getLogger("moodle_briefing.service")


@dataclass
class PipelineOutcome:
    briefing: BriefingResult
    briefing_id: int | None
    email_sent: bool
    stats: dict[str, int]


def compute_stats(snapshot_courses: int, tasks: list[Any], diff: Any, now: datetime) -> dict[str, int]:
    horizon_48h = now + timedelta(hours=48)
    critical = 0
    open_tasks = 0
    for t in tasks:
        if t.status != "Abgegeben":
            open_tasks += 1
        if t.due_at and t.status != "Abgegeben":
            try:
                due_dt = datetime.fromisoformat(t.due_at)
                if due_dt.tzinfo is None and now.tzinfo is not None:
                    due_dt = due_dt.replace(tzinfo=now.tzinfo)
                if due_dt <= horizon_48h:
                    critical += 1
            except ValueError:
                pass
    news = len(diff.recent_announcements) + (0 if diff.is_first_run else len(diff.new_materials))
    return {
        "courses": snapshot_courses,
        "tasks": len(tasks),
        "open_tasks": open_tasks,
        "critical": critical,
        "news": news,
    }


def run_briefing_pipeline(
    settings: Settings,
    send_email: bool = True,
    save_state: bool = True,
    visible: bool = False,
    progress_cb: Callable[[str], None] | None = None,
) -> PipelineOutcome:
    """Execute Moodle scrape -> SQLite diff -> Gemini briefing -> optional email."""
    now = datetime.now(settings.tz)
    store = StateStore(settings.db_path)
    scraper = MoodleScraper(settings)

    def notify(msg: str) -> None:
        logger.info(msg)
        if progress_cb:
            progress_cb(msg)

    notify("Starte Moodle-Scan im Browser...")
    try:
        snapshot = scraper.scrape(headless=not visible)
    except SessionExpiredError as exc:
        store.record_failed_run(now.isoformat(), "session_expired", str(exc))
        raise
    except Exception as exc:
        store.record_failed_run(now.isoformat(), "scrape_error", str(exc))
        raise

    notify(
        f"Moodle ausgelesen ({len(snapshot.courses)} Kurse, {len(snapshot.tasks)} Aufgaben). "
        "Berechne Änderungen..."
    )
    diff = store.compute_diff(
        snapshot=snapshot,
        now=now,
        lookback_hours=settings.lookback_hours,
    )

    notify(f"Erstelle KI-Tagesbriefing mit {settings.gemini_model}...")
    try:
        briefing = generate_briefing(
            settings=settings,
            snapshot=snapshot,
            diff=diff,
            now=now,
        )
    except Exception as exc:
        store.record_failed_run(now.isoformat(), "ai_error", str(exc))
        raise

    # Always write local preview files
    md_preview = settings.output_dir / "latest_briefing.md"
    html_preview = settings.output_dir / "latest_briefing.html"
    md_preview.write_text(briefing.markdown_body, encoding="utf-8")
    html_preview.write_text(briefing.html_body, encoding="utf-8")

    email_sent = False
    if send_email and not settings.email_enabled:
        notify("E-Mail-Versand ist in den Einstellungen deaktiviert – übersprungen.")
    elif send_email:
        notify(f"Sende E-Mail an {settings.email_to}...")
        try:
            send_briefing_email(settings, briefing)
            email_sent = True
        except Exception as exc:
            store.record_failed_run(now.isoformat(), "email_error", str(exc))
            raise

    stats = compute_stats(len(snapshot.courses), snapshot.tasks, diff, now)
    briefing_id: int | None = None
    if save_state:
        notify("Speichere aktuellen Stand & Briefing in lokaler Datenbank...")
        store.save_snapshot(
            snapshot,
            status="ok",
            notes="email_sent" if email_sent else "web_or_dry_run_saved",
        )
        briefing_id = store.save_briefing(
            created_at=now.isoformat(),
            subject=briefing.subject,
            markdown_body=briefing.markdown_body,
            html_body=briefing.html_body,
            stats=stats,
            email_sent=email_sent,
        )

    notify("Fertig!")
    return PipelineOutcome(
        briefing=briefing,
        briefing_id=briefing_id,
        email_sent=email_sent,
        stats=stats,
    )


def run_phonline_exam_sync(
    settings: Settings,
    progress_cb: Callable[[str], None] | None = None,
) -> int:
    """Fetch only actively registered exams from PH-Online and replace exam entries in SQLite."""
    def notify(msg: str) -> None:
        logger.info(msg)
        if progress_cb:
            progress_cb(msg)

    now = datetime.now(settings.tz)
    notify("Melde mich bei PH-Online an und prüfe deine angemeldeten Prüfungen...")
    exams = PHOnlineScraper(settings).fetch_registered_exams()
    store = StateStore(settings.db_path)
    count = store.sync_phonline_exams(exams, synced_at=now.isoformat())
    notify(
        f"PH-Online geprüft! {count} angemeldete Prüfung(en) übernommen (alle unangemeldeten Termine entfernt)."
    )
    return count


def send_test_email_action(settings: Settings) -> None:
    """Send a short test email to confirm Gmail SMTP settings."""
    now = datetime.now(settings.tz)
    test_briefing = BriefingResult(
        subject=f"Moodle Daily Briefing – Test-E-Mail ({now.strftime('%d.%m.%Y %H:%M')})",
        markdown_body=(
            "## ✅ Test erfolgreich\n\n"
            "Dein Gmail-SMTP-Versand für **Moodle Daily Briefing** funktioniert einwandfrei!\n\n"
            f"Web-Dashboard: {settings.web_url}"
        ),
        plain_text=(
            "Test erfolgreich! Dein Gmail-SMTP-Versand für Moodle Daily Briefing "
            f"funktioniert einwandfrei. Web-Dashboard: {settings.web_url}"
        ),
        html_body=(
            "<div style='font-family:Segoe UI,Arial,sans-serif;padding:24px;max-width:560px;'>"
            "<h2 style='color:#16a34a;margin-top:0;'>✅ Test erfolgreich</h2>"
            "<p>Dein Gmail-SMTP-Versand für <strong>Moodle Daily Briefing</strong> funktioniert einwandfrei!</p>"
            f"<p><a href='{settings.web_url}' style='color:#2563eb;'>Web-Dashboard öffnen ({settings.web_url})</a></p>"
            "</div>"
        ),
        generated_at=now.isoformat(),
    )
    send_briefing_email(settings, test_briefing)


class JobManager:
    """Manages one background Playwright/Gemini job at a time for the local Web UI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "status": "idle",  # idle | running | done | error | session_expired
            "action": None,
            "message": "Bereit.",
            "started_at": None,
            "finished_at": None,
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _set_state(self, **kwargs: Any) -> None:
        with self._lock:
            self._state.update(kwargs)

    def start_job(
        self,
        action: str,
        initial_message: str,
        target: Callable[[Callable[[str], None]], str],
    ) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            if self._state["status"] == "running":
                return False, dict(self._state)
            self._state = {
                "status": "running",
                "action": action,
                "message": initial_message,
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
            }
            snapshot = dict(self._state)

        def runner() -> None:
            def progress(msg: str) -> None:
                self._set_state(message=msg)

            try:
                final_msg = target(progress)
                self._set_state(
                    status="done",
                    message=final_msg,
                    finished_at=datetime.now().isoformat(timespec="seconds"),
                )
            except SessionExpiredError as exc:
                logger.error("Web-Job Session abgelaufen: %s", exc)
                self._set_state(
                    status="session_expired",
                    message="Bitte Session neu anmelden! Klicke oben auf „Moodle Login“, um dich erneut anzumelden.",
                    finished_at=datetime.now().isoformat(timespec="seconds"),
                )
            except Exception as exc:
                logger.exception("Web-Job '%s' fehlgeschlagen: %s", action, exc)
                self._set_state(
                    status="error",
                    message=str(exc),
                    finished_at=datetime.now().isoformat(timespec="seconds"),
                )

        thread = threading.Thread(target=runner, name=f"web-job-{action}", daemon=True)
        thread.start()
        return True, snapshot

    def trigger_login(self) -> tuple[bool, dict[str, Any]]:
        def _run(progress: Callable[[str], None]) -> str:
            settings = load_settings(reload_env=True)
            progress(
                "Chromium-Login-Fenster wurde geöffnet (ggf. kurz in der Windows-Taskleiste nachsehen). "
                "Bitte in Moodle anmelden – das Fenster schließt danach automatisch."
            )
            python_exe = settings.base_dir / ".venv" / "Scripts" / "python.exe"
            exe = str(python_exe) if python_exe.exists() else sys.executable
            main_py = str(settings.base_dir / "main.py")

            kwargs: dict[str, Any] = {
                "cwd": str(settings.base_dir),
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if sys.platform == "win32":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 1  # SW_SHOWNORMAL -> ensures Chromium pops up visibly
                kwargs["startupinfo"] = si
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

            proc = subprocess.Popen([exe, main_py, "--login"], **kwargs)
            try:
                _out, _err = proc.communicate(timeout=320)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise RuntimeError("Zeitüberschreitung beim Moodle-Login (5 Minuten).")

            if proc.returncode != 0:
                raise RuntimeError(
                    "Login wurde nicht abgeschlossen (Fenster geschlossen oder abgebrochen)."
                )
            return "Moodle-Session erfolgreich gespeichert! Du kannst jetzt „Jetzt aktualisieren“ klicken."

        return self.start_job("login", "Öffne Chromium für den Moodle-Login...", _run)

    def trigger_credential_login(
        self, username: str, password: str, remember: bool = True
    ) -> tuple[bool, dict[str, Any]]:
        def _run(progress: Callable[[str], None]) -> str:
            settings = load_settings(reload_env=True)
            progress("Melde mich bei Moodle (PPH Augustinum) an und speichere Session-Cookies...")
            ok, message = MoodleScraper(settings).login_with_credentials(
                username, password, remember=remember
            )
            if not ok:
                raise RuntimeError(message)
            return message

        return self.start_job("login", "Verbinde mit Moodle-Anmeldeseite...", _run)

    def trigger_scan(self, send_email: bool = False, visible: bool = False) -> tuple[bool, dict[str, Any]]:
        def _run(progress: Callable[[str], None]) -> str:
            settings = load_settings(reload_env=True)
            outcome = run_briefing_pipeline(
                settings=settings,
                send_email=send_email,
                save_state=True,
                visible=visible,
                progress_cb=progress,
            )
            if outcome.email_sent:
                return f"Briefing erstellt und per E-Mail an {settings.email_to} gesendet!"
            return (
                f"Dashboard aktualisiert ({outcome.stats['courses']} Kurse, "
                f"{outcome.stats['tasks']} Aufgaben)."
            )

        action = "scan_email" if send_email else "scan"
        return self.start_job(action, "Starte Moodle-Scan...", _run)

    def trigger_deep_event_scan(self, force: bool = False) -> tuple[bool, dict[str, Any]]:
        def _run(progress: Callable[[str], None]) -> str:
            settings = load_settings(reload_env=True)
            res = run_deep_event_scan(settings=settings, force=force, progress_cb=progress)
            return (
                f"Tiefen-Scan fertig! {res['total_events']} Termine aus "
                f"{res['docs_scanned']} Quellen ({res['courses']} Kurse) bereit."
            )

        return self.start_job(
            "scan_events",
            "Starte Tiefen-Scan aller Kurse, PDFs, Excel-, Word- und PowerPoint-Dateien...",
            _run,
        )

    def trigger_phonline_login_and_sync(
        self,
        username: str,
        password: str,
        remember: bool = True,
        on_success_cb: Callable[[str, str], None] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        def _run(progress: Callable[[str], None]) -> str:
            settings = load_settings(reload_env=True)
            progress("Prüfe PH-Online Zugangsdaten (PPH Augustinum)...")
            ok, msg = PHOnlineScraper(settings).login_and_save(
                username, password, remember=remember
            )
            if not ok:
                raise RuntimeError(msg)
            if on_success_cb and remember:
                try:
                    on_success_cb(username, password)
                except Exception as exc:
                    logger.debug("PH-Online Cloud-Sync Hinweis: %s", exc)
            count = run_phonline_exam_sync(settings=settings, progress_cb=progress)
            if count == 0:
                return (
                    "PH-Online verbunden! Du bist aktuell zu 0 Prüfungen angemeldet – "
                    "alle unverbindlichen Mehrfachtermine wurden entfernt."
                )
            return (
                f"PH-Online verbunden! {count} angemeldete Prüfung(en) wurden übernommen "
                "(unangemeldete Termine entfernt)."
            )

        return self.start_job("phonline", "Verbinde mit PH-Online...", _run)

    def trigger_phonline_sync(self) -> tuple[bool, dict[str, Any]]:
        def _run(progress: Callable[[str], None]) -> str:
            settings = load_settings(reload_env=True)
            count = run_phonline_exam_sync(settings=settings, progress_cb=progress)
            if count == 0:
                return "PH-Online geprüft: Aktuell 0 angemeldete Prüfungen."
            return f"PH-Online aktualisiert: {count} angemeldete Prüfung(en) im Kalender."

        return self.start_job("phonline", "Prüfe angemeldete Prüfungen in PH-Online...", _run)
