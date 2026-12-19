@echo off
setlocal
cd /d "%~dp0"
title tune25

rem Bootstrap the matching GitHub release before launching. If offline, keep using the local copy.
echo Checking tune25 release...
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $ProgressPreference='SilentlyContinue'; $q=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); $base='https://raw.githubusercontent.com/hi1245785/tune25/099e019d94c1d1ec0af5f6e5a675f23ed069f2db/'; $v=(Invoke-WebRequest -UseBasicParsing -Uri ($base+'VERSION?t='+$q) -Headers @{'Cache-Control'='no-cache'} -TimeoutSec 15).Content.Trim(); if ($v -notmatch '^\d+\.\d+\.\d+$') { throw 'Invalid release version' }; $tmp=Join-Path $env:TEMP 'tune25_bootstrap.py'; Invoke-WebRequest -UseBasicParsing -Uri ($base+'tune25.py?t='+$q) -Headers @{'Cache-Control'='no-cache'} -OutFile $tmp -TimeoutSec 30; $downloadedText=[IO.File]::ReadAllText($tmp); $m=[regex]::Match($downloadedText, '(?m)^\s*APP_VERSION\s*=\s*["'']([^"'']+)["'']'); if (-not $m.Success) { throw 'Downloaded source has no readable APP_VERSION declaration' }; $downloadedVersion=$m.Groups[1].Value.Trim(); if ($downloadedVersion -ne $v) { throw ('VERSION file says '+$v+' but downloaded source says '+$downloadedVersion) }; $marker='APP_VERSION = '+[char]34+$v+[char]34; $local=Join-Path (Get-Location) 'tune25.py'; if (-not (Test-Path $local) -or -not (Select-String -Path $local -SimpleMatch -Pattern $marker -Quiet)) { if (Test-Path $local) { Copy-Item -Force $local (Join-Path (Get-Location) 'tune25_previous.py') }; Move-Item -Force $tmp $local; Write-Host ('Updated tune25 source to '+$v) } else { Remove-Item -Force $tmp }; } catch { Write-Host ('Online update check skipped: '+$_.Exception.Message) }"
if errorlevel 1 echo Online update check skipped; continuing with the local app.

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
