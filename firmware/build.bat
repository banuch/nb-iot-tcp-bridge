@echo off
setlocal
rem ===========================================================================
rem  build.bat -- compile / upload / monitor a sketch on the ESP32-S3 AMR board
rem
rem  Usage (from anywhere):
rem    firmware\build.bat                              nb_iot_bridge, compile + upload + monitor on COM22
rem    firmware\build.bat nb_iot_bridge COM22
rem    firmware\build.bat tests\dlms_meter_test COM22
rem    firmware\build.bat tests\nb_iot_test COM22 compile    only compile
rem    firmware\build.bat nb_iot_bridge COM22 upload         compile + upload
rem    firmware\build.bat nb_iot_bridge COM22 monitor        only the serial monitor
rem    firmware\build.bat nb_iot_bridge COM22 all server     server-mode build (-DLINK_MODE=1)
rem    firmware\build.bat nb_iot_bridge COM22 all client     client-mode build (the default)
rem  An NVS link_mode saved with the serial "mode" command wins over the build flag.
rem
rem  Close the Arduino IDE Serial Monitor first, or the upload fails (port busy).
rem ===========================================================================

rem PSRAM stays off: GPIO 33-37 are the octal PSRAM pins and 36/37 are NIC pins.
set "FQBN=esp32:esp32:esp32s3:CDCOnBoot=cdc,FlashSize=16M"
set "BAUD=115200"

set "SKETCH=%~1"
if "%SKETCH%"=="" set "SKETCH=nb_iot_bridge"
set "PORT=%~2"
if "%PORT%"=="" set "PORT=COM22"
set "MODE=%~3"
if "%MODE%"=="" set "MODE=all"
set "LINK=%~4"
set "FLAGS="
if /i "%LINK%"=="server" set "FLAGS=-DLINK_MODE=1"
if /i "%LINK%"=="client" set "FLAGS=-DLINK_MODE=0"
if not "%LINK%"=="" if "%FLAGS%"=="" (echo [ERROR] Link mode must be client or server.& exit /b 1)
set "SKETCH_DIR=%~dp0%SKETCH%"

where arduino-cli >nul 2>&1 || (echo [ERROR] arduino-cli not found in PATH.& exit /b 1)
if not exist "%SKETCH_DIR%" (echo [ERROR] No sketch folder %SKETCH_DIR%& exit /b 1)

if /i "%MODE%"=="monitor" goto :monitor

echo [1/3] Compiling %SKETCH% %LINK%
arduino-cli compile --fqbn "%FQBN%" --build-property "compiler.cpp.extra_flags=%FLAGS%" "%SKETCH_DIR%" || (echo [ERROR] Compile failed.& exit /b 1)
if /i "%MODE%"=="compile" exit /b 0

echo [2/3] Uploading to %PORT%
arduino-cli upload -p %PORT% --fqbn "%FQBN%" "%SKETCH_DIR%" || (echo [ERROR] Upload failed. Port busy? Or hold BOOT, tap RESET, release BOOT and retry.& exit /b 1)
if /i "%MODE%"=="upload" exit /b 0
timeout /t 2 /nobreak >nul

:monitor
echo [3/3] Serial monitor on %PORT% at %BAUD% baud. Ctrl+C to exit.
arduino-cli monitor -p %PORT% -c baudrate=%BAUD%
exit /b 0
