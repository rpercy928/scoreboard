@echo off

REM ===== CONFIG (must match the server) =====
set SERVER_IP=192.168.8.10
set SERVER_PORT=8080
set COURT=court1


REM ===== SEND TO SERVER (prints response) =====
curl -X POST "http://192.168.8.10:8080/api/court1/ui" ^
  -H "Content-Type: application/json" ^
  --data-binary "@ui_payload.json"


echo.
echo.
echo Names POST complete.
pause

