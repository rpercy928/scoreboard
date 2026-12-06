@echo off

REM ===== CONFIG (must match the server) =====
set SERVER_IP=192.168.8.10
set SERVER_PORT=8080
set COURT=court1


REM ===== SEND TO SERVER (prints response) =====
curl --fail-with-body -v -X POST "http://%SERVER_IP%:%SERVER_PORT%/api/%COURT%/ui" ^
  -H "Content-Type: application/json" ^
  --data-binary "@ui_payload.json"



echo.
echo.
echo Names POST complete.
pause

