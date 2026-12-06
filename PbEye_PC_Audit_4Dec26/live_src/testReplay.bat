@echo off
REM ============================================================
REM  testReplay.bat  -  Pickleball Eye
REM  Fetches the last 30s clip from camera C1NB via the local
REM  server and saves it as test.mov, then reports the result.
REM ============================================================

cd /d C:\micro_PC_scoreboard

set CAM=C1NB
set SECONDS=30
set TOKEN=venueP4DT0ken
set URL=http://localhost:8080/replay?cam=%CAM%^&seconds=%SECONDS%

echo.
echo Requesting %SECONDS%s clip from camera %CAM% ...
echo.

curl.exe -w "HTTP %%{http_code}  |  %%{size_download} bytes  |  %%{time_total}s\n" -H "Authorization: Bearer %TOKEN%" -o test.mov "%URL%"

echo.
REM Show the resulting file size so you can tell a real clip from an error
for %%A in (test.mov) do set FILESIZE=%%~zA
echo Saved test.mov  (%FILESIZE% bytes)
echo   - Several million bytes = real clip (camera + buffer OK)
echo   - ~40-50 bytes = error (open test.mov in Notepad to read it)
echo.
pause
