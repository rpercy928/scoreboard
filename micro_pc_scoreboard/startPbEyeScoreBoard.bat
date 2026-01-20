@echo off
cd /d C:\micro_PC_scoreboard

REM Start PickleballEye server using the virtual environment in separate window
set PBEYE_PORT=8080

start "PickleballEye Server" cmd /k "%CD%\.venv\Scripts\python.exe -m uvicorn app:app --host 0.0.0.0 --port 8080"
REM below is old more brittle start command
REMstart "PickleballEye Server" cmd /k ""%CD%\.venv\Scripts\python.exe" -m uvicorn app:app --host 0.0.0.0 --port 8080"

REM wait 5 seconds for server to start
timeout /t 5 /nobreak >nul

echo.
choice /M "Do you want to set temporary player names now?"

IF ERRORLEVEL 2 GOTO skipNames
IF ERRORLEVEL 1 GOTO runNames

:runNames
echo.
call "%CD%\setNames.bat"
GOTO done

:skipNames
echo.
echo Skipping player name setup.

:done
echo.

REM Open the court page in the default browser
start "" "http://192.168.8.10:8080/pickleballeye/court1"
