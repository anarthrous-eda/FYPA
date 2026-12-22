@echo off
setlocal EnableDelayedExpansion

echo =========================================
echo   FYPA  --  Build Distribution
echo =========================================
echo.

REM This script lives in packaging\. Switch to the repo root (its parent) so
REM every relative path below (.venv, build, dist, README.md) resolves there
REM no matter where the script was launched from.
cd /d "%~dp0.."

REM uv manages the venv + Python version + dependencies. Bail if it isn't on
REM PATH so the build doesn't silently fall back to a stale .venv.
where uv >nul 2>&1
if errorlevel 1 (
    echo ERROR: uv not found on PATH. Install it with: winget install astral-sh.uv
    pause ^& exit /b 1
)

REM Sync runtime + dev + build groups (pulls PyInstaller in via the `build`
REM group). Resolves the lockfile, creates / updates .venv, fetches Python
REM 3.12 if missing.
echo Syncing dependencies (runtime + dev + build) ...
uv sync --group build --extra spacemouse
if errorlevel 1 (
    echo ERROR: uv sync failed
    pause ^& exit /b 1
)
echo.

REM Wipe previous build artefacts for a clean output
echo Cleaning previous build artefacts...
if exist build  rmdir /s /q build
if exist dist   rmdir /s /q dist
echo.

REM Stamp `git describe` (e.g. v2.7.0-4-g92a91d0) into fypa\cli.py so the exe
REM reports which code it was built from, as release.yml does with the tag.
REM The frozen exe also keys caches on it. cli.py is backed up first and
REM restored straight after PyInstaller, whether or not the build worked.
set CLI_BACKUP=%TEMP%\fypa_build_cli.py.bak
copy /y "fypa\cli.py" "%CLI_BACKUP%" >nul
if errorlevel 1 (
    echo ERROR: could not back up fypa\cli.py
    pause ^& exit /b 1
)
uv run python "%~dp0stamp_version.py"
if errorlevel 1 (
    copy /y "%CLI_BACKUP%" "fypa\cli.py" >nul
    echo ERROR: could not stamp the version into fypa\cli.py
    pause ^& exit /b 1
)
echo.

REM Run PyInstaller using the project spec file (lives next to this script).
REM `uv run` ensures the synced .venv interpreter is used regardless of which
REM shell / activation state the script was launched from.
echo Running PyInstaller ...
echo.
uv run pyinstaller "%~dp0FYPA.spec"
set BUILD_ERR=!errorlevel!

copy /y "%CLI_BACKUP%" "fypa\cli.py" >nul
if errorlevel 1 (
    echo WARNING: could not restore fypa\cli.py from %CLI_BACKUP%
    echo          - copy it back by hand before committing.
) else (
    del /q "%CLI_BACKUP%"
)

if !BUILD_ERR! neq 0 (
    echo.
    echo =========================================
    echo   BUILD FAILED -- see output above
    echo =========================================
    pause ^& exit /b 1
)

REM Copy README into the dist folder so it travels with the zip
if exist "README.md" (
    copy /y "README.md" "dist\FYPA\README.md" >nul
)

REM Remove the intermediate build folder -- not needed for distribution
echo Removing intermediate build folder...
if exist build rmdir /s /q build

REM Package dist\FYPA\ into a single zip for sharing
echo Creating distribution zip...
if exist "dist\FYPA.zip" del /q "dist\FYPA.zip"

REM Kill any FYPA.exe instances from a previous run -- they hold
REM _internal\base_library.zip open and the archiver can't read it
REM while it's mapped into a live process.
taskkill /f /im FYPA.exe >nul 2>&1

REM Compress-Archive fails on the first file lock it hits (no internal
REM retry), and Windows Defender often holds freshly written files for
REM a few seconds after PyInstaller finishes. Retry up to 5 times with
REM a short wait so a transient scan doesn't kill the whole build.
set ZIP_TRIES=0
:zip_retry
powershell -NoProfile -Command "Compress-Archive -Path 'dist\FYPA' -DestinationPath 'dist\FYPA.zip' -Force"
if not errorlevel 1 goto zip_done
set /a ZIP_TRIES+=1
if !ZIP_TRIES! geq 5 (
    echo ERROR: Failed to create dist\FYPA.zip after 5 attempts
    echo Possible cause: a process is holding a file under dist\FYPA\ open
    echo ^(running FYPA.exe, Windows Defender scan, Explorer preview pane^).
    pause ^& exit /b 1
)
echo   zip attempt !ZIP_TRIES! failed, retrying...
timeout /t 2 /nobreak >nul
goto zip_retry
:zip_done

REM Remove the unzipped staging folder -- only the zip should remain in
REM dist\. Same lock-retry pattern as the zip step: rmdir /s exits as soon
REM as one file refuses to delete (commonly mid-Defender-scan) and leaves
REM the folder partially populated.
echo Cleaning staging folder...
set RM_TRIES=0
:rm_retry
if not exist "dist\FYPA" goto rm_done
rmdir /s /q "dist\FYPA" 2>nul
if not exist "dist\FYPA" goto rm_done
set /a RM_TRIES+=1
if !RM_TRIES! geq 5 (
    echo WARNING: Could not fully remove dist\FYPA -- leaving leftovers.
    goto rm_done
)
timeout /t 2 /nobreak >nul
goto rm_retry
:rm_done

echo.
echo =========================================
echo   BUILD COMPLETE
echo.
echo   Distribution zip:  dist\FYPA.zip
echo.
echo   To distribute: send dist\FYPA.zip.
echo   The recipient extracts the zip and
echo   runs FYPA.exe inside the extracted
echo   FYPA folder. README.md and the example
echo   designs are included.
echo =========================================
echo.
pause
