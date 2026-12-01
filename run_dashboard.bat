@echo off
REM Starts the Code Review Audit dashboard and opens it in your browser.
REM Uses the project's virtual environment (.venv) when it exists, otherwise the Python on your PATH.
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" audit.py serve --open
) else (
  where py >NUL 2>NUL
  if errorlevel 1 (
    python audit.py serve --open
  ) else (
    py -3 audit.py serve --open
  )
)
if errorlevel 1 (
  echo.
  echo Could not start the dashboard. Is Python 3.9+ installed? Get it from https://www.python.org/downloads/
  echo Is another copy already running on port 8765? Close it first.
)
pause
