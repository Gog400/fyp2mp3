@echo off
rem ---------------------------------------------------------------------------
rem  fyp2mp3 launcher for Windows (no install required).
rem  Uses .venv\Scripts\python.exe when present, else the "py" launcher, else
rem  whatever "python" is on PATH. Config comes from config.yaml / FYP2MP3_*.
rem
rem  Usage:  fyp2mp3.cmd web            (start the UI in your browser)
rem          fyp2mp3.cmd find "URL" --json
rem ---------------------------------------------------------------------------
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"

set "VENVPY=%~dp0.venv\Scripts\python.exe"
if exist "%VENVPY%" (
  "%VENVPY%" -m fyp2mp3.cli %*
  exit /b %ERRORLEVEL%
)

where py >nul 2>nul
if %ERRORLEVEL%==0 (
  py -3 -m fyp2mp3.cli %*
  exit /b %ERRORLEVEL%
)

python -m fyp2mp3.cli %*
exit /b %ERRORLEVEL%
