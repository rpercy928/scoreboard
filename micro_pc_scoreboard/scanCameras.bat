@echo off
setlocal enabledelayedexpansion
REM ---------------------------------------------------------------------------
REM scanCameras.bat  --  find Hikvision cameras on the PickleballEye subnet.
REM
REM Sweeps 192.168.8.1-254, reads the ARP table, keeps the Hikvision entries
REM (MAC starting ac-b9-2f), and prints three columns:
REM
REM     IP ADDRESS        MAC ADDRESS          SHORT NAME
REM
REM The short name is looked up from camerasConfig.json in THIS folder, matched
REM by IP. A camera that answers but is not in the config shows "(not in config)";
REM a config entry whose camera did not answer is listed afterwards as MISSING.
REM
REM Run from the folder that holds camerasConfig.json:   scanCameras.bat
REM ---------------------------------------------------------------------------

set "SUBNET=192.168.8"
set "CONFIG=camerasConfig.json"
set "HIK=ac-b9-2f"

echo.
echo Scanning %SUBNET%.1-254 ... this takes about a minute.
echo.

REM --- 1. Populate the ARP table by pinging every host, quietly. ------------
for /L %%i in (1,1,254) do @ping -n 1 -w 100 %SUBNET%.%%i >nul

REM --- 2. Pull IP + MAC for Hikvision entries out of the ARP table. ---------
REM    arp -a lines look like:   192.168.8.64   ac-b9-2f-bc-3c-db   dynamic
set "FOUND="
> "%TEMP%\hik_found.txt" (
  for /f "tokens=1,2" %%a in ('arp -a ^| findstr /i "%HIK%"') do (
    echo %%a %%b
  )
)

REM --- 3. Print the table, resolving each IP to a short name from the config.
echo IP ADDRESS        MAC ADDRESS          SHORT NAME
echo -----------------------------------------------------------
for /f "tokens=1,2" %%a in (%TEMP%\hik_found.txt) do (
  set "IP=%%a"
  set "MAC=%%b"
  call :lookup "!IP!"
  call :pad "!IP!" 17
  set "IPCOL=!PADDED!"
  call :pad "!MAC!" 20
  set "MACCOL=!PADDED!"
  echo !IPCOL!!MACCOL!!SHORT!
)

REM --- 4. Note any configured cameras that did NOT answer. ------------------
echo.
if not exist "%CONFIG%" (
  echo   [%CONFIG% not found in this folder - skipping the missing-camera check]
  goto :cleanup
)

set "ANYMISSING="
for /f "tokens=1,2 delims=:" %%A in ('findstr /i "short_name \"ip\"" "%CONFIG%"') do (
  REM findstr feeds us the short_name line then the ip line, in file order.
  set "LINE=%%A %%B"
  echo !LINE! | findstr /i "short_name" >nul && (
    for /f tokens^=2^ delims^=^" %%S in ("%%B") do set "CFG_SHORT=%%S"
  )
  echo !LINE! | findstr /i "\"ip\"" >nul && (
    for /f tokens^=2^ delims^=^" %%I in ("%%B") do (
      set "CFG_IP=%%I"
      call :wasfound "!CFG_IP!"
      if not defined WASFOUND (
        set "ANYMISSING=1"
        echo !CFG_SHORT! with IP !CFG_IP! ... not found on network
      )
    )
  )
)
if not defined ANYMISSING echo All configured cameras answered.

:cleanup
del "%TEMP%\hik_found.txt" 2>nul
echo.
pause
exit /b

REM ===========================================================================
REM  :lookup  <ip>   ->  sets SHORT to the short_name whose "ip" matches, or
REM                     "(not in config)".  Reads camerasConfig.json line by line,
REM                     remembering the last short_name seen before an ip line.
REM ===========================================================================
:lookup
set "SHORT=(not in config)"
set "WANT=%~1"
if not exist "%CONFIG%" goto :eof
set "LASTSHORT="
for /f "usebackq tokens=1,2 delims=:" %%A in ("%CONFIG%") do (
  echo %%A | findstr /i "short_name" >nul && (
    for /f tokens^=2^ delims^=^" %%S in ("%%B") do set "LASTSHORT=%%S"
  )
  echo %%A | findstr /i "\"ip\"" >nul && (
    for /f tokens^=2^ delims^=^" %%I in ("%%B") do (
      if "%%I"=="%WANT%" set "SHORT=!LASTSHORT!"
    )
  )
)
goto :eof

REM ===========================================================================
REM  :wasfound <ip>  ->  sets WASFOUND if that ip appeared in the ARP results.
REM ===========================================================================
:wasfound
set "WASFOUND="
set "CHECK=%~1"
for /f "tokens=1" %%a in (%TEMP%\hik_found.txt) do (
  if "%%a"=="!CHECK!" set "WASFOUND=1"
)
goto :eof

REM ===========================================================================
REM  :pad  <text> <width>  ->  PADDED = text padded with spaces to width.
REM ===========================================================================
:pad
set "PADDED=%~1"
set "SPACES=                                   "
set "PADDED=!PADDED!!SPACES!"
set "PADDED=!PADDED:~0,%~2!"
goto :eof
