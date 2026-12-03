# Moodle Daily Briefing – Lokale Web-App (PPH Augustinum)

Deine persönliche, lokal laufende **Web-Oberfläche (`http://localhost:8000`)** inkl. automatischem **08:00-Uhr-E-Mail-Briefing**:
- **Moderne Web-Oberfläche**: Tages-Briefing (🔴 Kritisch / 🟡 Diese Woche / 🟢 Neu in Moodle / 💡 Tages-Fokus), filterbare Aufgabenliste, Kurs- & Materialien-Übersicht, Briefing-Verlauf, Live-Protokoll & Einstellungsseite.
- **1-Klick Moodle Login (SSO & 2FA)**: Persistentes Chromium-Profil (`.playwright_profile/`), direkt über den Button **„🔑 Moodle Login“** auf der Website auslösbar.
- **Tägliche Automatisierung**: Läuft jeden Morgen um **08:00 Uhr** unsichtbar im Hintergrund, aktualisiert das Web-Dashboard und sendet dir das strukturierte HTML-Briefing an `Shahin.Roushanzamir@pph-augustinum.at` (inkl. Link direkt zum Dashboard).

---

## Schnellstart (komplett im Browser)

### 1. Web-App starten
Doppelklick auf **`start_webapp.bat`** (oder in PowerShell):
```powershell
.\.venv\Scripts\python.exe main.py --web --open
```
Dein Browser öffnet automatisch **`http://localhost:8000`**.

### 2. Direkt auf der Website einrichten (3 Klicks)
1. **Tab „⚙️ Einstellungen“**: Trage deinen `GEMINI_API_KEY`, deine Gmail-Adresse (`SMTP_USER`) und dein 16-stelliges Google App-Passwort ein → **Speichern** → optional **„Test-E-Mail senden“**.
2. **Button „🔑 Moodle Login“** (oben rechts): Logge dich einmalig inkl. Uni-SSO & 2FA im sich öffnenden Browserfenster ein. Die Session bleibt danach lokal gespeichert.
3. **Button „🔄 Jetzt aktualisieren“** (oder **„✉️ Scan & E-Mail“**): Startet deinen ersten Live-Scan und füllt das gesamte Dashboard!

### 3. Tägliche Windows-Automatisierung (08:00 Uhr + Webserver-Autostart) aktivieren
```powershell
powershell -ExecutionPolicy Bypass -File .\setup_automation.ps1
```
Dadurch richtet Windows zwei Aufgaben ein:
1. **`MoodleDailyBriefing`**: Täglich um **08:00 Uhr** (holt verpasste Starts nach dem Aufklappen automatisch nach), aktualisiert die Datenbank und sendet die E-Mail.
2. **`MoodleDailyBriefingWeb`**: Startet den lokalen Webserver (`http://localhost:8000`) lautlos beim Windows-Login, sodass der Link in deiner Morgen-E-Mail immer sofort funktioniert.

---

## Nützliche Befehle (optional)
- **Automatisierung entfernen:** `powershell -ExecutionPolicy Bypass -File .\setup_automation.ps1 -Uninstall`
- **Scan per Konsole testen (Dry-Run):** `.\.venv\Scripts\python.exe main.py --dry-run`
- **Logs prüfen:** Tab **„📜 Protokoll“** im Dashboard oder `Get-Content .\logs\app.log -Tail 50`
