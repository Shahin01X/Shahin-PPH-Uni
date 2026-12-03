"""Gmail SMTP email delivery for Moodle Daily Briefing."""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage

from src.ai_briefing import BriefingResult
from src.config import Settings

logger = logging.getLogger("moodle_briefing.mailer")


def send_briefing_email(settings: Settings, briefing: BriefingResult) -> None:
    """Send the generated HTML + Plain-Text briefing via SMTP (Gmail STARTTLS)."""
    settings.validate_for_email()

    msg = EmailMessage()
    msg["Subject"] = briefing.subject
    msg["From"] = f"Moodle Daily Briefing <{settings.email_from}>"
    msg["To"] = settings.email_to

    msg.set_content(briefing.plain_text, charset="utf-8")
    msg.add_alternative(briefing.html_body, subtype="html", charset="utf-8")

    logger.info(
        "Versende E-Mail an %s über %s:%d...",
        settings.email_to,
        settings.smtp_host,
        settings.smtp_port,
    )

    context = ssl.create_default_context()
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(settings.smtp_user, settings.smtp_app_password)
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        raise RuntimeError(
            "Gmail-SMTP-Anmeldung fehlgeschlagen! "
            "Prüfe SMTP_USER und SMTP_APP_PASSWORD in der .env-Datei. "
            "Wichtig: Für Gmail musst du ein 16-stelliges Google App-Passwort verwenden "
            "(nicht dein normales Google-Passwort)."
        ) from exc
    except Exception as exc:
        raise RuntimeError(f"E-Mail-Versand fehlgeschlagen: {exc}") from exc

    logger.info("Briefing erfolgreich per E-Mail an %s zugestellt.", settings.email_to)
