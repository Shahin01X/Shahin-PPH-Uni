<#
.SYNOPSIS
    Richtet die Windows-Aufgabenplanung für "Moodle Daily Briefing" ein:
    1) Täglicher Hintergrund-Scan + E-Mail-Briefing um 08:00 Uhr (mit Nachholen bei verpasstem Start)
    2) Automatischer Hintergrundstart der lokalen Web-App (http://localhost:8000) bei Windows-Anmeldung

.PARAMETER TaskName
    Name des täglichen Briefing-Tasks (Standard: MoodleDailyBriefing).

.PARAMETER TriggerTime
    Tägliche Ausführungszeit im 24h-Format HH:mm (Standard: 08:00).

.PARAMETER SkipWebAutoStart
    Wenn gesetzt, wird die Web-App NICHT automatisch bei Windows-Anmeldung gestartet.

.PARAMETER Uninstall
    Entfernt beide Tasks aus der Windows-Aufgabenplanung.

.EXAMPLE
    .\setup_automation.ps1
    .\setup_automation.ps1 -TriggerTime "07:30"
    .\setup_automation.ps1 -Uninstall
#>

[CmdletBinding()]
param(
    [string]$TaskName = "MoodleDailyBriefing",
    [string]$TriggerTime = "08:00",
    [switch]$SkipWebAutoStart,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$WebTaskName = "${TaskName}Web"

if ($Uninstall) {
    foreach ($name in @($TaskName, $WebTaskName)) {
        $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($existing) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Write-Host "✅ Geplanter Task '$name' wurde entfernt." -ForegroundColor Green
        } else {
            Write-Host "ℹ️  Kein Task '$name' vorhanden." -ForegroundColor Yellow
        }
    }
    exit 0
}

$ProjectDir = $PSScriptRoot
$MainScript = Join-Path $ProjectDir "main.py"

if (-not (Test-Path $MainScript)) {
    Write-Error "main.py wurde nicht gefunden unter: $MainScript"
    exit 1
}

$VenvPythonW = Join-Path $ProjectDir ".venv\Scripts\pythonw.exe"
$VenvPython  = Join-Path $ProjectDir ".venv\Scripts\python.exe"

if (Test-Path $VenvPythonW) {
    $PythonExe = $VenvPythonW
} elseif (Test-Path $VenvPython) {
    $PythonExe = $VenvPython
} else {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { $cmd = Get-Command python.exe -ErrorAction SilentlyContinue }
    if (-not $cmd) {
        Write-Error "Keine Python-Installation gefunden. Bitte richte zuerst .venv ein."
        exit 1
    }
    $PythonExe = $cmd.Source
}

try {
    $ParsedTime = [DateTime]::ParseExact($TriggerTime, "HH:mm", [System.Globalization.CultureInfo]::InvariantCulture)
} catch {
    Write-Error "Ungültige Uhrzeit '$TriggerTime'. Bitte im Format HH:mm angeben (z. B. 08:00)."
    exit 1
}

$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Principal = New-ScheduledTaskPrincipal `
    -UserId $CurrentUser `
    -LogonType Interactive `
    -RunLevel Limited

# --- 1) Täglicher 08:00-Uhr Briefing-Scan + E-Mail ---
$DailyAction = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "`"$MainScript`"" `
    -WorkingDirectory $ProjectDir

$DailyTrigger = New-ScheduledTaskTrigger -Daily -At $ParsedTime

$DailySettings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -WakeToRun:$false `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
    -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 5) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $DailyAction `
    -Trigger $DailyTrigger `
    -Settings $DailySettings `
    -Principal $Principal `
    -Description "Tägliches Moodle Daily Briefing (PPH Augustinum): aktualisiert das Web-Dashboard und sendet die 08:00-Uhr-E-Mail." `
    -Force | Out-Null

$DailyInfo = Get-ScheduledTaskInfo -TaskName $TaskName

# --- 2) Lokaler Webserver beim Windows-Login (damit http://localhost:8000 immer sofort erreichbar ist) ---
if (-not $SkipWebAutoStart) {
    $WebAction = New-ScheduledTaskAction `
        -Execute $PythonExe `
        -Argument "`"$MainScript`" --web" `
        -WorkingDirectory $ProjectDir

    $WebTrigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser

    $WebSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew

    Register-ScheduledTask `
        -TaskName $WebTaskName `
        -Action $WebAction `
        -Trigger $WebTrigger `
        -Settings $WebSettings `
        -Principal $Principal `
        -Description "Startet das lokale Moodle Daily Briefing Web-Dashboard (http://localhost:8000) unsichtbar im Hintergrund." `
        -Force | Out-Null
}

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " ✅ Windows-Automatisierung erfolgreich eingerichtet!" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " 1) Täglicher Scan:  $TaskName (täglich um $TriggerTime Uhr)"
Write-Host "    Verpasster Start: Aktiviert (StartWhenAvailable)"
Write-Host "    Nächster Lauf:    $($DailyInfo.NextRunTime)"
if (-not $SkipWebAutoStart) {
    Write-Host " 2) Web-Dashboard:   $WebTaskName (Autostart beim Login -> http://localhost:8000)"
}
Write-Host " Python-Executable:  $PythonExe"
Write-Host "------------------------------------------------------------"
Write-Host " Dashboard öffnen:   http://localhost:8000 (oder start_webapp.bat)"
Write-Host " Scan testen:        Start-ScheduledTask -TaskName '$TaskName'"
Write-Host " Alles entfernen:    .\setup_automation.ps1 -Uninstall"
Write-Host "============================================================" -ForegroundColor Cyan
