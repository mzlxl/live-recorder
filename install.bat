@echo off
rem Live Recorder System - Windows bootstrap
rem Finds (or installs) Python 3.10+, then hands over to install.py
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "PY="

py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if not errorlevel 1 set "PY=py -3"

if not defined PY (
  python -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
  if not errorlevel 1 set "PY=python"
)

if not defined PY (
  echo [i] Python 3.10+ not found, trying winget...
  where winget >nul 2>&1
  if errorlevel 1 (
    echo [!] winget not available. Install Python 3.12 from https://www.python.org/downloads/
    echo     remember to tick "Add python.exe to PATH", then run install.bat again.
    pause
    exit /b 1
  )
  winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
  echo.
  echo [i] Python installed. CLOSE this window, open a new one, and run install.bat again
  echo     (so the new PATH takes effect).
  pause
  exit /b 1
)

echo Using Python: %PY%
%PY% install.py %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
