"""Central configuration loader and .env persistence for Moodle Daily Briefing."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    """Application settings loaded from environment variables / .env."""

    # Paths
    base_dir: Path
    env_path: Path
    profile_dir: Path
    data_dir: Path
    db_path: Path
    log_dir: Path
    log_file: Path
    output_dir: Path
    web_dir: Path

    # Moodle
    moodle_base_url: str
    moodle_login_url: str
    moodle_course_filter: str

    # Gemini API
    gemini_api_key: str
    gemini_model: str

    # Email / SMTP (Gmail)
    email_enabled: bool
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_app_password: str
    email_from: str
    email_to: str

    # Web UI
    web_host: str
    web_port: int

    # Behavior
    timezone_name: str
    lookback_hours: int
    log_level: str

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    @property
    def web_url(self) -> str:
        host = "localhost" if self.web_host in {"127.0.0.1", "0.0.0.0"} else self.web_host
        return f"http://{host}:{self.web_port}"

    @property
    def is_ai_configured(self) -> bool:
        return bool(self.gemini_api_key and not self.gemini_api_key.startswith("dein_"))

    @property
    def is_email_configured(self) -> bool:
        return bool(
            self.smtp_user
            and self.smtp_user != "deine.gmail@gmail.com"
            and self.smtp_app_password
            and "xxxx" not in self.smtp_app_password.lower()
            and self.email_to
        )

    @property
    def has_saved_profile(self) -> bool:
        return (self.profile_dir / ".session_verified").exists()

    @property
    def vault_path(self) -> Path:
        return self.profile_dir / "moodle_vault.dpapi"

    @property
    def has_saved_credentials(self) -> bool:
        return self.vault_path.exists()

    @property
    def phonline_profile_dir(self) -> Path:
        return self.base_dir / ".playwright_profile_phonline"

    @property
    def phonline_vault_path(self) -> Path:
        return self.phonline_profile_dir / "phonline_vault.dpapi"

    @property
    def has_phonline_credentials(self) -> bool:
        return self.phonline_vault_path.exists() or bool(
            os.getenv("PHONLINE_USERNAME") and os.getenv("PHONLINE_PASSWORD")
        )

    def ensure_directories(self) -> None:
        """Create required runtime directories if they do not exist."""
        for directory in (self.profile_dir, self.data_dir, self.log_dir, self.output_dir):
            directory.mkdir(parents=True, exist_ok=True)

    def validate_for_ai(self) -> None:
        """Validate Gemini API configuration."""
        if not self.is_ai_configured:
            raise ValueError(
                "GEMINI_API_KEY fehlt oder enthält noch den Platzhalter. "
                "Bitte in den Einstellungen (oder der .env-Datei) eintragen."
            )

    def validate_for_email(self) -> None:
        """Validate SMTP / Gmail configuration."""
        missing: list[str] = []
        if not self.smtp_user or self.smtp_user == "deine.gmail@gmail.com":
            missing.append("SMTP_USER")
        if not self.smtp_app_password or "xxxx" in self.smtp_app_password.lower():
            missing.append("SMTP_APP_PASSWORD")
        if not self.email_to:
            missing.append("EMAIL_TO")
        if missing:
            raise ValueError(
                "E-Mail-Konfiguration unvollständig. Bitte prüfe in den Einstellungen (.env): "
                + ", ".join(missing)
            )


def load_settings(env_path: Path | None = None, reload_env: bool = False) -> Settings:
    """Load settings from .env file and OS environment."""
    target_env = env_path or (BASE_DIR / ".env")
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=reload_env)

    moodle_base_url = os.getenv("MOODLE_BASE_URL", "https://lms.pph-augustinum.at").rstrip("/")
    moodle_login_url = os.getenv(
        "MOODLE_LOGIN_URL", f"{moodle_base_url}/index.php?"
    ).strip()
    course_filter = os.getenv("MOODLE_COURSE_FILTER", "inprogress").strip().lower()
    if course_filter not in {"inprogress", "all", "favourites"}:
        course_filter = "inprogress"

    smtp_user = os.getenv("SMTP_USER", "").strip()
    email_from = os.getenv("EMAIL_FROM", smtp_user).strip() or smtp_user
    # Google App Passwords are often pasted with spaces ("abcd efgh ijkl mnop")
    smtp_app_password = os.getenv("SMTP_APP_PASSWORD", "").replace(" ", "").strip()

    try:
        smtp_port = int(os.getenv("SMTP_PORT", "587").strip())
    except ValueError:
        smtp_port = 587

    try:
        web_port = int(os.getenv("WEB_PORT", "8000").strip())
    except ValueError:
        web_port = 8000

    try:
        lookback_hours = max(1, int(os.getenv("LOOKBACK_HOURS", "48").strip()))
    except ValueError:
        lookback_hours = 48

    email_enabled_raw = os.getenv("EMAIL_ENABLED", "true").strip().lower()
    email_enabled = email_enabled_raw not in {"false", "0", "no", "off", "aus"}

    settings = Settings(
        base_dir=BASE_DIR,
        env_path=target_env,
        profile_dir=BASE_DIR / ".playwright_profile",
        data_dir=BASE_DIR / "data",
        db_path=BASE_DIR / "data" / "state.db",
        log_dir=BASE_DIR / "logs",
        log_file=BASE_DIR / "logs" / "app.log",
        output_dir=BASE_DIR / "output",
        web_dir=BASE_DIR / "web",
        moodle_base_url=moodle_base_url,
        moodle_login_url=moodle_login_url,
        moodle_course_filter=course_filter,
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen",
        email_enabled=email_enabled,
        smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com",
        smtp_port=smtp_port,
        smtp_user=smtp_user,
        smtp_app_password=smtp_app_password,
        email_from=email_from,
        email_to=os.getenv("EMAIL_TO", "Shahin.Roushanzamir@pph-augustinum.at").strip(),
        web_host=os.getenv("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
        web_port=web_port,
        timezone_name=os.getenv("TIMEZONE", "Europe/Vienna").strip() or "Europe/Vienna",
        lookback_hours=lookback_hours,
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )
    settings.ensure_directories()
    return settings


def save_env_updates(updates: dict[str, str], env_path: Path | None = None) -> Settings:
    """Safely update key=value entries in .env while preserving comments and other keys."""
    target = env_path or (BASE_DIR / ".env")
    if not target.exists():
        example = BASE_DIR / ".env.example"
        if example.exists():
            target.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            target.write_text("", encoding="utf-8")

    lines = target.read_text(encoding="utf-8").splitlines()
    remaining = {k: str(v).replace("\r", "").replace("\n", "").strip() for k, v in updates.items()}
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key, _ = line.split("=", 1)
        key_clean = key.strip()
        if key_clean in remaining:
            new_lines.append(f"{key_clean}={remaining.pop(key_clean)}")
        else:
            new_lines.append(line)

    if remaining:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        for key, value in remaining.items():
            new_lines.append(f"{key}={value}")

    target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return load_settings(env_path=target, reload_env=True)
