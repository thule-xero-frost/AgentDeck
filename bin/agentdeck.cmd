@echo off
setlocal
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
set "PYTHONUTF8=1"
if defined PYTHONPATH (
  set "PYTHONPATH=%ROOT%;%PYTHONPATH%"
) else (
  set "PYTHONPATH=%ROOT%"
)

if exist "%ROOT%\.venv\Scripts\python.exe" (
  "%ROOT%\.venv\Scripts\python.exe" "%ROOT%\cli\chatroom.py" %*
  exit /b %ERRORLEVEL%
)

where python.exe >nul 2>nul
if %ERRORLEVEL%==0 (
  python.exe "%ROOT%\cli\chatroom.py" %*
  exit /b %ERRORLEVEL%
)

where py.exe >nul 2>nul
if %ERRORLEVEL%==0 (
  py.exe -3 "%ROOT%\cli\chatroom.py" %*
  exit /b %ERRORLEVEL%
)

echo Error: Python 3.10+ not found in PATH or .venv. 1>&2
exit /b 9009
