@echo off
setlocal
cd /d "%~dp0"
title tune25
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
    echo tune25 closed with an error. The original file is still saved as tune25_original.py.
    pause
)
endlocal
