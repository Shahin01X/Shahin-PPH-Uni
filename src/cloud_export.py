"""Static Mobile PWA exporter with client-side AES-256-GCM encryption for GitHub Pages."""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from src.ai_briefing import (
    parse_briefing_sections,
    render_markdown_fragment,
    summarize_task,
)
from src.config import Settings
from src.storage import StateStore

logger = logging.getLogger("moodle_briefing.cloud")

PBKDF2_ITERATIONS = 200_000


def encrypt_json_payload(payload: dict[str, Any], passcode: str) -> dict[str, Any]:
    """Encrypt a JSON-serializable dict with AES-256-GCM (Web Crypto compatible)."""
    if not passcode or len(passcode) < 4:
        raise ValueError(
            "APP_PASSCODE muss mindestens 4 Zeichen lang sein (für die Verschlüsselung der Handy-App)."
        )

    salt = os.urandom(16)
    iv = os.urandom(12)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    key = kdf.derive(passcode.encode("utf-8"))
    plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(iv, plaintext, None)

    return {
        "v": 1,
        "alg": "AES-256-GCM",
        "kdf": "PBKDF2-SHA256",
        "iter": PBKDF2_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ciphertext).decode("ascii"),
        "updated_at": payload.get("now"),
    }


def pregenerate_open_task_summaries(
    settings: Settings, store: StateStore, max_generate: int = 12
) -> int:
    """Ensure open upcoming tasks have cached AI summaries before exporting the mobile PWA."""
    if not settings.is_ai_configured:
        return 0
    data = store.get_dashboard_data()
    generated = 0
    for task in data["tasks"]:
        if generated >= max_generate:
            break
        if (task.get("status") or "").strip().lower() == "abgegeben":
            continue
        if task.get("ai_summary"):
            continue
        try:
            summary = summarize_task(
                settings=settings,
                task=task,
                description=task.get("description", ""),
            )
            store.update_task_summary(
                task_key=task["task_key"],
                ai_summary=summary,
            )
            generated += 1
        except Exception as exc:
            logger.warning(
                "Vorab-Zusammenfassung für '%s' übersprungen: %s",
                task.get("title", ""),
                exc,
            )
    if generated:
        logger.info("%d Aufgaben-Zusammenfassungen für die Handy-App vorbereitet.", generated)
    return generated


def export_cloud_pwa(
    settings: Settings,
    passcode: str,
    output_dir: Path | None = None,
    pregenerate_summaries: bool = True,
) -> Path:
    """Export an encrypted static Mobile PWA bundle ready for GitHub Pages."""
    out_dir = output_dir or (settings.base_dir / "docs")
    out_dir.mkdir(parents=True, exist_ok=True)

    store = StateStore(settings.db_path)
    if pregenerate_summaries:
        pregenerate_open_task_summaries(settings, store)

    data = store.get_dashboard_data()
    now = datetime.now(settings.tz)
    horizon_48h = now + timedelta(hours=48)

    open_tasks = 0
    critical_tasks = 0
    for task in data["tasks"]:
        task["ai_summary_html"] = (
            render_markdown_fragment(task["ai_summary"])
            if task.get("ai_summary")
            else ""
        )
        is_done = (task.get("status") or "").strip().lower() == "abgegeben"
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

    latest_briefing = data["latest_briefing"]
    if latest_briefing:
        latest_briefing = dict(latest_briefing)
        latest_briefing["sections"] = parse_briefing_sections(
            latest_briefing.get("markdown_body", "")
        )

    briefings_by_id: dict[str, Any] = {}
    for item in data["briefing_history"][:10]:
        full_b = store.get_briefing(item["id"])
        if full_b:
            full_b["sections"] = parse_briefing_sections(full_b.get("markdown_body", ""))
            # Omit heavy full email HTML from mobile JSON bundle to keep payload tiny & fast
            full_b.pop("html_body", None)
            briefings_by_id[str(item["id"])] = full_b

    if latest_briefing:
        latest_briefing.pop("html_body", None)

    payload: dict[str, Any] = {
        "now": now.isoformat(),
        "moodle_base_url": settings.moodle_base_url,
        "status": {
            "ai_configured": True,
            "email_configured": True,
            "has_saved_profile": True,
            "session_expired": False,
            "course_filter": settings.moodle_course_filter,
            "gemini_model": settings.gemini_model,
            "email_to": settings.email_to,
            "cloud_repo": os.getenv("GITHUB_REPOSITORY", "Shahin01X/Shahin-PPH-Uni"),
            "cloud_workflow": "daily_briefing.yml",
        },
        "kpis": {
            "courses": len(data["courses"]),
            "tasks": len(data["tasks"]),
            "open_tasks": open_tasks,
            "critical_tasks": critical_tasks,
            "announcements": len(data["announcements"]),
            "materials": len(data["materials"]),
        },
        "last_successful_run": data["last_successful_run"] or now.isoformat(),
        "latest_briefing": latest_briefing,
        "briefing_history": data["briefing_history"],
        "briefings_by_id": briefings_by_id,
        "courses": data["courses"],
        "tasks": data["tasks"],
        "announcements": data["announcements"],
        "materials": data["materials"],
        "events": data["events"],
        "events_meta": data["events_meta"],
        "runs": data["runs"][:10],
        "job": {"status": "idle"},
    }

    encrypted_blob = encrypt_json_payload(payload, passcode)
    (out_dir / "data.enc.json").write_text(
        json.dumps(encrypted_blob, ensure_ascii=False),
        encoding="utf-8",
    )

    # Copy static frontend assets and adapt index.html for static Cloud PWA mode
    for asset in ("styles.css", "app.js", "manifest.json", "icon.svg"):
        src_file = settings.web_dir / asset
        if src_file.exists():
            shutil.copy2(src_file, out_dir / asset)

    index_html = (settings.web_dir / "index.html").read_text(encoding="utf-8")
    index_html = index_html.replace('href="/static/', 'href="./')
    index_html = index_html.replace('src="/static/', 'src="./')
    for script_tag in (
        '<script src="./app.js?v=10"></script>',
        '<script src="./app.js?v=9"></script>',
        '<script src="./app.js?v=8"></script>',
        '<script src="./app.js?v=7"></script>',
        '<script src="./app.js?v=6"></script>',
        '<script src="./app.js?v=5"></script>',
        '<script src="./app.js?v=4"></script>',
        '<script src="./app.js"></script>',
    ):
        if script_tag in index_html:
            index_html = index_html.replace(
                script_tag,
                f'<script>window.APP_MODE = "cloud";</script>\n  {script_tag}',
            )
            break
    (out_dir / "index.html").write_text(index_html, encoding="utf-8")
    # Prevent GitHub Pages Jekyll from ignoring files
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    logger.info("Verschlüsselte Handy-App (PWA) erfolgreich exportiert nach: %s", out_dir)
    return out_dir
