@echo off
setlocal
cd /d "%~dp0"
title tune25

echo Checking tune25 release...
set "BOOTSTRAP=%TEMP%\tune25_bootstrap.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $u='https://raw.githubusercontent.com/hi1245785/tune25/main/tune25_bootstrap.ps1?cache='+[DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); Invoke-WebRequest -UseBasicParsing -Uri $u -OutFile '%BOOTSTRAP%' -TimeoutSec 30"
if errorlevel 1 (
    echo Online update check skipped; continuing with the local app.
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%BOOTSTRAP%"
)

where py >nul 2>nul
if %errorlevel%==0 (
    set "PY=py"
) else (
    set "PY=python"
)
echo Checking tune25 requirements...
%PY% -m pip install --disable-pip-version-check pygame-ce mutagen pillow
if errorlevel 1 (
    echo.
    echo Could not install the required packages. Make sure Python and pip are installed.
    pause
    exit /b 1
)
echo.
echo Starting tune25...
%PY% tune25.py
if errorlevel 1 (
    echo.
    echo tune25 closed with an error. Your original file is backed up as tune25_previous.py.
    pause
)
endlocal
