@echo off
title PickleballEye Server
cd /d C:\micro_PC_scoreboard

REM Settings read by app.py
set PBEYE_PORT=8080
set "PBEYE_LAN_PREFIX=192.168.8."
set KITCHEN_MAX_LIFECYCLE_SECONDS=10

REM Player names: if ui_payload.json exists, apply them in the background
REM 10 seconds after the server starts (needs the server up). Small,
REM minimized window that closes itself.
set "PBEYE_NOPAUSE=1"
if exist "%CD%\ui_payload.json" (
  start "Set player names" /min cmd /c "timeout /t 10 /nobreak >nul & call "%CD%\setNames.bat""
)

REM Run the server in THIS window. If it ever stops or crashes, it restarts
REM after 5 seconds. Close this window to stop the server for good.
REM Scoreboard browser does not auto-open. By hand if needed:
REM Edge -> http://192.168.8.10:8080/court1, F11 for fullscreen.
:run
echo %date% %time%  Starting PickleballEye server on port %PBEYE_PORT%...
"%CD%\.venv\Scripts\python.exe" -m uvicorn app:app --host 0.0.0.0 --port %PBEYE_PORT%
echo.
echo %date% %time%  Server stopped. Restarting in 5 seconds (close window to stop)...
timeout /t 5 /nobreak >nul
goto run
