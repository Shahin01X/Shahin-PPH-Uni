"""Gemini API integration and HTML/Text formatting for the Moodle Daily Briefing."""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from html import escape
from typing import Any

import markdown
from google import genai

from src.config import Settings
from src.storage import MoodleDiff, MoodleSnapshot, MoodleTask

logger = logging.getLogger("moodle_briefing.ai")

FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
    "gemini-4-argon",
)

SYSTEM_INSTRUCTION = """Du bist der persönliche, pragmatische Studien-Assistent für ein Studium an der PPH Augustinum.
Erstelle aus den übergebenen Moodle-Daten ein glasklares, motivierendes und extrem übersichtliches Tages-Briefing auf Deutsch.

Halte dich STRIKT an folgende Struktur mit exakt diesen vier Markdown-Überschriften (H2):

## 🔴 KRITISCH / HEUTE & MORGEN
- Liste ausschließlich noch OFFENE, als Entwurf vorliegende oder überfällige Abgaben, Tests, Quizzes und Termine auf, die in den nächsten 48 Stunden fällig sind.
- Bereits abgegebene Aufgaben sind bereits herausgefiltert – erinnere NIEMALS an bereits abgegebene Aufgaben!
- Gib IMMER Kursname, Titel, exaktes Datum + Uhrzeit und den Status (z. B. **Offen**, **Überfällig** oder **Entwurf**) an.
- Verlinke jede Aufgabe als Markdown-Link `[Titel](URL)`, wenn eine URL vorhanden ist.
- Wenn nichts Offenes in den nächsten 48 Stunden ansteht, schreibe einen kurzen, beruhigenden Satz (z. B. „Keine dringenden offenen Fristen in den nächsten 48 Stunden – entspannt durchatmen!“).

## 🟡 DIESE WOCHE
- Liste alle weiteren Aufgaben, Tests und Termine der nächsten 7 Tage (ab +48h bis +7 Tage), sortiert nach Dringlichkeit/Fälligkeit.
- Gib Kursname, Titel (mit Link falls vorhanden), Datum + Uhrzeit und Status an.
- Wenn nichts ansteht, schreibe kurz „Keine weiteren Fristen in den nächsten 7 Tagen.“

## 🟢 NEU IN MOODLE
- Fasse alle neuen Ankündigungen/Forenbeiträge (letzte 48 Stunden bzw. neu seit dem letzten Check) und alle neu hochgeladenen Materialien/Dateien zusammen.
- Gruppiere übersichtlich nach Kurs oder Stichpunkten mit direktem Link.
- Falls `is_first_run` = true ist: Erkläre in einem kurzen Nebensatz, dass dies der erste Durchlauf ist (Baseline wurde gespeichert; ab morgen werden alle neu hochgeladenen Dateien exakt erkannt) und liste trotzdem alle Forenbeiträge/Ankündigungen der letzten 48 Stunden auf.
- Wenn es seit dem letzten Check nichts Neues gibt, schreibe kurz „Keine neuen Dateien oder Forenbeiträge seit dem letzten Check.“

## 💡 TAGES-FOKUS
- Gib eine kurze, pragmatische und motivierende Empfehlung in maximal 2–3 Sätzen, womit heute als Erstes gestartet werden sollte.

Stilregeln:
- Schreibe präzise, freundlich und ohne Füllwörter.
- Verwende IMMER nur den kurzen, klaren Fachnamen (z. B. „Schriftspracherwerb“ statt technischer Kursnummern wie „2026W_BP13DE0200_Schriftspracherwerb“).
- Wenn eine Frist exakt um **00:00 Uhr** endet (z. B. Fr, 04.12.2026 00:00), weise explizit klar darauf hin, dass das der Tagesbeginn ist (z. B. „Nacht von Do auf Fr, 04.12., 00:00 Uhr“), damit es zu keinen Verwechslungen mit dem Abend desselben Tages kommt.
- Erfinde NIEMALS Termine, Kurse, Uhrzeiten oder Dateien, die nicht in den Rohdaten stehen.
- Nutze nur sauberes Markdown (Überschriften, Aufzählungen, **Fettdruck**, Links). Kein Codeblock um das gesamte Briefing.
"""


