@echo off
cd /d "%~dp0"
".\.venv\Scripts\pythonw.exe" -c "import socket, subprocess, sys, webbrowser; s = socket.socket(); alive = s.connect_ex(('127.0.0.1', 8000)) == 0; s.close(); webbrowser.open('http://localhost:8000') if alive else subprocess.Popen([r'.\.venv\Scripts\pythonw.exe', 'main.py', '--web', '--open'], creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)"
