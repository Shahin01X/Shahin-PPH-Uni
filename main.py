"""Moodle Daily Briefing - CLI & Local Web Server Entry Point."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import webbrowser
from datetime import datetime

import uvicorn

from src.cloud_export import export_cloud_pwa
from src.config import load_settings
from src.event_analyzer import run_deep_event_scan
from src.logger import setup_logging
from src.moodle_scraper import MoodleScraper, SessionExpiredError
from src.service import run_briefing_pipeline, run_phonline_exam_sync, send_test_email_action

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_SESSION_EXPIRED = 2


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="moodle-daily-briefing",
        description="Lokale Web-App & automatisches tägliches Moodle-Briefing mit Gemini API.",
    )
    parser.add_argument(
        "--web",
        action="store_true",
        help="Startet die lokale Web-Oberfläche (Standard: http://localhost:8000).",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Öffnet die Web-Oberfläche automatisch im Standardbrowser (mit --web).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Optionaler Port für den lokalen Webserver (Standard: 8000).",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Öffnet den Browser sichtbar zum einmaligen/erneuten Moodle-Login (inkl. SSO/2FA).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Führt Scan & KI-Briefing aus, versendet aber KEINE E-Mail.",
    )
    parser.add_argument(
        "--save-state",
        action="store_true",
        help="Speichert Stand & Briefing in SQLite auch im --dry-run-Modus.",
    )
    parser.add_argument(
        "--visible",
        action="store_true",
        help="Zeigt das Browserfenster während des Scans an (hilfreich zur Fehlersuche).",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Sendet eine kurze Test-E-Mail, um die Gmail-SMTP-Einstellungen zu prüfen.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Aktiviert detailliertes DEBUG-Logging.",
    )
    parser.add_argument(
        "--export-cloud",
        action="store_true",
        help="Exportiert den aktuellen Stand als verschlüsselte Handy-App (PWA) nach docs/.",
    )
    parser.add_argument(
        "--cloud-run",
        action="store_true",
        help="Vollständiger Cloud-Durchlauf (Moodle-Scan + KI-Briefing + optional E-Mail + verschlüsselter PWA-Export).",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        help="Überspringt den E-Mail-Versand (z. B. beim --cloud-run).",
    )
    parser.add_argument(
        "--scan-events",
        action="store_true",
        help="Analysiert alle Kurse & Dokumente (Excel, PDF, Word, PPTX) nach Terminen.",
    )
    parser.add_argument(
        "--force-events",
        action="store_true",
        help="Erzwingt die komplette Neuanalyse aller Dokumente (ignoriert Cache).",
    )
    return parser.parse_args(argv)


def _safe_print(text: str) -> None:
    if sys.stdout is not None:
        try:
            print(text)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(reload_env=True)
    level = "DEBUG" if args.verbose else settings.log_level
    logger = setup_logging(settings.log_file, level_name=level)

    # 1) Local Web App mode (--web)
    if args.web:
        port = args.port or settings.web_port
        url = f"http://localhost:{port}"
        logger.info("Starte Moodle Daily Briefing Web-App auf %s...", url)
        _safe_print(f"\n🌐 Moodle Daily Briefing Web-App läuft unter: {url}")
        _safe_print("   Zum Beenden Strg+C drücken.\n")

        if args.open:
            def _open_browser() -> None:
                time.sleep(1.2)
                webbrowser.open(url)

            threading.Thread(target=_open_browser, daemon=True).start()

        # Under pythonw.exe stdout/stderr are None; disable default uvicorn colorized formatter when headless
        log_config = None if sys.stdout is None else uvicorn.config.LOGGING_CONFIG
        uvicorn.run(
            "src.web_app:app",
            host=settings.web_host,
            port=port,
            log_level="warning" if not args.verbose else "info",
            log_config=log_config,
        )
        return EXIT_OK

    now = datetime.now(settings.tz)
    logger.info("=" * 60)
    logger.info("Moodle Daily Briefing gestartet (%s)", now.strftime("%Y-%m-%d %H:%M:%S %Z"))

    # 2) Optional: Quick SMTP test
    if args.test_email:
        try:
            send_test_email_action(settings)
            _safe_print(f"✅ Test-E-Mail erfolgreich an {settings.email_to} gesendet!")
            return EXIT_OK
        except Exception as exc:
            logger.error("Test-E-Mail fehlgeschlagen: %s", exc)
            _safe_print(f"❌ Test-E-Mail fehlgeschlagen: {exc}")
            return EXIT_ERROR

    # 3) Interactive login mode (--login)
    if args.login:
        try:
            ok = MoodleScraper(settings).interactive_login()
            if ok:
                _safe_print(
                    "\n✅ Moodle-Session erfolgreich gespeichert! "
                    "Du kannst jetzt das Web-Dashboard öffnen oder einen Testlauf starten."
                )
                return EXIT_OK
            _safe_print("\n❌ Login wurde nicht abgeschlossen. Bitte erneut versuchen.")
            return EXIT_ERROR
        except Exception as exc:
            logger.exception("Fehler im Login-Modus: %s", exc)
            _safe_print(f"❌ Fehler im Login-Modus: {exc}")
            return EXIT_ERROR

    # 3a) Standalone deep event scan (--scan-events)
    if args.scan_events:
        try:
            res = run_deep_event_scan(settings=settings, force=args.force_events)
            _safe_print(
                f"✅ Tiefen-Scan fertig: {res['total_events']} Termine aus "
                f"{res['docs_scanned']} Quellen in {res['courses']} Kursen."
            )
            return EXIT_OK
        except Exception as exc:
            logger.exception("Tiefen-Scan fehlgeschlagen: %s", exc)
            _safe_print(f"❌ Tiefen-Scan fehlgeschlagen: {exc}")
            return EXIT_ERROR

    # 3b) Export encrypted Cloud Mobile PWA from current DB (--export-cloud)
    if args.export_cloud:
        passcode = os.getenv("APP_PASSCODE", "").strip()
        if not passcode:
            _safe_print("❌ Bitte Umgebungsvariable APP_PASSCODE setzen (mind. 4 Zeichen).")
            return EXIT_ERROR
        try:
            out_dir = export_cloud_pwa(settings=settings, passcode=passcode)
            _safe_print(f"✅ Verschlüsselte Handy-App exportiert nach: {out_dir}")
            return EXIT_OK
        except Exception as exc:
            logger.exception("Cloud-Export fehlgeschlagen: %s", exc)
            _safe_print(f"❌ Cloud-Export fehlgeschlagen: {exc}")
            return EXIT_ERROR

    # 3c) Full Cloud Run for GitHub Actions (--cloud-run)
    if args.cloud_run:
        passcode = os.getenv("APP_PASSCODE", "").strip()
        if not passcode:
            _safe_print("❌ APP_PASSCODE fehlt (bitte als GitHub Secret setzen).")
            return EXIT_ERROR
        send_mail = (not args.no_email) and settings.email_enabled and settings.is_email_configured
        try:
            run_briefing_pipeline(
                settings=settings,
                send_email=send_mail,
                save_state=True,
                visible=False,
            )
            try:
                run_deep_event_scan(settings=settings, force=args.force_events)
            except Exception as ev_exc:
                logger.warning("Inkrementeller Termin-Scan im Cloud-Lauf übersprungen: %s", ev_exc)
            if settings.has_phonline_credentials:
                try:
                    run_phonline_exam_sync(settings=settings)
                except Exception as ph_exc:
                    logger.warning("PH-Online Prüfungs-Sync im Cloud-Lauf übersprungen: %s", ph_exc)
            out_dir = export_cloud_pwa(
                settings=settings,
                passcode=passcode,
                pregenerate_summaries=True,
            )
            _safe_print(
                f"✅ Cloud-Lauf abgeschlossen! Handy-App exportiert nach {out_dir} "
                f"(E-Mail gesendet: {'Ja' if send_mail else 'Nein'})."
            )
            return EXIT_OK
        except Exception as exc:
            logger.exception("Cloud-Lauf fehlgeschlagen: %s", exc)
            _safe_print(f"❌ Cloud-Lauf fehlgeschlagen: {exc}")
            return EXIT_ERROR

    # 4) Standard / Dry-Run Daily Briefing pipeline
    try:
        outcome = run_briefing_pipeline(
            settings=settings,
            send_email=not args.dry_run,
            save_state=(not args.dry_run) or args.save_state,
            visible=args.visible,
        )

        if args.dry_run:
            _safe_print("\n" + "=" * 68)
            _safe_print(f"DRY-RUN BRIEFING ({outcome.briefing.subject})")
            _safe_print("=" * 68 + "\n")
            _safe_print(outcome.briefing.markdown_body)
            _safe_print("\n" + "=" * 68)
            return EXIT_OK

        logger.info("Moodle Daily Briefing erfolgreich abgeschlossen.")
        _safe_print(
            f"✅ Briefing im Dashboard gespeichert und an {settings.email_to} gesendet!"
        )
        return EXIT_OK

    except SessionExpiredError as exc:
        msg = (
            "Bitte Session neu anmelden! "
            "Die Moodle-Session ist abgelaufen oder noch nicht eingerichtet. "
            "Öffne das Web-Dashboard (http://localhost:8000) und klicke auf „Moodle Login“ "
            "oder starte: .\\.venv\\Scripts\\python.exe main.py --login"
        )
        logger.error("SESSION ABGELAUFEN: %s", exc)
        logger.error(msg)
        _safe_print(f"\n⚠️  {msg}\n")
        return EXIT_SESSION_EXPIRED

    except Exception as exc:
        logger.exception("Fehler beim Moodle Daily Briefing: %s", exc)
        _safe_print(f"❌ Fehler: {exc} (Details in logs/app.log)")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