@dataclass
class BriefingResult:
    subject: str
    markdown_body: str
    plain_text: str
    html_body: str
    generated_at: str


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _build_payload(
    snapshot: MoodleSnapshot, diff: MoodleDiff, now: datetime
) -> dict[str, Any]:
    """Structure scraped data with explicit time buckets so Gemini cannot miscalculate dates."""
    horizon_48h = now + timedelta(hours=48)
    horizon_7d = now + timedelta(days=7)

    critical_48h: list[dict[str, Any]] = []
    this_week: list[dict[str, Any]] = []
    later: list[dict[str, Any]] = []

    def serialize_task(t: MoodleTask) -> dict[str, Any]:
        return {
            "course_name": t.course_name,
            "title": t.title,
            "type": t.activity_type,
            "due_at": t.due_at,
            "due_label": t.due_label,
            "status": t.status,
            "url": t.url,
            "description": t.description,
        }

    for task in snapshot.tasks:
        # Bereits abgegebene Aufgaben komplett aus den Erinnerungen entfernen
        if (task.status or "").strip().lower() == "abgegeben":
            continue
        due_dt = _parse_iso(task.due_at)
        item = serialize_task(task)
        if due_dt is None:
            later.append(item)
            continue
        if due_dt.tzinfo is None and now.tzinfo is not None:
            due_dt = due_dt.replace(tzinfo=now.tzinfo)

        if due_dt <= horizon_48h:
            critical_48h.append(item)
        elif due_dt <= horizon_7d:
            this_week.append(item)
        else:
            later.append(item)

    # On first run, don't flood the AI prompt with every historical course PDF
    new_materials_payload = (
        []
        if diff.is_first_run
        else [asdict(m) for m in diff.new_materials[:40]]
    )

    weekdays_de = [
        "Montag",
        "Dienstag",
        "Mittwoch",
        "Donnerstag",
        "Freitag",
        "Samstag",
        "Sonntag",
    ]

    return {
        "meta": {
            "now_iso": now.isoformat(),
            "today_label": f"{weekdays_de[now.weekday()]}, {now.strftime('%d.%m.%Y %H:%M')}",
            "horizon_48h_iso": horizon_48h.isoformat(),
            "horizon_7d_iso": horizon_7d.isoformat(),
            "is_first_run": diff.is_first_run,
            "previous_run_at": diff.previous_run_at,
            "active_courses_count": len(snapshot.courses),
            "total_materials_tracked": len(snapshot.materials),
        },
        "active_courses": [c.name for c in snapshot.courses],
        "tasks_next_48h_or_overdue": critical_48h,
        "tasks_next_7_days": this_week,
        "tasks_later_preview": later[:10],
        "diff_since_last_check": {
            "new_courses": [c.name for c in diff.new_courses],
            "new_tasks_count": len(diff.new_tasks),
            "updated_tasks": diff.updated_tasks[:15],
            "recent_or_new_announcements": [
                asdict(a) for a in diff.recent_announcements[:20]
            ],
            "new_materials": new_materials_payload,
        },
    }


