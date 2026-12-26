@echo off
setlocal
rem Use this checkout's FYPA, even when sharing the main checkout's Python.
set "PYTHONW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PYTHONW%" set "PYTHONW=%~dp0..\FYPA\.venv\Scripts\pythonw.exe"
if not exist "%PYTHONW%" set "PYTHONW=%~dp0..\..\FYPA\.venv\Scripts\pythonw.exe"
set "DESIGN=%~dp0ExampleDesigns\Sandbox\Sandbox.PrjPcb"

if not exist "%PYTHONW%" (
    echo Could not find FYPA's Python environment in this checkout or the main FYPA folder.
    goto failed
)
if not exist "%DESIGN%" (
    echo Could not find "%DESIGN%".
    goto failed
)

start "" /D "%~dp0." "%PYTHONW%" "%~dp0FYPA.py" gui "%DESIGN%"
if not errorlevel 1 exit /b 0

:failed
pause
exit /b 1
