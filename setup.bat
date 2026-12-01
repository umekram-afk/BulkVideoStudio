@echo off
setlocal
cd /d "%~dp0"
echo ============================================================
echo  Local Bulk Video Production Studio - setup
echo ============================================================
echo.

rem ---- 1. Require the exact Python runtime used by this project
set "PY_CMD="
py -3.14 -c "import sys; sys.exit(0 if sys.version_info[:3] == (3,14,7) else 1)" >nul 2>nul
if not errorlevel 1 set "PY_CMD=py -3.14"

if not defined PY_CMD (
  set "PY_EXE=%LocalAppData%\Programs\Python\Python314\python.exe"
  if exist "%LocalAppData%\Programs\Python\Python314\python.exe" (
    "%LocalAppData%\Programs\Python\Python314\python.exe" -c "import sys; sys.exit(0 if sys.version_info[:3] == (3,14,7) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY_CMD="%LocalAppData%\Programs\Python\Python314\python.exe""
  )
)

if not defined PY_CMD (
  echo [INFO] Python 3.14.7 was not found. Downloading and installing it...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $url='https://www.python.org/ftp/python/3.14.7/python-3.14.7-amd64.exe'; $installer=Join-Path $env:TEMP 'python-3.14.7-amd64.exe'; Invoke-WebRequest -Uri $url -OutFile $installer; $p=Start-Process -FilePath $installer -ArgumentList '/quiet InstallAllUsers=0 PrependPath=0 Include_launcher=1 Include_pip=1 Include_tcltk=1 Include_test=0' -Wait -PassThru; if ($p.ExitCode -ne 0 -and $p.ExitCode -ne 3010) { throw ('Python installer failed with exit code ' + $p.ExitCode) }; Remove-Item $installer -Force -ErrorAction SilentlyContinue"
  if errorlevel 1 (
    echo [ERROR] Automatic Python installation failed.
    echo Download Python 3.14.7 from https://www.python.org/downloads/release/python-3147/ and run setup.bat again.
    pause & exit /b 1
  )
  if exist "%LocalAppData%\Programs\Python\Python314\python.exe" set "PY_CMD="%LocalAppData%\Programs\Python\Python314\python.exe""
)

if not defined PY_CMD (
  echo [ERROR] Python 3.14.7 installation completed, but python.exe was not found.
  pause & exit /b 1
)
%PY_CMD% -c "import sys; sys.exit(0 if sys.version_info[:3] == (3,14,7) else 1)" || (
  echo [ERROR] Python 3.14.7 is required. Detected:
  %PY_CMD% --version
  pause & exit /b 1
)
echo [OK] Python runtime:
%PY_CMD% --version

rem ---- 2. Virtual environment
if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  %PY_CMD% -m venv .venv || ( echo [ERROR] Could not create the virtual environment. & pause & exit /b 1 )
)
call ".venv\Scripts\activate.bat"

rem ---- 3. Dependencies
echo Installing dependencies (needs internet this one time)...
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] Dependency installation failed. Check your internet connection and run setup.bat again.
  pause & exit /b 1
)
rem Ensure the patched Faster-Whisper build is installed even if PyPI 1.2.1 is already present.
python -m pip install --force-reinstall --no-deps "faster-whisper @ https://github.com/SYSTRAN/faster-whisper/archive/2ce7f9d.zip"
if errorlevel 1 (
  echo [ERROR] Could not install the Faster-Whisper PyAV 19 compatibility fix.
  pause & exit /b 1
)
python -c "import av; from faster_whisper import WhisperModel; from faster_whisper.audio import _AV_OPEN_KWARGS; print('PyAV', av.__version__, '| Faster-Whisper PyAV compatibility:', 'OK' if (int(av.__version__.split('.')[0]) < 19 or 'metadata_errors' not in _AV_OPEN_KWARGS) else 'FAILED'); raise SystemExit(0 if (int(av.__version__.split('.')[0]) < 19 or 'metadata_errors' not in _AV_OPEN_KWARGS) else 1)"
if errorlevel 1 (
  echo [ERROR] Faster-Whisper and PyAV compatibility check failed.
  pause & exit /b 1
)
echo [OK] Python packages and local transcription compatibility verified.