def parse_briefing_sections(markdown_body: str) -> list[dict[str, str]]:
    """Split a Markdown briefing by H2 headings into typed HTML cards for the Web UI."""
    sections: list[dict[str, str]] = []
    current_title = "Übersicht"
    current_lines: list[str] = []

    def flush() -> None:
        raw_md = "\n".join(current_lines).strip()
        if not raw_md and not sections:
            return
        if not raw_md:
            return
        upper = current_title.upper()
        if "KRITISCH" in upper or "🔴" in current_title:
            kind = "critical"
        elif "WOCHE" in upper or "🟡" in current_title:
            kind = "week"
        elif "NEU" in upper or "🟢" in current_title:
            kind = "news"
        elif "FOKUS" in upper or "💡" in current_title:
            kind = "focus"
        else:
            kind = "info"

        html = markdown.markdown(raw_md, extensions=["extra", "sane_lists", "nl2br"])
        html = html.replace("<a ", '<a target="_blank" rel="noopener noreferrer" ')
        sections.append({"title": current_title, "kind": kind, "html": html})

    for line in (markdown_body or "").splitlines():
        if line.startswith("## "):
            flush()
            current_title = line[3:].strip()
            current_lines = []
        else:
            current_lines.append(line)
    flush()
    return sections


def render_html_email(
    markdown_body: str,
    now: datetime,
    stats: dict[str, int],
    moodle_base_url: str,
    web_url: str = "http://localhost:8000",
) -> str:
    """Convert the Markdown briefing into a clean, responsive HTML email."""
    weekdays_de = [
        "Montag",
        "Dienstag",
        "Mittwoch",
        "Donnerstag",
        "Freitag",
        "Samstag",
        "Sonntag",
    ]
    date_header = f"{weekdays_de[now.weekday()]}, {now.strftime('%d.%m.%Y')}"

    content_html = markdown.markdown(
        markdown_body,
        extensions=["extra", "sane_lists", "nl2br"],
    )

    # Style H2 headings nicely for email clients (inline styles work across Outlook/Gmail/Apple Mail)
    content_html = content_html.replace(
        "<h2>",
        '<h2 style="margin:24px 0 10px 0;padding:10px 14px;background:#f4f6fa;'
        'border-left:4px solid #2563eb;border-radius:6px;font-size:16px;'
        'color:#0f172a;letter-spacing:0.2px;">',
    )
    content_html = content_html.replace(
        "<ul>",
        '<ul style="margin:8px 0 14px 0;padding-left:20px;line-height:1.6;color:#1e293b;">',
    )
    content_html = content_html.replace(
        "<li>",
        '<li style="margin-bottom:6px;">',
    )
    content_html = content_html.replace(
        "<p>",
        '<p style="margin:8px 0 12px 0;line-height:1.6;color:#1e293b;">',
    )
    content_html = content_html.replace(
        "<a ",
        '<a style="color:#1d4ed8;text-decoration:none;font-weight:500;" ',
    )

    return f"""<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Moodle Daily Briefing – {escape(date_header)}</title>
</head>
<body style="margin:0;padding:0;background-color:#eef2f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#eef2f7;padding:24px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:680px;background:#ffffff;border-radius:12px;overflow:hidden;box-shadow:0 4px 16px rgba(15,23,42,0.08);">
          <!-- Header -->
          <tr>
            <td style="background:linear-gradient(135deg,#1e3a8a 0%,#2563eb 100%);padding:24px 28px;color:#ffffff;">
              <div style="font-size:12px;text-transform:uppercase;letter-spacing:1.2px;opacity:0.85;">PPH Augustinum · Automatischer Tagesüberblick</div>
              <h1 style="margin:6px 0 4px 0;font-size:24px;font-weight:700;color:#ffffff;">Moodle Daily Briefing</h1>
              <div style="font-size:14px;opacity:0.92;">{escape(date_header)} · Stand {now.strftime('%H:%M')} Uhr</div>
            </td>
          </tr>
          <!-- Quick Stats Bar -->
          <tr>
            <td style="background:#f8fafc;border-bottom:1px solid #e2e8f0;padding:12px 28px;font-size:13px;color:#475569;">
              <strong>{stats.get('courses', 0)}</strong> aktive Kurse &nbsp;·&nbsp;
              <strong>{stats.get('tasks', 0)}</strong> anstehende Termine &nbsp;·&nbsp;
              <strong>{stats.get('news', 0)}</strong> Neuigkeiten
            </td>
          </tr>
          <!-- Main Content -->
          <tr>
            <td style="padding:16px 28px 26px 28px;font-size:15px;color:#1e293b;">
              {content_html}
            </td>
          </tr>
          <!-- Footer -->
          <tr>
            <td style="background:#f8fafc;border-top:1px solid #e2e8f0;padding:16px 28px;font-size:12px;color:#64748b;text-align:center;">
              <a href="{escape(web_url)}" style="color:#2563eb;text-decoration:none;font-weight:600;">Web-Dashboard öffnen</a>
              &nbsp;·&nbsp;
              <a href="{escape(moodle_base_url)}/my/" style="color:#2563eb;text-decoration:none;font-weight:600;">Moodle öffnen</a>
              &nbsp;·&nbsp; Automatisch generiert mit Moodle Daily Briefing
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""


def _build_local_fallback_markdown(payload: dict[str, Any]) -> str:
    """Create a clean structured briefing locally if all Gemini models are temporarily unavailable."""
    lines: list[str] = []

    def fmt_task(t: dict[str, Any]) -> str:
        title = f"[{t['title']}]({t['url']})" if t.get("url") else t["title"]
        status_icon = "✅ " if t.get("status") == "Abgegeben" else ""
        return (
            f"- **{t['course_name']}:** {title} – Fällig am **{t['due_label']}** "
            f"– Status: {status_icon}**{t['status']}**"
        )

    lines.append("## 🔴 KRITISCH / HEUTE & MORGEN")
    crit = payload.get("tasks_next_48h_or_overdue") or []
    if crit:
        lines.extend(fmt_task(t) for t in crit)
    else:
        lines.append("Keine dringenden Fristen in den nächsten 48 Stunden – entspannt durchatmen!")

    lines.append("\n## 🟡 DIESE WOCHE")
    week = payload.get("tasks_next_7_days") or []
    if week:
        lines.extend(fmt_task(t) for t in week)
    else:
        lines.append("Keine weiteren Fristen in den nächsten 7 Tagen.")

    lines.append("\n## 🟢 NEU IN MOODLE")
    diff = payload.get("diff_since_last_check") or {}
    anns = diff.get("recent_or_new_announcements") or []
    mats = diff.get("new_materials") or []
    if anns or mats:
        for a in anns:
            title = f"[{a['title']}]({a['url']})" if a.get("url") else a["title"]
            lines.append(
                f"- **{a['course_name']}** ({a['forum_name']}, {a['published_label']}): {title}"
            )
        for m in mats[:15]:
            title = f"[{m['title']}]({m['url']})" if m.get("url") else m["title"]
            lines.append(f"- **{m['course_name']}** (Neu · {m['resource_type']}): {title}")
    else:
        lines.append("Keine neuen Dateien oder Forenbeiträge seit dem letzten Check.")

    lines.append("\n## 💡 TAGES-FOKUS")
    open_crit = [t for t in crit if t.get("status") != "Abgegeben"]
    if open_crit:
        first = open_crit[0]
        lines.append(
            f"Starte am besten direkt mit **{first['title']}** in *{first['course_name']}* "
            f"(fällig: {first['due_label']}). *(Hinweis: Gemini war kurz überlastet – Standard-Zusammenfassung aktiv.)*"
        )
    else:
        lines.append(
            "Aktuell stehen keine offenen 48h-Fristen an – ideal, um entspannt vorzuarbeiten oder Unterlagen durchzusehen. "
            "*(Hinweis: Gemini war kurz überlastet – Standard-Zusammenfassung aktiv.)*"
        )

    return "\n".join(lines)


def _call_gemini_with_fallback(
    client: genai.Client, primary_model: str, prompt: str
) -> tuple[str | None, str]:
    """Call Gemini with fast failover across current Gemini models on transient 503/429/timeout."""
    candidates: list[str] = [primary_model]
    for m in FALLBACK_MODELS:
        if m not in candidates:
            candidates.append(m)

    last_error: Exception | None = None
    for model_name in candidates:
        try:
            logger.info("Sende Moodle-Daten an Gemini API (Modell: %s)...", model_name)

            result_box: dict[str, Any] = {}

            def _invoke(m: str = model_name) -> None:
                try:
                    result_box["interaction"] = client.interactions.create(
                        model=m,
                        input=prompt,
                        system_instruction=SYSTEM_INSTRUCTION,
                        generation_config={"temperature": 0.3},
                        store=False,
                        timeout=20.0,
                    )
                except Exception as exc:
                    result_box["error"] = exc

            worker = threading.Thread(target=_invoke, daemon=True)
            worker.start()
            worker.join(timeout=25.0)
            if worker.is_alive():
                raise TimeoutError(f"Zeitüberschreitung (>25s) bei {model_name}")
            if "error" in result_box:
                raise result_box["error"]
            interaction = result_box["interaction"]

            text = (interaction.output_text or "").strip()
            if text:
                return text, model_name
            raise RuntimeError("Leere Antwort von Gemini API.")
        except Exception as exc:
            last_error = exc
            err_str = str(exc).lower()
            is_transient = any(
                tok in err_str
                for tok in (
                    "503",
                    "429",
                    "unavailable",
                    "high demand",
                    "overloaded",
                    "resource_exhausted",
                    "timeout",
                    "timed out",
                    "zeitüberschreitung",
                    "readtimeout",
                    "connecttimeout",
                )
            )
            logger.warning("Gemini-Aufruf mit %s fehlgeschlagen: %s", model_name, exc)
            if not is_transient:
                raise

    logger.warning(
        "Alle Gemini-Modelle waren vorübergehend überlastet (%s) – nutze lokalen Fallback.",
        last_error,
    )
    return None, "local-fallback"


def generate_briefing(
    settings: Settings,
    snapshot: MoodleSnapshot,
    diff: MoodleDiff,
    now: datetime,
) -> BriefingResult:
    """Send structured Moodle data to the Gemini API (with retry/fallback) and return formatted briefing."""
    settings.validate_for_ai()

    payload = _build_payload(snapshot, diff, now)
    prompt = (
        "Hier sind die aktuellen Moodle-Rohdaten als JSON. "
        "Erstelle daraus das strukturierte Tages-Briefing:\n\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )

    client = genai.Client(
        api_key=settings.gemini_api_key,
        http_options={"timeout": 25_000},
    )
    briefing_md, used_model = _call_gemini_with_fallback(
        client=client,
        primary_model=settings.gemini_model,
        prompt=prompt,
    )
    if not briefing_md:
        briefing_md = _build_local_fallback_markdown(payload)

    # Remove accidental outer markdown code fence if the model wraps the whole output
    if briefing_md.startswith("```"):
        lines = briefing_md.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            briefing_md = "\n".join(lines[1:-1]).strip()

    date_str = now.strftime("%d.%m.%Y")
    subject = f"Moodle Daily Briefing – {date_str}"
    stats = {
        "courses": len(snapshot.courses),
        "tasks": len(snapshot.tasks),
        "news": len(diff.recent_announcements)
        + (0 if diff.is_first_run else len(diff.new_materials)),
    }
    html_body = render_html_email(
        markdown_body=briefing_md,
        now=now,
        stats=stats,
        moodle_base_url=settings.moodle_base_url,
        web_url=settings.web_url,
    )

    logger.info(
        "KI-Briefing erfolgreich erstellt via %s (%d Zeichen).", used_model, len(briefing_md)
    )
    return BriefingResult(
        subject=subject,
        markdown_body=briefing_md,
        plain_text=briefing_md,
        html_body=html_body,
        generated_at=now.isoformat(),
    )


TASK_SUMMARY_INSTRUCTION = """Du bist ein hilfreicher Studien-Assistent an der PPH Augustinum.
Erstelle aus den übergebenen Moodle-Aufgabendaten eine extrem kurze, klare und praxisnahe Zusammenfassung auf Deutsch.

