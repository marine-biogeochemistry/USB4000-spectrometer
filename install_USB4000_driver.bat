@echo off
REM ===================================================================
REM  install_USB4000_driver.bat - bind the Ocean Optics USB4000 to a
REM  driver that the Python code can talk to.
REM
REM  MUST be run as administrator: right-click this file and choose
REM  "Run as administrator". Installing a driver changes the system, so
REM  Windows asks you to confirm - that prompt is meant to be there.
REM
REM      install_USB4000_driver.bat              NI-VISA inf (default)
REM      install_USB4000_driver.bat seabreeze    Ocean Optics inf
REM
REM  Which to choose:
REM    NI-VISA (default)  binds WinUSB and publishes NI's interface GUID.
REM                       Works with pyseabreeze AND leaves LabVIEW and
REM                       NI-VISA able to use the spectrometer.
REM    seabreeze          binds WinUSB with the Ocean Optics GUID, which
REM                       is the only thing cseabreeze will find. LabVIEW
REM                       and OceanView then cannot see the device.
REM ===================================================================
setlocal
cd /d "%~dp0"

echo.
echo  USB4000 driver install
echo  ----------------------
echo  Folder: %CD%
echo.

net session >nul 2>&1
if errorlevel 1 (
  echo [ERROR] This script needs administrator rights.
  echo         Right-click it and choose "Run as administrator".
  pause
  exit /b 1
)

set INF=drivers\USB4000\Ocean Optics USB4000_vista.inf
set WHICH=NI-VISA
if /i "%~1"=="seabreeze" (
  set INF=drivers\seabreeze_drivers\OOI_USB4000.inf
  set WHICH=Ocean Optics / seabreeze
)

if not exist "%INF%" (
  echo [ERROR] Driver file not found:
  echo         %CD%\%INF%
  echo.
  echo         If this folder is on a mapped network drive, an elevated
  echo         session does not inherit the mapping, so it cannot see the
  echo         drive at all. Copy the folder somewhere local, e.g.
  echo         C:\temp\USB4000, and run it again from there.
  pause
  exit /b 1
)

echo Installing the %WHICH% driver for the USB4000 ...
echo   %INF%
echo.
pnputil /add-driver "%INF%" /install
echo.
if errorlevel 1 (
  echo [WARNING] pnputil reported a problem - see above.
  echo           If the device already has a driver, Windows will not
  echo           replace it automatically. Open Device Manager, find the
  echo           USB4000, choose Update driver -^> Browse my computer -^>
  echo           Let me pick -^> Have Disk, and point at the .inf above.
) else (
  echo Done. In Device Manager the USB4000 should now appear under
  echo   "NI-VISA USB Devices"        (NI-VISA inf)
  echo   "Ocean Optics USB Devices"   (seabreeze inf)
  echo rather than under "Other devices".
)
echo.
pause
endlocal
