@echo off
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "PYTHONUTF8=1"
if defined PYTHONPATH (
  set "PYTHONPATH=%ROOT%;%PYTHONPATH%"
) else (
  set "PYTHONPATH=%ROOT%"
)

if exist "%ROOT%\.venv\Scripts\pythonw.exe" (
  start "" "%ROOT%\.venv\Scripts\pythonw.exe" "%ROOT%\cli\chatroom.py" tray %*
  exit /b 0
)

for /f "delims=" %%P in ('where pythonw.exe 2^>nul') do (
  start "" "%%P" "%ROOT%\cli\chatroom.py" tray %*
  exit /b 0
)

call "%ROOT%\bin\agentdeck.cmd" tray %*