Format (reines Markdown, maximal 4 kurze Stichpunkte):
- **Was ist zu tun:** 1–2 knappe Sätze zum Kernauftrag.
- **Format / Umfang:** Dateityp, Anzahl Dateien oder formale Vorgaben (nur nennen, wenn vorhanden).
- **Wichtige Hinweise:** Besondere Anforderungen, Kriterien oder Anhänge (nur nennen, wenn vorhanden).

Regeln:
- Erfinde NIEMALS Inhalte, die nicht in der Aufgabenbeschreibung stehen.
- Falls keine detaillierte Aufgabenbeschreibung in Moodle hinterlegt ist, schreibe in 1–2 freundlichen Sätzen klar, dass in Moodle nur der Titel und das Fälligkeitsdatum hinterlegt sind und die genauen Details ggf. im Kurs oder in den Folien stehen.
"""


def render_markdown_fragment(md_text: str) -> str:
    """Render a short Markdown snippet safely into HTML for the Web UI."""
    html = markdown.markdown(md_text or "", extensions=["extra", "sane_lists", "nl2br"])
    return html.replace("<a ", '<a target="_blank" rel="noopener noreferrer" ')


def summarize_task(
    settings: Settings, task: dict[str, Any], description: str
) -> str:
    """Generate a concise German AI summary for a single Moodle assignment/quiz."""
    settings.validate_for_ai()

    payload = {
        "fach": task.get("course_name", ""),
        "titel": task.get("title", ""),
        "typ": task.get("activity_type", ""),
        "faellig": task.get("due_label", ""),
        "status": task.get("status", ""),
        "beschreibung_aus_moodle": description.strip() or "(Keine Beschreibung auf der Moodle-Aufgabenseite hinterlegt)",
    }
    prompt = (
        "Fasse diese Moodle-Aufgabe kurz und übersichtlich zusammen:\n\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )

    client = genai.Client(api_key=settings.gemini_api_key)
    # Prefer fast model first for responsive on-click UI summaries, then fall back
    candidates: list[str] = ["gemini-3.5-flash-lite", settings.gemini_model, "gemini-4-argon"]
    deduped: list[str] = []
    for m in candidates:
        if m and m not in deduped:
            deduped.append(m)

    for model_name in deduped:
        try:
            result_box: dict[str, Any] = {}

            def _invoke(m: str = model_name) -> None:
                try:
                    result_box["interaction"] = client.interactions.create(
                        model=m,
                        input=prompt,
                        system_instruction=TASK_SUMMARY_INSTRUCTION,
                        generation_config={"temperature": 0.2},
                        store=False,
                        timeout=18.0,
                    )
                except Exception as exc:
                    result_box["error"] = exc

            worker = threading.Thread(target=_invoke, daemon=True)
            worker.start()
            worker.join(timeout=20.0)
            if worker.is_alive():
                raise TimeoutError(f"Timeout (>20s) bei {model_name}")
            if "error" in result_box:
                raise result_box["error"]

            text = (result_box["interaction"].output_text or "").strip()
            if text:
                logger.info(
                    "Aufgaben-Zusammenfassung erstellt (%s via %s).",
                    task.get("title", ""),
                    model_name,
                )
                return text
        except Exception as exc:
            logger.warning("Task-Summary mit %s fehlgeschlagen: %s", model_name, exc)

    # Local fallback if all Gemini models are overloaded
    if description.strip():
        short = description.strip()[:380]
        if len(description.strip()) > 380:
            short += "…"
        return f"- **Aufgabenbeschreibung (Moodle):** {short}"
    return (
        f"- **Hinweis:** Für **{task.get('title', 'diese Aufgabe')}** ({task.get('course_name', '')}) "
        "ist auf der Moodle-Aufgabenseite keine ausführliche Beschreibung hinterlegt. "
        "Prüfe ggf. die Kursmaterialien oder Folien direkt im Kurs."
    )
