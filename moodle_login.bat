@echo off
cd /d "%~dp0"
echo Oeffne Moodle-Login-Fenster (https://lms.pph-augustinum.at/login/index.php)...
".\.venv\Scripts\python.exe" main.py --login
pause
