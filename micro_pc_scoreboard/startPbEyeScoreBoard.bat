@echo off
cd /d C:\micro_PC_scoreboard

REM Start PickleballEye server using the virtual environment in separate window
set PBEYE_PORT=8080
set KITCHEN_MAX_LIFECYCLE_SECONDS=10

start "PickleballEye Server" cmd /k "%CD%\.venv\Scripts\python.exe -m uvicorn app:app --host 0.0.0.0 --port 8080"

REM wait 5 seconds for server to start
timeout /t 5 /nobreak >nul

echo.
REM Auto-apply names if ui_payload.json exists (no prompt, no typing)
if exist "%CD%\ui_payload.json" (
  echo ui_payload.json found - applying temporary player names...
  set "PBEYE_NOPAUSE=1"
  call "%CD%\setNames.bat"
) else (
  echo ui_payload.json not found - skipping player name setup.
)

echo.
REM Open the court page in Microsoft Edge kiosk fullscreen mode (no address bar / tabs)
start "" msedge.exe ^
  --kiosk "http://192.168.8.10:8080/court1" ^
  --edge-kiosk-type=fullscreen ^
  --no-first-run ^
  --disable-features=TranslateUI
