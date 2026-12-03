@echo off
cd /d "%~dp0"
echo Starte Moodle Daily Briefing Web-App (http://localhost:8000)...
".\.venv\Scripts\python.exe" main.py --web --open
pause
