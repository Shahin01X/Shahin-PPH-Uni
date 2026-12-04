"""FastAPI local web server for the Moodle Daily Briefing Dashboard."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.ai_briefing import parse_briefing_sections, render_markdown_fragment, summarize_task
from src.config import load_settings, save_env_updates
from src.logger import setup_logging
from src.moodle_scraper import MoodleScraper, SessionExpiredError
from src.service import JobManager, send_test_email_action
from src.storage import StateStore

logger = logging.getLogger("moodle_briefing.web")


class ScanRequest(BaseModel):
    send_email: bool = False
    visible: bool = False


class CredentialLoginRequest(BaseModel):
    username: str
    password: str
    remember: bool = True


class TaskSummarizeRequest(BaseModel):
    task_key: str
    force: bool = False


class SettingsUpdateRequest(BaseModel):
    gemini_api_key: str | None = None
    gemini_model: str | None = None
    moodle_course_filter: str | None = None
    email_enabled: bool | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    smtp_app_password: str | None = None
    email_from: str | None = None
    email_to: str | None = None
    lookback_hours: int | None = None


class EmailToggleRequest(BaseModel):
    enabled: bool


class EventScanRequest(BaseModel):
    force: bool = False


class PHOnlineLoginRequest(BaseModel):
    username: str
    password: str
    remember: bool = True
    sync_cloud: bool = True


def _sync_github_phonline_secrets(username: str, password: str) -> bool:
    """Best-effort sync of PHONLINE_USERNAME / PHONLINE_PASSWORD as encrypted GitHub Secrets."""
    gh_exe = _find_gh_exe()
    if not gh_exe:
        return False
    repo = os.getenv("GITHUB_REPO", "Shahin01X/Shahin-PPH-Uni").strip()
    try:
        for name, val in (("PHONLINE_USERNAME", username), ("PHONLINE_PASSWORD", password)):
            proc = subprocess.run(
                [gh_exe, "secret", "set", name, "--repo", repo],
                input=val.encode("utf-8"),
                capture_output=True,
                timeout=12,
                check=False,
            )
            if proc.returncode != 0:
                return False
        logger.info("PH-Online Zugangsdaten als verschlüsselte GitHub Secrets synchronisiert.")
        return True
    except Exception as exc:
        logger.debug("PH-Online GitHub Secret Sync übersprungen: %s", exc)
        return False


def _find_gh_exe() -> str | None:
    found = shutil.which("gh")
    if found:
        return found
    local_app = os.getenv("LOCALAPPDATA", "")
    if local_app:
        candidates = list(Path(local_app).glob("Microsoft/WinGet/Packages/*GitHub.cli*/**/gh.exe"))
        if candidates:
            return str(candidates[0])
    return None


def _sync_github_email_enabled(enabled: bool) -> bool:
    """Best-effort sync of EMAIL_ENABLED repository variable on GitHub Actions."""
    gh_exe = _find_gh_exe()
    if not gh_exe:
        return False
    repo = os.getenv("GITHUB_REPO", "Shahin01X/Shahin-PPH-Uni").strip()
    try:
        proc = subprocess.run(
            [gh_exe, "variable", "set", "EMAIL_ENABLED", "--repo", repo, "--body", "true" if enabled else "false"],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            logger.info("GitHub Cloud Variable EMAIL_ENABLED=%s synchronisiert.", enabled)
            return True
    except Exception as exc:
        logger.debug("GitHub EMAIL_ENABLED Sync übersprungen: %s", exc)
    return False


def _mask_secret(value: str, placeholder_prefix: str = "") -> str:
    if not value or (placeholder_prefix and value.startswith(placeholder_prefix)):
        return ""
    if len(value) <= 6:
        return "••••••"
    return f"{value[:3]}••••••{value[-3:]}"


def _enrich_briefing(briefing: dict[str, Any] | None) -> dict[str, Any] | None:
    if not briefing:
        return None
    enriched = dict(briefing)
    enriched["sections"] = parse_briefing_sections(briefing.get("markdown_body", ""))
    return enriched


def create_app() -> FastAPI:
    initial_settings = load_settings(reload_env=True)
    setup_logging(initial_settings.log_file, level_name=initial_settings.log_level)

    app = FastAPI(
        title="Moodle Daily Briefing",
        version="2.0.0",
        docs_url=None,
        redoc_url=None,
    )

    @app.middleware("http")
    async def disable_static_cache(request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, must-revalidate"
        return response

    jobs = JobManager()

    if initial_settings.web_dir.exists():
        app.mount(
            "/static",
            StaticFiles(directory=str(initial_settings.web_dir)),
            name="static",
        )

    @app.get("/")
    def serve_index() -> FileResponse:
        settings = load_settings()
        index_path = settings.web_dir / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="Frontend nicht gefunden.")
        return FileResponse(index_path)

    @app.get("/api/dashboard")
    def get_dashboard() -> JSONResponse:
        settings = load_settings(reload_env=True)
        store = StateStore(settings.db_path)
        data = store.get_dashboard_data()

        now = datetime.now(settings.tz)
        horizon_48h = now + timedelta(hours=48)
        open_tasks = 0
        critical_tasks = 0
        for task in data["tasks"]:
            if task.get("ai_summary"):
                task["ai_summary_html"] = render_markdown_fragment(task["ai_summary"])
            else:
                task["ai_summary_html"] = ""
            is_done = task.get("status") == "Abgegeben"
            if not is_done:
                open_tasks += 1
            if not is_done and task.get("due_at"):
                try:
                    due_dt = datetime.fromisoformat(task["due_at"])
                    if due_dt.tzinfo is None:
                        due_dt = due_dt.replace(tzinfo=settings.tz)
                    if due_dt <= horizon_48h:
                        critical_tasks += 1
                except ValueError:
                    pass

        last_run = data["runs"][0] if data["runs"] else None
        session_expired = bool(last_run and last_run.get("status") == "session_expired")

        payload = {
            "now": now.isoformat(),
            "moodle_base_url": settings.moodle_base_url,
            "web_url": settings.web_url,
            "status": {
                "ai_configured": settings.is_ai_configured,
                "email_configured": settings.is_email_configured,
                "email_enabled": settings.email_enabled,
                "has_saved_profile": settings.has_saved_profile,
                "has_saved_credentials": settings.has_saved_credentials,
                "has_phonline_credentials": settings.has_phonline_credentials,
                "session_expired": session_expired,
                "course_filter": settings.moodle_course_filter,
                "gemini_model": settings.gemini_model,
                "email_to": settings.email_to,
            },
            "kpis": {
                "courses": len(data["courses"]),
                "tasks": len(data["tasks"]),
                "open_tasks": open_tasks,
                "critical_tasks": critical_tasks,
                "announcements": len(data["announcements"]),
                "materials": len(data["materials"]),
            },
            "last_successful_run": data["last_successful_run"],
            "latest_briefing": _enrich_briefing(data["latest_briefing"]),
            "briefing_history": data["briefing_history"],
            "courses": data["courses"],
            "tasks": data["tasks"],
            "announcements": data["announcements"],
            "materials": data["materials"],
            "events": data["events"],
            "events_meta": data["events_meta"],
            "runs": data["runs"],
            "job": jobs.get_state(),
        }
        return JSONResponse(payload)

    @app.get("/api/briefings/{briefing_id}")
    def get_briefing(briefing_id: int) -> JSONResponse:
        settings = load_settings()
        store = StateStore(settings.db_path)
        briefing = store.get_briefing(briefing_id)
        if not briefing:
            raise HTTPException(status_code=404, detail="Briefing nicht gefunden.")
        return JSONResponse(_enrich_briefing(briefing))

    @app.get("/api/job")
    def get_job_status() -> JSONResponse:
        return JSONResponse(jobs.get_state())

    @app.post("/api/actions/login")
    def action_login() -> JSONResponse:
        started, state = jobs.trigger_login()
        if not started:
            raise HTTPException(
                status_code=409,
                detail=f"Es läuft bereits eine Aktion ({state.get('action')}). Bitte kurz warten.",
            )
        return JSONResponse(state)

    @app.post("/api/actions/login-credentials")
    def action_login_credentials(req: CredentialLoginRequest) -> JSONResponse:
        username = req.username.strip()
        password = req.password
        if not username or not password:
            raise HTTPException(
                status_code=400,
                detail="Bitte Anmeldename und Kennwort eingeben.",
            )
        started, state = jobs.trigger_credential_login(username, password, remember=req.remember)
        if not started:
            raise HTTPException(
                status_code=409,
                detail=f"Es läuft bereits eine Aktion ({state.get('action')}). Bitte kurz warten.",
            )
        return JSONResponse(state)

    @app.post("/api/actions/scan")
    def action_scan(req: ScanRequest) -> JSONResponse:
        settings = load_settings(reload_env=True)
        if not settings.is_ai_configured:
            raise HTTPException(
                status_code=400,
                detail="Bitte trage zuerst deinen GEMINI_API_KEY im Tab „Einstellungen“ ein.",
            )
        if req.send_email and not settings.is_email_configured:
            raise HTTPException(
                status_code=400,
                detail="Bitte trage zuerst deine Gmail-SMTP-Daten im Tab „Einstellungen“ ein.",
            )
        started, state = jobs.trigger_scan(send_email=req.send_email, visible=req.visible)
        if not started:
            raise HTTPException(
                status_code=409,
                detail=f"Es läuft bereits eine Aktion ({state.get('action')}). Bitte kurz warten.",
            )
        return JSONResponse(state)

    @app.post("/api/actions/scan-events")
    def action_scan_events(req: EventScanRequest) -> JSONResponse:
        settings = load_settings(reload_env=True)
        if not settings.is_ai_configured:
            raise HTTPException(
                status_code=400,
                detail="Bitte trage zuerst deinen GEMINI_API_KEY im Tab „Einstellungen“ ein.",
            )
        started, state = jobs.trigger_deep_event_scan(force=req.force)
        if not started:
            raise HTTPException(
                status_code=409,
                detail=f"Es läuft bereits eine Aktion ({state.get('action')}). Bitte kurz warten.",
            )
        return JSONResponse(state)

    @app.post("/api/actions/phonline-login")
    def action_phonline_login(req: PHOnlineLoginRequest) -> JSONResponse:
        username = req.username.strip()
        password = req.password
        if not username or not password:
            raise HTTPException(
                status_code=400,
                detail="Bitte PH-Online Benutzername und Kennwort eingeben.",
            )
        cb = _sync_github_phonline_secrets if req.sync_cloud else None
        started, state = jobs.trigger_phonline_login_and_sync(
            username=username,
            password=password,
            remember=req.remember,
            on_success_cb=cb,
        )
        if not started:
            raise HTTPException(
                status_code=409,
                detail=f"Es läuft bereits eine Aktion ({state.get('action')}). Bitte kurz warten.",
            )
        return JSONResponse(state)

    @app.post("/api/actions/phonline-sync")
    def action_phonline_sync() -> JSONResponse:
        settings = load_settings(reload_env=True)
        if not settings.has_phonline_credentials:
            raise HTTPException(
                status_code=400,
                detail="Bitte verbinde zuerst dein PH-Online-Konto über „🎓 PH-Online Login“.",
            )
        started, state = jobs.trigger_phonline_sync()
        if not started:
            raise HTTPException(
                status_code=409,
                detail=f"Es läuft bereits eine Aktion ({state.get('action')}). Bitte kurz warten.",
            )
        return JSONResponse(state)

    @app.post("/api/actions/test-email")
    def action_test_email() -> JSONResponse:
        settings = load_settings(reload_env=True)
        try:
            send_test_email_action(settings)
            return JSONResponse(
                {
                    "ok": True,
                    "message": f"Test-E-Mail erfolgreich an {settings.email_to} gesendet!",
                }
            )
        except Exception as exc:
            logger.error("Web Test-E-Mail fehlgeschlagen: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/tasks/summarize")
    def summarize_task_api(req: TaskSummarizeRequest) -> JSONResponse:
        settings = load_settings(reload_env=True)
        store = StateStore(settings.db_path)
        task = store.get_task_by_key(req.task_key)
        if not task:
            raise HTTPException(status_code=404, detail="Aufgabe nicht gefunden.")

        if task.get("ai_summary") and not req.force:
            return JSONResponse(
                {
                    "task_key": req.task_key,
                    "summary": task["ai_summary"],
                    "summary_html": render_markdown_fragment(task["ai_summary"]),
                    "description": task.get("description", ""),
                    "status": task.get("status", "Offen"),
                    "cached": True,
                }
            )

        if not settings.is_ai_configured:
            raise HTTPException(
                status_code=400,
                detail="Bitte zuerst deinen GEMINI_API_KEY in den Einstellungen eintragen.",
            )

        description = (task.get("description") or "").strip()
        updated_status = task.get("status", "Offen")

        # Fetch full Moodle instructions on-demand if not yet scraped (or when force-refreshing)
        if task.get("url") and (req.force or len(description) < 40):
            try:
                fetched_desc, fetched_status = MoodleScraper(settings).fetch_task_details(
                    task["url"], current_status=updated_status
                )
                if fetched_desc:
                    description = fetched_desc
                if fetched_status:
                    updated_status = fetched_status
            except SessionExpiredError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            except Exception as exc:
                logger.warning("Moodle-Detailabruf für '%s' fehlgeschlagen: %s", task["title"], exc)

        task["status"] = updated_status
        summary = summarize_task(settings=settings, task=task, description=description)
        store.update_task_summary(
            task_key=req.task_key,
            ai_summary=summary,
            description=description,
            status=updated_status,
        )
        return JSONResponse(
            {
                "task_key": req.task_key,
                "summary": summary,
                "summary_html": render_markdown_fragment(summary),
                "description": description,
                "status": updated_status,
                "cached": False,
            }
        )

    @app.get("/api/settings")
    def get_settings_api() -> JSONResponse:
        s = load_settings(reload_env=True)
        return JSONResponse(
            {
                "ai_configured": s.is_ai_configured,
                "gemini_api_key_masked": _mask_secret(s.gemini_api_key, "dein_"),
                "gemini_model": s.gemini_model,
                "moodle_base_url": s.moodle_base_url,
                "moodle_course_filter": s.moodle_course_filter,
                "smtp_host": s.smtp_host,
                "smtp_port": s.smtp_port,
                "smtp_user": "" if s.smtp_user == "deine.gmail@gmail.com" else s.smtp_user,
                "email_configured": s.is_email_configured,
                "email_enabled": s.email_enabled,
                "smtp_app_password_masked": (
                    "" if "xxxx" in s.smtp_app_password.lower() else _mask_secret(s.smtp_app_password)
                ),
                "email_from": "" if s.email_from == "deine.gmail@gmail.com" else s.email_from,
                "email_to": s.email_to,
                "lookback_hours": s.lookback_hours,
            }
        )

    @app.post("/api/settings")
    def update_settings_api(req: SettingsUpdateRequest) -> JSONResponse:
        updates: dict[str, str] = {}
        if req.gemini_api_key is not None and req.gemini_api_key.strip():
            updates["GEMINI_API_KEY"] = req.gemini_api_key.strip()
        if req.gemini_model is not None and req.gemini_model.strip():
            updates["GEMINI_MODEL"] = req.gemini_model.strip()
        if req.moodle_course_filter in {"inprogress", "all", "favourites"}:
            updates["MOODLE_COURSE_FILTER"] = req.moodle_course_filter
        if req.email_enabled is not None:
            updates["EMAIL_ENABLED"] = "true" if req.email_enabled else "false"
        if req.smtp_host is not None and req.smtp_host.strip():
            updates["SMTP_HOST"] = req.smtp_host.strip()
        if req.smtp_port is not None and 1 <= req.smtp_port <= 65535:
            updates["SMTP_PORT"] = str(req.smtp_port)
        if req.smtp_user is not None and req.smtp_user.strip():
            updates["SMTP_USER"] = req.smtp_user.strip()
            if not req.email_from:
                updates["EMAIL_FROM"] = req.smtp_user.strip()
        if req.smtp_app_password is not None and req.smtp_app_password.strip():
            updates["SMTP_APP_PASSWORD"] = req.smtp_app_password.replace(" ", "").strip()
        if req.email_from is not None and req.email_from.strip():
            updates["EMAIL_FROM"] = req.email_from.strip()
        if req.email_to is not None and req.email_to.strip():
            updates["EMAIL_TO"] = req.email_to.strip()
        if req.lookback_hours is not None and 1 <= req.lookback_hours <= 336:
            updates["LOOKBACK_HOURS"] = str(req.lookback_hours)

        saved = save_env_updates(updates)
        if req.email_enabled is not None:
            _sync_github_email_enabled(req.email_enabled)
        logger.info("Einstellungen über Web-UI aktualisiert (%s).", ", ".join(updates.keys()))
        return JSONResponse(
            {
                "ok": True,
                "message": "Einstellungen gespeichert.",
                "ai_configured": saved.is_ai_configured,
                "email_configured": saved.is_email_configured,
                "email_enabled": saved.email_enabled,
            }
        )

    @app.post("/api/settings/email-toggle")
    def toggle_email_api(req: EmailToggleRequest) -> JSONResponse:
        saved = save_env_updates({"EMAIL_ENABLED": "true" if req.enabled else "false"})
        cloud_synced = _sync_github_email_enabled(req.enabled)
        scope = "lokal & Cloud" if cloud_synced else "lokal"
        msg = (
            f"E-Mail-Versand aktiviert ({scope})."
            if saved.email_enabled
            else f"E-Mail-Versand ausgeschaltet ({scope}) – deine Handy-App aktualisiert sich trotzdem weiter."
        )
        return JSONResponse(
            {
                "ok": True,
                "email_enabled": saved.email_enabled,
                "cloud_synced": cloud_synced,
                "message": msg,
            }
        )

    @app.get("/api/logs")
    def get_logs(lines: int = 120) -> JSONResponse:
        settings = load_settings()
        lines = max(10, min(lines, 500))
        if not settings.log_file.exists():
            return JSONResponse({"lines": [], "path": str(settings.log_file)})
        all_lines = settings.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        return JSONResponse(
            {
                "lines": all_lines[-lines:],
                "path": str(settings.log_file),
            }
        )

    return app


app = create_app()
