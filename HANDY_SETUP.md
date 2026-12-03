# 📱 Handy-App einrichten (Shahin PPH Uni – 100 % kostenlos & PC kann aus sein)

Mit dieser Einrichtung läuft **Shahin PPH Uni** vollautomatisch in der Cloud (über GitHub Actions + GitHub Pages), aktualisiert sich **jeden Morgen um 08:00 Uhr und jeden Abend um 18:00 Uhr** von selbst und lässt sich auf deinem iPhone oder Android-Handy wie eine echte App auf dem Home-Bildschirm installieren.

> 🔒 **Datenschutz:** Deine Moodle-Daten werden vor dem Veröffentlichen mit **AES-256-GCM** und deinem persönlichen `APP_PASSCODE` verschlüsselt. Ohne dein Passwort kann niemand die Daten lesen.

---

## Einmalige Einrichtung (~5 Minuten)

### 1. Kostenloses GitHub-Repository anlegen
1. Erstelle auf [github.com](https://github.com/new) ein neues Repository (z. B. `shahin-pph-uni`).  
   *(Hinweis: Bei einem kostenlosen GitHub-Konto muss das Repo für GitHub Pages auf **Public** stehen – das ist dank `.gitignore` und **AES-256-Verschlüsselung** sicher, da `.env`, Passwörter, Cookies und Datenbank niemals hochgeladen werden!)*
2. Lade diesen Projektordner hoch (in PowerShell im Ordner `c:\Users\Shahin01X\Downloads\KI\Uni`):
   ```powershell
   git init
   git add .
   git commit -m "Initial commit: Shahin PPH Uni"
   git branch -M main
   git remote add origin https://github.com/<DEIN-GITHUB-NAME>/shahin-pph-uni.git
   git push -u origin main
   ```

### 2. Zugangsdaten sicher als „GitHub Secrets“ hinterlegen
Öffne dein Repository auf GitHub → **Settings** → **Secrets and variables** → **Actions** → **New repository secret** und lege diese 4 Secrets an:

| Name | Wert |
|---|---|
| `MOODLE_USERNAME` | Dein PPH-Moodle-Anmeldename |
| `MOODLE_PASSWORD` | Dein PPH-Moodle-Kennwort |
| `GEMINI_API_KEY` | Dein Gemini API-Key (`AIza...`) |
| `APP_PASSCODE` | Ein selbst gewähltes Passwort zum Entsperren auf deinem Handy |

*(Optional – nur falls du zusätzlich morgens um 08:00 Uhr eine E-Mail erhalten möchtest:)*
- `SMTP_USER`: deine Gmail-Adresse
- `SMTP_APP_PASSWORD`: dein 16-stelliges Google App-Passwort

### 3. GitHub Pages aktivieren
1. Gehe im Repository auf **Settings** → **Pages**.
2. Wähle unter **Build and deployment → Source** die Option **„GitHub Actions“**.

### 4. Ersten Cloud-Lauf starten
1. Gehe im Repository auf den Tab **Actions** → **„Shahin PPH Uni – Cloud Handy-App“**.
2. Klicke auf **„Run workflow“** → **„Run workflow“**.
3. Nach ca. 1–2 Minuten erscheint der grüne Haken und darunter deine persönliche Handy-URL:  
   `https://<DEIN-GITHUB-NAME>.github.io/shahin-pph-uni/`

### 5. Als App auf deinem Handy installieren 📲
- **iPhone (Safari):** Link öffnen → unten auf **Teilen** (`⬆️`) → **„Zum Home-Bildschirm“** → **Hinzufügen**.
- **Android (Chrome):** Link öffnen → oben rechts Menü (`⋮`) → **„App installieren“** bzw. **„Zum Startbildschirm hinzufügen“**.

Beim ersten Öffnen auf dem Handy gibst du einmalig deinen **`APP_PASSCODE`** ein (Haken *„Auf diesem Handy eingeloggt bleiben“* aktiv lassen) – danach öffnet sich **Shahin PPH Uni** ab sofort immer direkt wie eine echte App!
