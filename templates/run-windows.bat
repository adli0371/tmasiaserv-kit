@echo off
setlocal
cd /d "%~dp0..\agent"
set "NO_PAUSE="
if /I "%~1"=="--no-pause" set "NO_PAUSE=1"

if not exist "agent.json" (
  echo Missing agent.json! Download it from TMAsia Server Controller or copy agent.example.json to agent.json.
  if not defined NO_PAUSE pause
  exit /b 1
)

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 tmasiaserv_agent.py agent.json
  goto :done
)
where python >nul 2>nul
if %errorlevel%==0 (
  python tmasiaserv_agent.py agent.json
  goto :done
)

echo Python 3 was not found in PATH. Install Python 3.8+ from https://www.python.org/downloads/
if not defined NO_PAUSE pause
exit /b 1

:done
set "RC=%errorlevel%"
if not defined NO_PAUSE pause
exit /b %RC%