rem ---- 4. FFmpeg (full build with libass for captions)
echo Checking FFmpeg and libass support...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $root=(Get-Location).Path; $bin=Join-Path $root 'ffmpeg\bin'; $exe=Join-Path $bin 'ffmpeg.exe'; $probe=Join-Path $bin 'ffprobe.exe'; $valid=$false; if ((Test-Path $exe) -and (Test-Path $probe)) { $conf=(& $exe -hide_banner -buildconf 2>&1 | Out-String); if ($conf -match '--enable-libass') { $valid=$true } }; if (-not $valid) { if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { throw 'Windows winget is unavailable. Install App Installer, then rerun setup.bat.' }; Write-Host 'Installing the official Gyan full FFmpeg build (includes libass)...'; & winget install --id Gyan.FFmpeg --exact --silent --accept-package-agreements --accept-source-agreements; if ($LASTEXITCODE -ne 0) { throw 'winget could not install Gyan FFmpeg.' }; $found=$null; $links=Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links'; if (Test-Path (Join-Path $links 'ffmpeg.exe')) { $found=(Get-Item (Join-Path $links 'ffmpeg.exe')).Target }; if (-not $found) { $pkgroot=Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'; $found=(Get-ChildItem $pkgroot -Filter ffmpeg.exe -File -Recurse -ErrorAction SilentlyContinue | Where-Object { $_.FullName -match 'Gyan.FFmpeg' } | Select-Object -First 1 -ExpandProperty FullName) }; if (-not $found -or -not (Test-Path $found)) { $found=(Get-Command ffmpeg.exe -ErrorAction SilentlyContinue).Source }; if (-not $found -or -not (Test-Path $found)) { throw 'FFmpeg was installed but ffmpeg.exe could not be located.' }; $sourceDir=Split-Path $found -Parent; $sourceProbe=Join-Path $sourceDir 'ffprobe.exe'; if (-not (Test-Path $sourceProbe)) { throw 'The installed FFmpeg package does not contain ffprobe.exe.' }; New-Item -ItemType Directory -Force -Path $bin | Out-Null; Copy-Item $found $exe -Force; Copy-Item $sourceProbe $probe -Force; $conf=(& $exe -hide_banner -buildconf 2>&1 | Out-String); if ($conf -notmatch '--enable-libass') { Remove-Item $exe,$probe -Force -ErrorAction SilentlyContinue; throw 'Installed FFmpeg does not include libass; captions would not work.' } }; $filters=(& $exe -hide_banner -filters 2>&1 | Out-String); if ($filters -notmatch '(?m)\bsubtitles\b') { throw 'FFmpeg libass subtitles filter was not detected.' }; Write-Host '[OK] Full FFmpeg installed locally with libass subtitles support.'"
if errorlevel 1 (
  echo [ERROR] FFmpeg with libass could not be installed or verified.
  echo Install App Installer (winget) and run setup.bat again.
  pause & exit /b 1
)

rem ---- 5. Optional pieces
python -c "import tkinter" >nul 2>nul || echo [NOTE] Python's tkinter is missing: the Browse... folder button will not work, but you can type folder paths.

rem ---- 6. Folders + transcription model
if not exist "data" mkdir data
for %%D in (logs tmp thumbs cache previews transcripts) do if not exist "data\%%D" mkdir "data\%%D"
echo.
set /p DL="Download the transcription model now so it works offline later? (about 150 MB) [Y/n] "
if /i not "%DL%"=="n" (
  python -c "from faster_whisper import WhisperModel; WhisperModel('base', device='cpu', compute_type='int8'); print('[OK] Model downloaded.')" || echo [WARNING] Model download failed. It will be retried on first use (internet needed once).
)
echo.
echo Setup finished. Start the application with run.bat
pause
