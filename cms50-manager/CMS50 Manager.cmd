@echo off
rem Launch the CMS50 Manager window (creates the Python environment on first run).
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo First run: setting up Python environment...
    python -m venv .venv || goto :err
    ".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt || goto :err
)
start "" ".venv\Scripts\pythonw.exe" -m cms50mgr %*
exit /b 0
:err
rem Remove the half-built environment, so the next launch tries again.
if exist .venv rmdir /s /q .venv
echo Setup failed. Make sure Python 3.10+ is installed and on PATH,
echo and that this computer is online. Then start this again.
pause
