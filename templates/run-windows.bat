@echo off
setlocal
cd /d "%~dp0..\agent"
set "NO_PAUSE="
if /I "%~1"=="--no-pause" set "NO_PAUSE=1"

set "CONF="
if exist "..\configs\agent.json" (
  set "CONF=..\configs\agent.json"
) else if exist "agent.json" (
  set "CONF=agent.json"
) else (
  echo Missing agent.json! Put it in configs\agent.json (or agent\agent.json). Download it from TMAsia Server Controller or copy agent\agent.example.json.
  if not defined NO_PAUSE pause
  exit /b 1
)

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 tmasiaserv_agent.py "%CONF%"
  goto :done
)
where python >nul 2>nul
if %errorlevel%==0 (
  python tmasiaserv_agent.py "%CONF%"
  goto :done
)

echo Python 3 was not found in PATH. Install Python 3.8+ from https://www.python.org/downloads/
if not defined NO_PAUSE pause
exit /b 1

:done
set "RC=%errorlevel%"
if not defined NO_PAUSE pause
exit /b %RC%
